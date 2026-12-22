"""运行状态、用量统计与后台调度聚合。"""

from __future__ import annotations

from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from web.service import WebRunService

from pathlib import Path

from datetime import datetime, timezone
from typing import Any
from cron.history import retry_statistics

from run.context import context_status
from run.cards import CardStore, token_consumption_report, usage as accounting
from run.scheduler import CronStore
from run.history import find_record
from run.infra import LogStore


def _parse_datetime(value: Any) -> datetime | None:
    if not isinstance(value, str) or not value.strip():
        return None
    normalized = value.strip()
    if normalized.endswith("Z"):
        normalized = normalized[:-1] + "+00:00"
    try:
        parsed = datetime.fromisoformat(normalized)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed


def _nonnegative_int(value: Any) -> int:
    try:
        return max(0, int(value or 0))
    except (TypeError, ValueError, OverflowError):
        return 0


def _usage_cache_tokens(usage: dict[str, Any]) -> int:
    return accounting.cache_tokens(usage) or 0


class RuntimeStatusServiceMixin:
    if TYPE_CHECKING:
        _cron_summary = WebRunService._cron_summary
        require_user = WebRunService.require_user
        root: Path

    def runtime_logs(self, user: str, *, category: str = "all", page: int = 1,
                     page_size: int = 25, refresh: bool = False) -> dict[str, Any]:
        from web.services.runtime_logs import runtime_logs
        return runtime_logs(self, user, category=category, page=page,
                            page_size=page_size, refresh=refresh)

    def _current_context_status(self, user, session_id, *, config, token_limit,
                                configured_ratio=.3, source="web", prompt_bundle=None,
                                tool_registry=None):
        status = context_status({"user": user, "source": source,
                                 "session_id": session_id or "__new_session__"}, root=self.root,
                                prompt_bundle=prompt_bundle, tool_registry=tool_registry)
        value = status["context"]
        record = find_record(self.root, user, source, session_id) if session_id else None
        store = CardStore(self.root, user)
        history = store.snapshot(source, session_id) if record else None
        active_integrations = len({card.integration_id for card in history.cards
                                   if card.view_kind != "summary"}) if history else 0
        summary_tokens = sum(card.view_tokens for card in history.cards
                             if card.view_kind == "summary") if history else 0
        used, capacity = value["estimated_tokens_before"], value["effective_token_limit"]
        window = status["policy"]["token_limit"]
        snapshot = {
            "available": True, "source": "cardstream", "measurement": "local_estimate",
            "captured_at": datetime.now(timezone.utc).isoformat(),
            "system_prompt_tokens": value["fixed_tokens"], "tool_schema_tokens": value["schema_tokens"],
            "conversation_tokens": value["history_tokens"] - summary_tokens,
            "summary_tokens": summary_tokens, "other_tokens": value["dynamic_tokens"],
            "total_tokens": used, "capacity_tokens": window,
            "input_limit_source": value["input_limit_source"],
            "input_limit_tokens": capacity, "compression_threshold": value["compression_threshold"],
            "context_window_tokens": value["context_window_tokens"],
            "context_window_source": value["context_window_source"],
            "output_reserve_tokens": status["policy"]["output_reserve"],
            "request_output_limit_tokens": value["request_output_limit_tokens"],
            "capability_unknown": value["capability_unknown"],
            "compression_ratio": status["policy"]["compression_ratio"],
            "compression_target_tokens": value["compression_target_tokens"],
            "context_policy": value["context_policy"],
            "percent": round(100 * used / window, 4), "cards_active": value["cards_active"],
            "last_seq": value["last_seq"], "view_epoch": value["view_epoch"],
            "active_integrations": active_integrations,
        }
        if live_window := status.get("live_window"):
            snapshot = {**live_window, "active_integrations": active_integrations}
            used = snapshot["total_tokens"]
        return {"selected": bool(session_id), "available": not session_id or bool(record),
                "engine": "cardstream", "used_tokens": used, "max_tokens": capacity,
                "percent": round(100 * used / capacity, 4), "active_integrations": active_integrations,
                "integration_count": record["integration_count"] if record else 0,
                "cards_active": value["cards_active"], "last_seq": value["last_seq"],
                "compression_threshold": value["compression_threshold"], "source": "cardstream",
                "view_epoch": value["view_epoch"], "context_snapshot": snapshot}

    def _today_token_statistics(self, user, *, now):
        return token_consumption_report(self.root, user, now=now)

    def token_consumption(self, user, **params):
        from run.config import read_yaml_object, token_retention_days
        name = self.require_user(user)
        data = token_consumption_report(self.root, name, **params)
        data["retention_days"] = token_retention_days(read_yaml_object(self.root / "config/global_config.yaml"))
        return data

    def _system_cron_status(self, user: str, *, now: datetime) -> dict[str, Any]:
        tasks = [
            self._cron_summary(item)
            for item in CronStore(self.root, "__system__", system=True).list_tasks()
        ]
        task_titles = {item["task_id"]: item["title"] for item in tasks}
        executions: list[dict[str, Any]] = []
        log_available = True
        try:
            structured = LogStore(self.root).list_cron(user, limit=1000)
        except Exception:
            structured = []
            log_available = False
        for item in structured:
            task_id = str(item.get("task_id") or "")
            executions.append(
                {
                    **item,
                    "title": task_titles.get(task_id, task_id),
                }
            )
        executions.sort(key=lambda item: item["executed_at"], reverse=True)
        if not executions:
            for task in tasks:
                if not task.get("latest_run_at"):
                    continue
                executions.append(
                    {
                        "id": f"{task['task_id']}:{task['latest_run_at']}",
                        "task_id": task["task_id"],
                        "title": task["title"],
                        "executed_at": task["latest_run_at"],
                        "status": "recorded",
                        "duration_ms": 0,
                        "result": {},
                        "error": None,
                        "source": "task_state",
                    }
                )
            executions.sort(key=lambda item: item["executed_at"], reverse=True)
        pending_confirmation_count = sum(
            item.get("status") == "paused"
            and item.get("last_stop_reason") == "interrupted_pending_confirmation"
            for item in tasks
        )
        return {
            "tasks": tasks,
            "executions": executions[:100],
            "tracking": "execution_log" if log_available else "task_state",
            "pending_confirmation_count": pending_confirmation_count,
            "user_retry_stats": retry_statistics([item for item in structured if item.get("occurrence_id")])
            if log_available else None,
        }

    def runtime_status(
        self,
        user: Any,
        *,
        session_id: Any = "",
        source: Any = "web",
        sections: Any = None,
    ) -> dict[str, Any]:
        from web.services.runtime_status_aggregate import runtime_status

        return runtime_status(
            self,
            user,
            session_id=session_id,
            source=source,
            sections=sections,
        )
