"""In-memory scheduler task and bounded snapshot contract."""
from __future__ import annotations

import copy
import threading
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Callable, Literal
from events import RunEvent
from provider.protocol.diagnostics import safe_provider_message
from run.agents.contracts import (
    AgentCancelledError, AgentInputError, AgentOutputError, AgentRunResult,
    AgentTimeoutError, AgentToolLimitError, bounded_schema_hint,
)
from run.retry import HOST_CONTROL_EXCEPTIONS


TaskStatus = Literal[
    "queued",
    "running",
    "completed",
    "failed",
    "cancelled",
    "timed_out",
    "timed_out_running",
    "tool_limit",
]

_ERROR_DETAIL_FIELDS = (
    "category",
    "code",
    "status_code",
    "retryable",
    "retry_after_ms",
    "retry_attempts",
    "retry_max_attempts",
    "retry_exhausted",
    "retry_budget_exhausted",
    "stop_reason",
    "process_terminated",
    "schema_hint",
)


def _agent_task_error_detail(error: BaseException) -> dict[str, Any]:
    """Keep a bounded, classified error snapshot for scheduler clients."""

    fallback = error.fallback_message if isinstance(error, AgentOutputError) else "子代理任务失败"
    detail: dict[str, Any] = {
        "message": safe_provider_message(str(error), fallback),
        "exception_type": type(error).__name__,
        "stop_reason": ("tool_budget_exhausted" if isinstance(error, AgentToolLimitError)
                        else "timeout" if isinstance(error, AgentTimeoutError)
                        else "cancelled" if isinstance(error, AgentCancelledError)
                        else "host_exception" if isinstance(error, HOST_CONTROL_EXCEPTIONS)
                        else "execution_error"),
    }
    for field_name in _ERROR_DETAIL_FIELDS:
        value = getattr(error, field_name, None)
        if field_name == "schema_hint" and isinstance(error, AgentInputError) and isinstance(value, dict):
            detail["message"] = detail["message"][:160]
            detail[field_name] = bounded_schema_hint(value, limit=600 - len(detail["message"]))
        elif isinstance(value, (bool, int, float)):
            detail[field_name] = value
        elif isinstance(value, str) and value.strip():
            detail[field_name] = value.strip()[:160]
    return detail


@dataclass(slots=True)
class AgentTask:
    id: str
    agent: str
    input_data: dict[str, Any]
    source: str = ""
    session_id: str = ""
    status: TaskStatus = "queued"
    submission_order: int = 0
    created_at: str = field(default_factory=lambda: datetime.now(timezone.utc).isoformat())
    started_at: str = ""
    finished_at: str = ""
    timeout: float | None = None
    survival_seconds: float = 120.0
    completed_after_timeout: bool = False
    model_override: str | None = None
    max_tokens: int | None = None
    config: dict[str, Any] | None = field(default=None, repr=False)
    job: Callable[[threading.Event], Any] | None = field(default=None, repr=False)
    serial: bool = True
    result_handler: Callable[[AgentRunResult], None] | None = field(default=None, repr=False)
    event_callback: Callable[[RunEvent], None] | None = field(default=None, repr=False)
    result: Any = None
    error: dict[str, Any] | None = None
    host_exception: BaseException | None = field(default=None, repr=False)
    cancel_event: threading.Event = field(default_factory=threading.Event, repr=False)
    done_event: threading.Event = field(default_factory=threading.Event, repr=False)
    ledger: Any = field(default=None, repr=False)
    run_count: int = 1
    resumable: bool = False
    resume_state: dict[str, Any] | None = field(default=None, repr=False)
    previous_elapsed_ms: int = 0
    max_tool_calls: int | None = None
    progress: dict[str, Any] = field(default_factory=dict)
    origin_task_id: str = ""
    store_definition_digest: str = ""
    allowed_tools: frozenset[str] | None = None

    @property
    def scope(self) -> tuple[str, str]:
        return self.source, self.session_id

    def snapshot(self) -> dict[str, Any]:
        result = self.result
        error = self.error or {}
        resumable_status = self.status in {"timed_out", "tool_limit"} or (
            self.status == "failed"
            and error.get("code") == "output_truncated"
            and error.get("process_terminated") is True
        )
        if isinstance(result, AgentRunResult):
            result_snapshot: Any = {
                "agent": result.agent,
                "data": copy.deepcopy(result.data),
                "usage": copy.deepcopy(result.usage),
                "model": result.model,
                "metadata": copy.deepcopy(result.metadata),
            }
        elif result is not None:
            result_snapshot = copy.deepcopy(result)
        else:
            result_snapshot = None
        return {
            "id": self.id,
            "agent": self.agent,
            "source": self.source,
            "session_id": self.session_id,
            "status": self.status,
            "submission_order": self.submission_order,
            "created_at": self.created_at,
            "started_at": self.started_at,
            "finished_at": self.finished_at,
            "timeout": self.timeout,
            "survival_seconds": self.survival_seconds,
            "completed_after_timeout": self.completed_after_timeout,
            "model_override": self.model_override,
            "result": result_snapshot,
            "error": copy.deepcopy(self.error),
            "run_count": self.run_count,
            "resumable": self.resumable and resumable_status,
            "budget": copy.deepcopy((result.metadata if isinstance(result, AgentRunResult) else {}).get("budget") or self.progress.get("budget") or {}),
            "progress": copy.deepcopy(self.progress),
            "origin_task_id": self.origin_task_id,
            "usage": copy.deepcopy(result.usage if isinstance(result, AgentRunResult) else self.progress.get("usage") or {}),
            "stop_reason": (self.error or {}).get("stop_reason"),
            "previous_elapsed_ms": self.previous_elapsed_ms,
        }

