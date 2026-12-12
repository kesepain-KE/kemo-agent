"""User Cron attempt outcomes and the boundary for starting another attempt."""
from __future__ import annotations

from dataclasses import dataclass, replace
from typing import Any

from events import RunEvent
from run.agents import AgentCancelledError, AgentTimeoutError
from run.infra import EngineError, diagnostic_identifier
from run.retry.policy import FailureView, should_retry_new_run, view_from_error, view_from_exception


@dataclass(frozen=True)
class AttemptOutcome:
    status: str
    failure: FailureView = FailureView()
    terminal_event: str = "done"
    reason: str = ""
    unconfirmed: bool = False

    @classmethod
    def result(cls, result: dict[str, Any], *, function: bool = False) -> AttemptOutcome:
        status = result.get("status")
        if (status == "completed" or function and status == "skipped") and not result.get("error"):
            return cls("completed")
        failure = view_from_error(result)
        if status not in ("cancelled", "timed_out", "partial", "limited"):
            status = "cancelled" if failure.cancelled else "failed"
        reason = "timeout" if status == "timed_out" else "cancelled" if status == "cancelled" else ""
        if status == "timed_out" and not failure.category:
            failure = replace(failure, category="timeout")
        return cls(status, failure, reason=reason, unconfirmed=bool(
            result.get("unfinished_task_count") or result.get("unfinished_tasks")
            or failure.code == "stop_exit_unconfirmed",
        ))

    @classmethod
    def exception(cls, error: Exception) -> AttemptOutcome:
        failure = view_from_exception(error)
        if isinstance(error, AgentTimeoutError):
            return cls.stopped("timeout", unconfirmed=not error.process_terminated and error.completion_future is None)
        if isinstance(error, AgentCancelledError):
            return cls.stopped("cancelled", unconfirmed=not error.process_terminated and error.completion_future is None)
        if isinstance(error, EngineError):
            status = error.status if error.status in {"partial", "limited", "cancelled", "timed_out"} else "failed"
            if failure.cancelled and status == "failed":
                status = "cancelled"
            reason = "timeout" if status == "timed_out" else "cancelled" if status == "cancelled" else ""
            return cls(status, failure, error.terminal_event, reason, error.execution_unconfirmed)
        return cls("cancelled" if failure.cancelled else "failed", failure, "exception")

    @classmethod
    def stopped(cls, reason: str, *, unconfirmed: bool = False) -> AttemptOutcome:
        timeout = reason == "timeout"
        return cls(
            "timed_out" if timeout else "cancelled",
            FailureView(category="timeout" if timeout else "cancelled", code=reason,
                        phase="cron", exception_type="TimeoutError" if timeout else "",
                        cancelled=not timeout), "exception", reason, unconfirmed,
        )

    def with_stop(self, reason: str) -> AttemptOutcome:
        outcome = self.stopped(reason, unconfirmed=self.unconfirmed)
        if self.failure.code == "send_unconfirmed":
            return replace(outcome, failure=self.failure)
        if reason != "timeout" or self.failure.cancelled:
            return outcome
        if self.status == "timed_out":
            return replace(self, reason=reason)
        if self.status in {"partial", "limited"} or (
            (self.failure.retryable is not None or self.failure.category or self.failure.code
             or self.failure.exception_type) and not should_retry_new_run(self.failure)
        ):
            origin = self.failure.retryable_origin if self.failure.retryable is False else "cron_policy"
            if origin == "inner_budget":
                origin = "cron_policy"
            return replace(self, status="timed_out", reason=reason,
                           failure=replace(self.failure, retryable=False, retryable_origin=origin))
        return outcome

    def can_retry(self, task: dict[str, Any]) -> bool:
        if self.unconfirmed or self.failure.cancelled or self.failure.code in {"send_unconfirmed", "stop_exit_unconfirmed"}:
            return False
        if self.status == "timed_out":
            return task["retry_on_timeout"] and should_retry_new_run(self.failure)
        return self.status == "failed" and should_retry_new_run(self.failure)

    def summary(self, *, occurred_at: str, retryable: bool, exhausted: bool) -> dict[str, Any]:
        info = self.failure
        summary = {
            "status": self.status, "terminal_event": self.terminal_event, "occurred_at": occurred_at,
            "retryable": retryable, "retry_exhausted": exhausted,
            "retry_budget_exhausted": info.budget_exhausted, "cancelled": info.cancelled or self.status == "cancelled",
        }
        for field, value in (
            ("category", info.category or (self.status if self.status != "failed" else "unknown")),
            ("code", info.code or ("stop_exit_unconfirmed" if self.unconfirmed else self.reason or self.status)),
            ("phase", info.phase), ("exception_type", info.exception_type),
            ("retryable_origin", info.retryable_origin or "cron_policy"),
        ):
            if value:
                summary[field] = diagnostic_identifier(value)
        if info.status_code is not None and 100 <= info.status_code <= 599:
            summary["status_code"] = info.status_code
        return summary


class AttemptReceipts:
    """A failed delivery or unconfirmed tool exit must not trigger a new run."""

    def __init__(self) -> None:
        self.live: set[str] = set()
        self.detached = False
        self.send_unconfirmed = False

    @property
    def unconfirmed(self) -> bool:
        return self.detached or bool(self.live)

    def observe(self, event: RunEvent) -> None:
        meta = event.metadata
        if event.type == "tool_call_result":
            result, status = event.result, meta.get("status")
            key = meta.get("execution_id") or event.tool_call_id
        elif event.type == "subagent_progress" and meta.get("status") == "tool_finished":
            result, status = meta.get("result"), meta.get("tool_status")
            key = f"{meta.get('task_id', '')}:{meta.get('tool_call_id', '')}"
        else:
            return
        if status == "handed_off":
            self.detached = True
        if meta.get("execution_live") or status in {"stop_exit_unconfirmed", "timed_out_running"}:
            self.live.add(key)
        else:
            self.live.discard(key)
        if isinstance(result, dict):
            inner = result.get("result")
            for detail in (result, inner):
                error = detail.get("error") if isinstance(detail, dict) else None
                if isinstance(error, dict) and error.get("code") == "send_unconfirmed":
                    self.send_unconfirmed = True
