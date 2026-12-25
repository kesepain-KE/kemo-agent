"""任务计划与定时任务领域服务。"""

from __future__ import annotations

from typing import Callable
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from web.service import WebRunService

from pathlib import Path

import re
from typing import Any

from cron.schedule import compute_next_run
from cron.history import group_cron_runs
from cron.executor import cancel_user_task
from run.config import load_config
from run.scheduler import (
    CRON_RETRY_DEFAULTS, UNSCHEDULED_STATUSES,
    CronConflictError,
    CronError,
    CronNotFoundError,
    CronStore,
    cron_retry_fields,
    cron_timeout_fields,
    normalize_task,
)
from run.history import find_record as find_index_record
from run.infra import LogStore
from run.tasks import _normalized_key, cancel_plan, pause_plan
from run.memory import contains_sensitive_credential
from run.tasks import (
    edit_plan_fields,
    ensure_completed_steps_preserved,
    plan_fix_activation_result,
    reset_plan_step,
)
from run.tasks import (
    PlanConflictError,
    PlanError,
    PlanNotFoundError,
    PlanStore,
    normalize_plan,
)
from web.errors import ConflictError, InvalidRequestError, NotFoundError, PlanRevisionConflictError
from web.services.cron_validation import validate_cron_input
from web.services.task_cleanup import TaskCleanupServiceMixin, visible_executions


_REDACTED_TASK_PLAN_VALUE = "***"
_SENSITIVE_TASK_PLAN_KEYS = frozenset({
    "access_token",
    "api_key",
    "authorization",
    "cookie",
    "credential",
    "password",
    "passwd",
    "private_key",
    "refresh_token",
    "secret",
    "session_secret",
    "set_cookie",
    "token",
})
_TASK_PLAN_SECRET_ASSIGNMENT_RE = re.compile(
    r"(?ix)\b(?:authorization|api[_ -]?key|access[_ -]?token|refresh[_ -]?token|"
    r"password|secret|cookie|private[_ -]?key|token)\b"
    r"\s*(?:=|:|：|是)\s*[^\s,;\]}]{8,}"
)
_TASK_PLAN_BEARER_SECRET_RE = re.compile(
    r"(?i)\bbearer\s+[A-Za-z0-9._~+/=-]{8,}"
)
_TASK_PLAN_OPENAI_SECRET_RE = re.compile(
    r"(?<![A-Za-z0-9_-])sk-[A-Za-z0-9_-]{16,}"
)
_TASK_PLAN_PRIVATE_KEY_RE = re.compile(
    r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----.*?-----END [A-Z0-9 ]*PRIVATE KEY-----",
    re.IGNORECASE | re.DOTALL,
)


def _normalized_task_plan_key(value: Any) -> str:
    """Normalize legacy task-plan keys, including camelCase spellings."""

    rendered = str(value or "").strip()
    rendered = re.sub(r"(?<=[a-z0-9])(?=[A-Z])", "_", rendered)
    rendered = re.sub(r"(?<=[A-Z])(?=[A-Z][a-z])", "_", rendered)
    return _normalized_key(rendered)


def _redact_plan_revision(value: Any) -> Any:
    """Return a browser-safe revision view without mutating rollback snapshots."""

    if isinstance(value, dict):
        result: dict[str, Any] = {}
        for key, item in value.items():
            rendered = str(key)
            normalized = _normalized_task_plan_key(rendered)
            if normalized in _SENSITIVE_TASK_PLAN_KEYS or normalized.endswith(("_secret", "_token")):
                result[rendered] = _REDACTED_TASK_PLAN_VALUE
            else:
                result[rendered] = _redact_plan_revision(item)
        return result
    if isinstance(value, list):
        return [_redact_plan_revision(item) for item in value]
    if isinstance(value, str):
        if (
            contains_sensitive_credential(value)
            or _TASK_PLAN_SECRET_ASSIGNMENT_RE.search(value)
            or _TASK_PLAN_BEARER_SECRET_RE.search(value)
            or _TASK_PLAN_OPENAI_SECRET_RE.search(value)
            or _TASK_PLAN_PRIVATE_KEY_RE.search(value)
        ):
            return _REDACTED_TASK_PLAN_VALUE
    return value


