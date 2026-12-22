"""Framework-owned system cron execution adapters."""

from __future__ import annotations

import threading
from pathlib import Path
from typing import Any, Callable

from run.agents import AgentRunner


def execute_memory_promotion(
    root: Path,
    user: str,
    *,
    config: dict[str, Any],
    provider_factory: Callable[[dict[str, Any]], Any],
    cancel_event: threading.Event | None,
) -> dict[str, Any]:
    from cron.review_due import scan_and_promote

    result = scan_and_promote(
        root=root,
        user=user,
        config=config,
        provider_factory=provider_factory,
        cancel_event=cancel_event,
    )
    if isinstance(result, dict):
        result["data_changed"] = any(
            bool(result.get(key))
            for key in ("deleted", "promotions", "applied")
        )
    return result


def execute_memory_defrag(
    root: Path, user: str, *, cancel_event: threading.Event | None,
    config: dict[str, Any] | None = None, provider_factory=None, task_id="memory_daily_consolidate",
) -> dict[str, Any]:
    from run.agents import AgentCancelledError, AgentRunError
    from run.memory import (
        DefragBusyError, MaintenanceCancelled, MemoryStore, apply_maintenance,
        memory_maintenance_mode, memory_writer_lease, merge_exact, prepare_maintenance,
        retry_pending_archives, utc_now,
    )

    def cancelled():
        return cancel_event is not None and cancel_event.is_set()

    if cancelled():
        return {"status": "cancelled", "data_changed": False}
    store = MemoryStore(root, user, config or {})
    mode = memory_maintenance_mode(store.config)
    try:
        lease = memory_writer_lease(root, user)
    except DefragBusyError:
        return {"status": "skipped", "reason": "memory_defrag_busy", "data_changed": False}
    try:
        stats: dict[str, Any] = {"status": "completed", "mode": mode, "data_changed": False,
                                 "requested": 0, "archive_pending": 0}
        if store.database_path().is_file():
            stats.update(merge_exact(store, utc_now(), cancelled, preview=mode == "preview"))
            stats["data_changed"] = bool(stats["merged"])
            if mode == "auto" and not cancelled():
                batch = prepare_maintenance(store)
                if batch and provider_factory is None:
                    stats.update(status="partial", reason="provider_unavailable")
                elif batch and not cancelled():
                    try:
                        runner = AgentRunner(root, user, config=store.config, provider_factory=provider_factory)
                        runner.memory_review_leased = True
                        result = runner.run("memory_temporary_important", batch.request(),
                                            cancel_event=cancel_event, task_id=task_id)
                        update = apply_maintenance(store, batch, result.data, cancelled)
                        update["data_changed"] |= stats["data_changed"]
                        update["more"] |= stats["more"]
                        stats.update(update)
                    except (MaintenanceCancelled, AgentCancelledError):
                        stats["status"] = "cancelled"
                    except (AgentRunError, ValueError) as exc:
                        stats.update(status="partial" if stats["data_changed"] else "failed",
                                     reason=type(exc).__name__)
            stats["archive_pending"] = retry_pending_archives(store, cancelled)
        if cancelled():
            stats["status"] = "cancelled"
        elif stats["status"] == "completed" and any(stats.get(k) for k in ("archive_pending", "stale", "rejected", "deferred")):
            stats["status"] = "partial"
        return stats
    finally:
        lease.release()


def start_important_review(root: Path, user: str, config: dict[str, Any]) -> dict[str, Any]:
    from provider.factory import create_provider
    from uuid import uuid4

    result = execute_memory_review(
        root, user, config=config, trigger="periodic_scan", provider_factory=create_provider,
        cancel_event=None, task_id="important-manual-" + uuid4().hex, background=True,
    )
    return {"status": "running", "started": result["status"] == "running"}


