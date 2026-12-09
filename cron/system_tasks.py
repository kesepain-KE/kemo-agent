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


def execute_memory_defrag(root: Path, user: str, *, cancel_event: threading.Event | None) -> dict[str, Any]:
    from run.memory import DefragBusyError, scan_duplicates

    if cancel_event is not None and cancel_event.is_set():
        return {"status": "cancelled", "data_changed": False}
    try:
        result = scan_duplicates(root, user)
    except DefragBusyError:
        return {"status": "skipped", "reason": "memory_defrag_busy", "data_changed": False}
    return {
        "status": "partial" if result["archive_pending"] else "completed",
        "requested": len(result["pairs"]), "archive_pending": result["archive_pending"],
        "data_changed": bool(result["pairs"] or result["archive_pending"]),
    }


def execute_memory_review(
    root: Path,
    user: str,
    *,
    trigger: str,
    config: dict[str, Any],
    provider_factory: Callable[[dict[str, Any]], Any],
    cancel_event: threading.Event | None,
    task_id: str,
) -> dict[str, Any]:
    if cancel_event is not None and cancel_event.is_set():
        return {"status": "cancelled", "action": trigger, "user": user}
    result = AgentRunner(
        root,
        user,
        config=config,
        provider_factory=provider_factory,
    ).run(
        "memory_temporary_important",
        {"trigger": trigger},
        cancel_event=cancel_event,
        task_id=task_id,
    )
    response = {
        "status": "completed",
        "action": trigger,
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