class TaskServiceMixin(TaskCleanupServiceMixin):
    if TYPE_CHECKING:
        plan_waker: Callable[[], None] | None
        require_session_id = WebRunService.require_session_id
        require_source = WebRunService.require_source
        require_user = WebRunService.require_user
        root: Path

    """Task APIs mixed into the backwards-compatible ``WebRunService`` facade."""

    @staticmethod
    def _plan_summary(plan: dict[str, Any]) -> dict[str, Any]:
        steps = []
        for item in plan.get("steps") or []:
            if not isinstance(item, dict):
                continue
            steps.append(
                {
                    "step_id": str(item.get("step_id") or ""),
                    "title": str(item.get("title") or ""),
                    "description": str(item.get("description") or ""),
                    "status": str(item.get("status") or "pending"),
                    "depends_on": [str(value) for value in (item.get("depends_on") or [])],
                    "critical": bool(item.get("critical", True)),
                    "tool_name": str(item.get("tool_name") or ""),
                    "tool_arguments": dict(item.get("tool_arguments") or {}),
                    "result": item.get("result"),
                    "error": item.get("error"),
                    "started_at": str(item.get("started_at") or ""),
                    "finished_at": str(item.get("finished_at") or ""),
                }
            )
        completed = sum(item["status"] in {"completed", "skipped"} for item in steps)
        summary = {
            "plan_id": str(plan.get("plan_id") or ""),
            "title": str(plan.get("title") or ""),
            "description": str(plan.get("description") or ""),
            "status": str(plan.get("status") or "pending"),
            "auto_accept": bool(plan.get("auto_accept", False)),
            **({"approval_deadline": plan["approval_deadline"]} if plan.get("approval_deadline") is not None else {}),
            "reminder": str(plan.get("reminder") or ""),
            "source": str(plan.get("source") or ""),
            "session_id": str(plan.get("session_id") or ""),
            "current_step": str(plan.get("current_step") or ""),
            "revision": int(plan.get("revision") or 1),
            "created_at": str(plan.get("created_at") or ""),
            "updated_at": str(plan.get("updated_at") or ""),
            "progress": {
                "completed": completed,
                "total": len(steps),
                "percent": round(completed * 100 / len(steps)) if steps else 0,
            },
            "steps": steps,
        }
        # Plans are returned directly by the browser-facing /tasks endpoint.
        # Redact both known credential keys and credential-like strings in
        # legacy rows before they leave the service boundary.
        return _redact_plan_revision(summary)

    @staticmethod
    def _cron_summary(task: dict[str, Any]) -> dict[str, Any]:
        summary = {
            "task_id": str(task.get("task_id") or ""),
            "title": str(task.get("title") or ""),
            "user_defined": task.get("exec_mode") != "system",
            "status": str(task.get("status") or "enabled"),
            "type": str(task.get("type") or ""),
            "next_run_at": str(task.get("next_run_at") or ""),
            "latest_run_at": str(task.get("latest_run_at") or ""),
            "created_at": str(task.get("created_at") or ""),
        }
        if task.get("type") == "daily":
            if isinstance(task.get("times"), list):
                summary["times"] = list(task["times"])
            else:
                summary["time"] = str(task.get("time") or "")
        elif task.get("type") in {"weekly", "monthly"}:
            if isinstance(task.get("times"), list):
                summary["times"] = list(task["times"])
            else:
                summary["time"] = str(task.get("time") or "")
            if task.get("type") == "weekly":
                summary["weekdays"] = list(task.get("weekdays") or [])
            else:
                summary["month_days"] = list(task.get("month_days") or [])
        elif task.get("type") == "recurring":
            summary["interval_seconds"] = int(task.get("interval_seconds") or 0)
        for field in ("start_date", "end_date", "max_runs", "successful_runs", "timeout", "no_timeout"):
            if task.get(field) not in (None, ""):
                summary[field] = task[field]
        if task.get("last_stop_reason"):
            summary["last_stop_reason"] = str(task["last_stop_reason"])
        if summary["user_defined"]:
            for field in (*CRON_RETRY_DEFAULTS, "retry_attempts", "retry_at", "occurrence_id", "attempt_id",
                          "last_failure"):
                if field in task:
                    summary[field] = task[field]
        summary["last_state"] = (
            "never" if not task.get("latest_run_at") else str(task.get("status") or "completed")
        )
        return summary

    @classmethod
    def _cron_detail(cls, task: dict[str, Any]) -> dict[str, Any]:
        detail = cls._cron_summary(task)
        detail["exec_mode"] = str(task.get("exec_mode") or "agent")
        if detail["user_defined"]:
            detail["prompt"] = _redact_plan_revision(str(task.get("prompt") or ""))
        return detail

    def tasks(
        self,
        user: Any,
        *,
        source: Any = "web",
        session_id: Any = "",
    ) -> dict[str, Any]:
        name = self.require_user(user)
        normalized_source = self.require_source(source)
        normalized_session = self.require_session_id(session_id) if session_id else ""
        plans = [
            self._plan_summary(item)
            for item in PlanStore(self.root, name).list_plans()
            if str(item.get("source") or "").strip() == normalized_source
            and (
                not normalized_session
                or str(item.get("session_id") or "").strip() == normalized_session
            )
        ]
        crons = [self._cron_summary(item) for item in CronStore(self.root, name).list_tasks()]
        plans.sort(key=lambda item: item["updated_at"], reverse=True)
        crons.sort(
            key=lambda item: item.get("latest_run_at") or item.get("created_at") or "",
            reverse=True,
        )
        active_statuses = {"approved", "running", "paused"}
        waiting_statuses = {"pending", "approved", "paused"}
        executions: list[dict[str, Any]] = []
        for plan in plans:
            for step in plan.get("steps", []):
                if not isinstance(step, dict) or not step.get("finished_at"):
                    continue
                executions.append(
                    {
                        "kind": "plan_step",
                        "record_id": f"{plan['plan_id']}:{step['step_id']}",
                        "task_id": plan["plan_id"],
                        "title": step.get("title", ""),
                        "status": step.get("status", ""),
                        "updated_at": step.get("finished_at", ""),
                        "result": _redact_plan_revision(step.get("result")),
                        "error": _redact_plan_revision(step.get("error")),
                    }
                )
        cron_titles = {str(task.get("task_id") or ""): str(task.get("title") or "") for task in crons}
        system_cron_ids = {
            str(task.get("task_id") or "")
            for task in CronStore(self.root, "__system__", system=True).list_tasks()
            if str(task.get("task_id") or "")
        }
        log_store = LogStore(self.root)
        cron_records = log_store.list_cron(
            name,
            limit=100,
            exclude_task_ids=system_cron_ids,
            task_hub_visible_only=True,
        )
        for record in cron_records:
            executions.append(
                {
                    "kind": "cron",
                    "user_defined": True,
                    "task_id": str(record.get("task_id") or ""),
                    "record_id": str(record.get("id") or ""),
                    "title": cron_titles.get(str(record.get("task_id") or ""), str(record.get("task_id") or "定时任务")),
                    "status": str(record.get("status") or "unknown"),
                    "updated_at": str(record.get("executed_at") or ""),
                    "duration_ms": int(record.get("duration_ms") or 0),
                    "result": _redact_plan_revision(record.get("result")),
                    "error": _redact_plan_revision(record.get("error")),
                    **{key: record[key] for key in ("occurrence_id", "attempt_id", "run_attempt", "next_retry_at", "attempt_status",
                                                    "failure_category", "failure_code") if key in record},
                }
            )
        executions = visible_executions(self.root, name, executions)
        executions.sort(key=lambda item: str(item.get("updated_at") or ""), reverse=True)
        return {
            "user": name,
            "summary": {
                "active_plans": sum(item["status"] in active_statuses for item in plans),
                "waiting_plans": sum(item["status"] in waiting_statuses for item in plans),
                "enabled_crons": sum(item["status"] in {"enabled", "retry_wait"} for item in crons),
                "completed_plans": sum(item["status"] == "completed" for item in plans),
            },
            "plans": plans,
            "cron_tasks": crons,
            "executions": executions[:100],
        }

    def _require_plan_session(
        self,
        store: PlanStore,
        plan_id: str,
        session_id: Any,
        source: Any = "web",
    ) -> dict[str, Any]:
        expected_source = self.require_source(source)
        expected_session = str(session_id or "").strip()
        if not expected_session:
            raise InvalidRequestError("任务计划操作缺少 session_id 对话身份")
        plan = store.read(plan_id)
        if (
            str(plan.get("source") or "") != expected_source
            or str(plan.get("session_id") or "") != expected_session
        ):
            raise InvalidRequestError("当前对话空间不能访问其他对话空间的任务计划")
        return plan

    def create_plan(
        self,
        user: Any,
        payload: Any,
        session_id: Any = "",
        source: Any = "web",
    ) -> dict[str, Any]:
        name = self.require_user(user)
        if not isinstance(payload, dict):
            raise InvalidRequestError("计划必须是对象")
        normalized_source = self.require_source(source)
        normalized_session = self.require_session_id(session_id)
        if find_index_record(
            self.root,
            name,
            normalized_source,
            normalized_session,
        ) is None:
            raise NotFoundError(f"会话不存在：{normalized_session}")
        try:
            plan = normalize_plan(
                plan_id=payload.get("plan_id"),
                title=payload.get("title", ""),
                description=payload.get("description", ""),
                user=name,
                source=normalized_source,
                session_id=normalized_session,
                steps=payload.get("steps") or [],
                auto_accept=payload.get("auto_accept", False),
                reminder=payload.get("reminder", ""),
                status=payload.get("status", "pending"),
                current_step=payload.get("current_step"),
            )
            stored = PlanStore(self.root, name).create(plan)
        except (PlanError, KeyError, TypeError, ValueError) as exc:
            raise InvalidRequestError(f"计划校验失败：{exc}") from None
        if stored.get("status") == "approved" and self.plan_waker is not None:
            self.plan_waker()
        return {"user": name, "plan": self._plan_summary(stored), "updated": True}

    def edit_plan(
        self,
        user: Any,
        plan_id: Any,
        payload: Any,
        session_id: Any,
        source: Any = "web",
    ) -> dict[str, Any]:
        name = self.require_user(user)
        if not isinstance(payload, dict):
            raise InvalidRequestError("计划修改必须是对象")
        changes = {
            key: payload[key]
            for key in ("title", "description", "steps")
            if key in payload
        }
        store = PlanStore(self.root, name)
        try:
            current = self._require_plan_session(store, str(plan_id), session_id, source)
            config = load_config(name, self.root)
            auto_retry_on_fix = (
                (config.get("task_plan") or {}).get("auto_retry_on_fix", False)
                is True
            )
            stored = edit_plan_fields(
                store,
                str(plan_id),
                expected_revision=payload.get("revision"),
                changes=changes,
                auto_retry_on_fix=auto_retry_on_fix,
            )
        except PlanNotFoundError as exc:
            raise NotFoundError(str(exc)) from None
        except PlanConflictError as exc:
            raise PlanRevisionConflictError(str(exc)) from None
        except (PlanError, KeyError, TypeError, ValueError) as exc:
            raise InvalidRequestError(f"计划修改失败：{exc}") from None
        if stored.get("status") == "approved" and self.plan_waker is not None:
            self.plan_waker()
        activated, activation_reason = plan_fix_activation_result(
            current,
            stored,
            auto_retry_on_fix=auto_retry_on_fix,
        )
        return {
            "user": name,
            "plan": self._plan_summary(stored),
            "updated": True,
            "activated": activated,
            "reason": activation_reason,
        }

    def retry_plan_step(
        self,
        user: Any,
        plan_id: Any,
        step_id: Any,
        payload: Any,
        session_id: Any,
        source: Any = "web",
    ) -> dict[str, Any]:
        name = self.require_user(user)
        if not isinstance(payload, dict):
            raise InvalidRequestError("步骤重试参数必须是对象")
        store = PlanStore(self.root, name)
        try:
            current = self._require_plan_session(store, str(plan_id), session_id, source)
            config = load_config(name, self.root)
            auto_retry_on_fix = (
                (config.get("task_plan") or {}).get("auto_retry_on_fix", False)
                is True
            )
            stored = reset_plan_step(
                store,
                str(plan_id),
                str(step_id),
                expected_revision=payload.get("revision"),
                activate_paused=True,
                auto_retry_on_fix=auto_retry_on_fix,
            )
        except PlanNotFoundError as exc:
            raise NotFoundError(str(exc)) from None
        except PlanConflictError as exc:
            raise PlanRevisionConflictError(str(exc)) from None
        except (PlanError, KeyError, TypeError, ValueError) as exc:
            raise InvalidRequestError(f"步骤重试失败：{exc}") from None
        if stored.get("status") == "approved" and self.plan_waker is not None:
            self.plan_waker()
        activated, activation_reason = plan_fix_activation_result(
            current,
            stored,
            auto_retry_on_fix=auto_retry_on_fix,
        )
        return {
            "user": name,
            "plan": self._plan_summary(stored),
            "step_id": str(step_id),
            "action": "retry_step",
            "updated": True,
            "activated": activated,
            "reason": activation_reason,
        }

    def list_plan_revisions(
        self,
        user: Any,
        plan_id: Any,
        session_id: Any,
        source: Any = "web",
    ) -> dict[str, Any]:
        name = self.require_user(user)
        store = PlanStore(self.root, name)
        normalized_plan_id = str(plan_id)
        try:
            self._require_plan_session(store, normalized_plan_id, session_id, source)
            revisions = [
                _redact_plan_revision(item)
                for item in store.list_revisions(normalized_plan_id)
            ]
        except PlanNotFoundError as exc:
            raise NotFoundError(str(exc)) from None
        except InvalidRequestError:
            raise
        except (PlanError, TypeError, ValueError) as exc:
            raise InvalidRequestError(f"计划修订读取失败：{exc}") from None
        return {
            "user": name,
            "plan_id": normalized_plan_id,
            "revisions": revisions,
            "total": len(revisions),
        }

    def get_plan_revision(
        self,
        user: Any,
        plan_id: Any,
        revision: Any,
        session_id: Any,
        source: Any = "web",
    ) -> dict[str, Any]:
        name = self.require_user(user)
        store = PlanStore(self.root, name)
        normalized_plan_id = str(plan_id)
        try:
            normalized_revision = int(revision)
            self._require_plan_session(store, normalized_plan_id, session_id, source)
            plan = store.get_revision(normalized_plan_id, normalized_revision)
        except PlanNotFoundError as exc:
            raise NotFoundError(str(exc)) from None
        except InvalidRequestError:
            raise
        except (PlanError, TypeError, ValueError) as exc:
            raise InvalidRequestError(f"计划修订读取失败：{exc}") from None
        return {
            "user": name,
            "plan_id": normalized_plan_id,
            "revision": normalized_revision,
            "plan": _redact_plan_revision(plan),
        }

    def rollback_plan(
        self,
        user: Any,
        plan_id: Any,
        revision: Any,
        current_revision: Any,
        session_id: Any,
        source: Any = "web",
    ) -> dict[str, Any]:
        name = self.require_user(user)
        store = PlanStore(self.root, name)
        normalized_plan_id = str(plan_id)
        try:
            normalized_revision = int(revision)
            normalized_current_revision = int(current_revision)
            self._require_plan_session(store, normalized_plan_id, session_id, source)
            stored = store.rollback(
                normalized_plan_id,
                normalized_revision,
                expected_revision=normalized_current_revision,
            )
        except PlanNotFoundError as exc:
            raise NotFoundError(str(exc)) from None
        except PlanConflictError as exc:
            raise PlanRevisionConflictError(str(exc)) from None
        except InvalidRequestError:
            raise
        except (PlanError, TypeError, ValueError) as exc:
            raise InvalidRequestError(f"计划回滚失败：{exc}") from None
        if stored.get("status") == "approved" and self.plan_waker is not None:
            self.plan_waker()
        return {
            "user": name,
            "plan_id": normalized_plan_id,
            "target_revision": normalized_revision,
            "plan": self._plan_summary(stored),
            "updated": True,
        }

    def command_plan(
        self,
        user: Any,
        plan_id: Any,
        action: Any,
        session_id: Any = "",
        source: Any = "web",
    ) -> dict[str, Any]:
        name = self.require_user(user)
        normalized_action = str(action or "").strip().casefold()
        normalized_source = self.require_source(source)
        normalized_session = self.require_session_id(session_id)
        store = PlanStore(self.root, name)
        try:
            self._require_plan_session(
                store,
                str(plan_id),
                normalized_session,
                normalized_source,
            )
            if normalized_action == "pause":
                stored = pause_plan(self.root, name, str(plan_id))
            elif normalized_action == "cancel":
                stored = cancel_plan(self.root, name, str(plan_id))
            else:
                raise InvalidRequestError("计划状态指令只允许 pause 或 cancel")
        except PlanNotFoundError as exc:
            raise NotFoundError(str(exc)) from None
        except InvalidRequestError:
            raise
        except (PlanError, RuntimeError, ValueError) as exc:
            raise ConflictError(str(exc)) from None
        return {
            "user": name,
            "plan": self._plan_summary(stored),
            "action": normalized_action,
            "updated": True,
        }

    def delete_plan(
        self,
        user: Any,
        plan_id: Any,
        session_id: Any = "",
        source: Any = "web",
    ) -> dict[str, Any]:
        name = self.require_user(user)
        normalized_source = self.require_source(source)
        normalized_session = self.require_session_id(session_id)
        store = PlanStore(self.root, name)
        try:
            current = self._require_plan_session(
                store,
                str(plan_id),
                normalized_session,
                normalized_source,
            )
        except PlanNotFoundError as exc:
            raise NotFoundError(str(exc)) from None
        if str(current.get("status") or "") == "running":
            raise ConflictError("运行中的任务计划不能删除，请先暂停或取消")
        try:
            deleted = store.delete(str(plan_id))
        except PlanError as exc:
            raise ConflictError(str(exc)) from None
        if not deleted:
            raise NotFoundError(f"计划不存在：{plan_id}")
        return {"user": name, "plan_id": str(plan_id), "deleted": True}

    def _cron_payload(
        self,
        user: str,
        payload: dict[str, Any],
        current: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        validate_cron_input(payload, current)
        source = {**(current or {}), **payload}
        if "time" in payload:
            source.pop("times", None)
        if "times" in payload:
            source.pop("time", None)
        task_type = source.get("type")
        if "type" in payload:
            previous_type = current.get("type") if current else None
            if task_type != "recurring":
                source.pop("interval_seconds", None)
            if task_type not in {"daily", "weekly", "monthly"}:
                source.pop("time", None)
                source.pop("times", None)
            if task_type != "weekly":
                source.pop("weekdays", None)
            if task_type != "monthly":
                source.pop("month_days", None)
            if current is not None and previous_type != task_type and task_type == "once":
                source.pop("start_date", None)
                source.pop("end_date", None)
                source.pop("max_runs", None)
        interval = source.get("interval_seconds")
        if task_type == "recurring" and (
            isinstance(interval, bool) or not isinstance(interval, int) or interval < 60
        ):
            raise InvalidRequestError("recurring interval_seconds 必须是 ≥ 60 的整数")
        max_runs = source.get("max_runs")
        if max_runs is not None and (
            isinstance(max_runs, bool) or not isinstance(max_runs, int) or max_runs < 1
        ):
            raise InvalidRequestError("max_runs 必须是 ≥ 1 的整数或 null")
        try:
            timeout_fields = cron_timeout_fields(payload, current=current)
            retry_fields = cron_retry_fields(payload, current=current)
            schedule_changed = current is None or any(
                field in payload and (
                    (payload[field] or "") != (current.get(field) or "") if field in {"start_date", "end_date"}
                    else payload[field] != current.get(field)
                )
                for field in ("type", "time", "times", "weekdays", "month_days", "interval_seconds",
                              "start_date", "end_date", "next_run_at")
            )
            reenabled = current is not None and current["status"] != "enabled" and source.get("status") == "enabled"
            status = source.get("status", "enabled")
            if not reenabled and status not in UNSCHEDULED_STATUSES and schedule_changed:
                source["next_run_at"] = compute_next_run(source)
                if not source["next_run_at"]:
                    raise CronError("调度范围内已经没有可执行时间")
            return normalize_task(
                task_id=source.get("task_id"),
                title=source.get("title", ""),
                prompt=source.get("prompt", ""),
                user=user,
                type=task_type,
                interval_seconds=interval,
                time=source.get("time"),
                times=(checked_747 if isinstance(checked_747 := source.get("times"), list) else None),
                weekdays=(checked_748 if isinstance(checked_748 := source.get("weekdays"), list) else None),
                month_days=(checked_749 if isinstance(checked_749 := source.get("month_days"), list) else None),
                start_date=str(source.get("start_date") or ""),
                end_date=str(source.get("end_date") or ""),
                max_runs=max_runs,
                **timeout_fields,
                **retry_fields,
                successful_runs=int(source.get("successful_runs") or 0),
                next_run_at=source.get("next_run_at", ""),
                latest_run_at=source.get("latest_run_at", ""),
                status=status,
                created_at=source.get("created_at", ""),
                exec_mode=source.get("exec_mode", "agent"),
                last_stop_reason=source.get("last_stop_reason", ""),
                current=current,
            )
        except (CronError, KeyError, TypeError, ValueError) as exc:
            raise InvalidRequestError(f"定时任务校验失败：{exc}") from None

    def create_cron(self, user: Any, payload: Any) -> dict[str, Any]:
        name = self.require_user(user)
        if not isinstance(payload, dict):
            raise InvalidRequestError("定时任务必须是对象")
        task = self._cron_payload(name, payload)
        try:
            stored = CronStore(self.root, name).create(task)
        except CronConflictError as exc:
            raise ConflictError(str(exc)) from None
        except CronError as exc:
            raise InvalidRequestError(str(exc)) from None
        return {"user": name, "cron_task": self._cron_summary(stored), "updated": True}

    def get_cron(self, user: Any, task_id: Any) -> dict[str, Any]:
        name = self.require_user(user)
        try:
            task = CronStore(self.root, name).read(str(task_id))
        except CronNotFoundError as exc:
            raise NotFoundError(str(exc)) from None
        detail = self._cron_detail(task)
        records = LogStore(self.root).list_cron_for_task(name, task["task_id"], limit=50)
        fields = ("id", "task_id", "executed_at", "status", "duration_ms", "occurrence_id", "attempt_id",
                  "run_attempt", "next_retry_at", "failure_category", "failure_code", "attempt_status")
        detail["occurrences"] = group_cron_runs([{key: record[key] for key in fields if key in record}
                                                 for record in records])
        return {"user": name, "cron_task": detail}

    def update_cron(self, user: Any, task_id: Any, payload: Any) -> dict[str, Any]:
        name = self.require_user(user)
        if not isinstance(payload, dict):
            raise InvalidRequestError("定时任务更新必须是对象")
        store = CronStore(self.root, name)
        try:
            if payload == {"status": "cancelled"}:
                stored, requested = cancel_user_task(self.root, name, str(task_id))
                return {"user": name, "cron_task": self._cron_summary(stored), "updated": not requested,
                        "cancellation_requested": requested}
            if payload.get("status") == "cancelled":
                raise InvalidRequestError("取消任务不能同时修改任务配置")
            stored = store.update(str(task_id), lambda current: self._cron_payload(name, payload, current),
                                  require_idle=True)
        except CronNotFoundError as exc:
            raise NotFoundError(str(exc)) from None
        except CronConflictError as exc:
            raise ConflictError(str(exc)) from None
        except CronError as exc:
            raise InvalidRequestError(str(exc)) from None
        return {"user": name, "cron_task": self._cron_summary(stored), "updated": True}

    def delete_cron(self, user: Any, task_id: Any) -> dict[str, Any]:
        name = self.require_user(user)
        try:
            deleted = CronStore(self.root, name).delete(str(task_id))
        except CronConflictError as exc:
            raise ConflictError(str(exc)) from None
        if not deleted:
            raise NotFoundError(f"定时任务不存在：{task_id}")
        return {"user": name, "task_id": str(task_id), "deleted": True}