def execute_memory_review(
    root: Path,
    user: str,
    *,
    trigger: str,
    config: dict[str, Any],
    provider_factory: Callable[[dict[str, Any]], Any],
    cancel_event: threading.Event | None,
    task_id: str,
    background: bool = False,
) -> dict[str, Any]:
    from cron.important_review import ImportantReview

    def review():
        return _run_memory_review(root, user, trigger, config, provider_factory, cancel_event, task_id)

    return ImportantReview(root, user).run(review, background=background)


def _run_memory_review(
    root: Path, user: str, trigger: str, config: dict[str, Any],
    provider_factory: Callable[[dict[str, Any]], Any], cancel_event: threading.Event | None, task_id: str,
) -> dict[str, Any]:
    if cancel_event is not None and cancel_event.is_set():
        return {"status": "cancelled", "action": trigger, "user": user}
    from run.memory import MemoryStore, review_mode, retry_conversions
    store = MemoryStore(root, user, config)
    runner = AgentRunner(root, user, config=config, provider_factory=provider_factory)
    from plugins.memory_manage.important_view import export_portrait
    delivery = export_portrait(store)
    if delivery == "pending":
        return {"status": "failed", "action": trigger, "user": user,
                "memory_update": {"export": delivery}, "data_changed": False}
    # A blocked export requires a new authorized selection, not another write of the old body.
    runner.memory_review_leased = True
    errors = retry_conversions(store, runner, cancel_event)
    mode = "rebuild" if task_id.startswith("important-manual-") else review_mode(store)
    if mode == "unchanged":
        return {"status": "unchanged", "action": trigger, "data_changed": False, "errors": errors,
                "classification_pending": 0}
    payload: dict[str, Any] = {"trigger": trigger}
    if mode == "classification_only":
        payload["classification_only"] = True
    result = runner.run(
        "memory_temporary_important",
        payload,
        cancel_event=cancel_event,
        task_id=task_id,
    )
    response = {
        "status": "completed",
        "action": trigger,
        "errors": errors,
        "user": user,
        "data": result.data if isinstance(getattr(result, "data", None), dict) else {},
    }
    update = (
        result.metadata.get("important_memory_update")
        if isinstance(getattr(result, "metadata", None), dict)
        else None
    )
    if isinstance(update, dict):
        response["memory_update"] = update
        response.update({key: value for key, value in update.items() if key.startswith("classification_")})
        if update.get("classification_pending"):
            response["status"] = "partial"
        response["data_changed"] = any(
            bool(update.get(key))
            for key in (
                "featured",
                "reference_corrections",
                "created",
                "updated",
                "deleted",
                "changed",
                "promoted",
            )
        )
    else:
        response["data_changed"] = False
    return response


def execute_session_sweep(
    root: Path,
    user: str,
    *,
    config: dict[str, Any],
) -> dict[str, Any]:
    from run.memory import reconcile_memory_sources
    from run.scheduler import SESSION_IDLE_CLOSE_SECONDS, sweep_idle_sessions

    cron_config = (
        checked_293 if isinstance(checked_293 := config.get("cron"), dict) else {}
    )
    raw_idle = cron_config.get("session_idle_close_seconds")
    try:
        idle_seconds = (
            max(3600, int(raw_idle))
            if raw_idle is not None
            else SESSION_IDLE_CLOSE_SECONDS
        )
    except (TypeError, ValueError):
        idle_seconds = SESSION_IDLE_CLOSE_SECONDS
    result = sweep_idle_sessions(root, user, idle_seconds=idle_seconds)
    reconciled = reconcile_memory_sources(root, user)
    if reconciled:
        result["pruned_memory_source_archives"] = reconciled
    result["data_changed"] = any(
        int(result.get(key) or 0) > 0
        for key in ("closed", "requeued_closed", "queued_memory", "queued_summary", "pruned_memory_source_archives")
    )
    return result


__all__ = [
    "execute_memory_promotion",
    "execute_memory_review",
    "execute_session_sweep",
]
