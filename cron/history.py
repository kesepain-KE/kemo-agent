"""Read projections for the existing user Cron execution log."""
from __future__ import annotations

from datetime import datetime
from pathlib import Path
from typing import Any

from run.infra import LogStore


def record_attempt(root: Path, user: str, task: dict[str, Any], result: dict[str, Any],
                   status: str, started: datetime, duration_ms: int) -> None:
    failure = result.get("last_failure", {})
    attempt = task["retry_attempts"] + 1
    run_result: dict[str, Any] = {"status": result["status"]}
    if task.get("_root_execution_id"):
        run_result["root_execution_id"] = task["_root_execution_id"]
    if task.get("_session_id"):
        run_result["session_id"] = task["_session_id"]
    LogStore(root).append_cron({
        "user": user, "task_id": task["task_id"], "executed_at": started.isoformat(),
        "status": ("retry_wait" if result["status"] == "retry_wait" else
                   "success" if status == "completed" else status),
        "duration_ms": duration_ms, "result": run_result,
        "occurrence_id": task["occurrence_id"], "attempt_id": task["attempt_id"],
        "run_attempt": attempt, "retry_attempts": task["retry_attempts"],
        "retry_at": result["retry_at"], "next_retry_at": result["retry_at"],
        "failure_category": failure.get("category", ""), "failure_code": failure.get("code", ""),
        "retry_trigger": task.get("last_failure", {}).get("status", "") if attempt > 1 else "",
        "attempt_status": status,
        "error": {**failure, "type": failure.get("exception_type", "")} if failure else None,
    })


def group_cron_runs(runs: list[dict[str, Any]]) -> list[dict[str, Any]]:
    groups: dict[tuple[str, str], dict[str, Any]] = {}
    for run in runs:
        occurrence = run.get("occurrence_id")
        key = run["task_id"], occurrence or run["id"]
        group = groups.setdefault(key, {
            "occurrence_id": occurrence, "latest_at": run["executed_at"], "attempts": [],
        })
        group["latest_at"] = max(group["latest_at"], run["executed_at"])
        group["attempts"].append(run)
    for group in groups.values():
        group["attempts"].sort(key=lambda run: run.get("run_attempt", 1))
    return sorted(groups.values(), key=lambda group: group["latest_at"], reverse=True)


def retry_statistics(runs: list[dict[str, Any]]) -> dict[str, int | float | None]:
    retries = [run for run in runs if (run.get("run_attempt") or 1) > 1]
    return {
        "sample_size": len(runs),
        "retry_attempts": len(retries),
        "timeout_retries": sum(run.get("retry_trigger") == "timed_out" for run in retries),
        "retry_success_rate": round(100 * sum(run["status"] == "success" for run in retries) / len(retries), 1)
        if retries else None,
    }
