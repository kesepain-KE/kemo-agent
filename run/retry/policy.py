"""Single retry decision point shared by conversation and subagent runs."""

from __future__ import annotations

from dataclasses import dataclass, replace
from typing import Any

from events import RunEvent


MAX_RETRIES = 5
MAX_ATTEMPTS = MAX_RETRIES + 1
BUDGET_EXHAUSTED = "retry_budget_exhausted"
PROGRESS_SIGNAL_EVENT_TYPES = frozenset({"tool_call_result"})
# Process control and resource exhaustion are not recoverable business failures.
HOST_CONTROL_EXCEPTIONS = (SystemExit, KeyboardInterrupt, GeneratorExit, MemoryError)
_INTERNAL_ERRORS = frozenset({
    "keyerror", "typeerror", "attributeerror", "assertionerror",
    "valueerror", "indexerror", "notimplementederror",
})
_DETERMINISTIC_CATEGORIES = frozenset({
    "internal_error", "auth_error", "authentication_error", "validation_error",
    "request_validation_error", "protocol_error", "gateway_protocol_error",
    "invalid_tool_arguments", "input_error",
})
_TRANSIENT_CATEGORIES = frozenset({
    "connection_error", "transport_error", "timeout", "upstream_error",
    "gateway_error", "execution_capacity", "tool_error",
    "provider_unavailable", "provider_incomplete", "output_truncated",
})
_TRANSIENT_ERRORS = frozenset({
    "timeouterror", "providertimeouterror", "connectionerror",
    "connectionreseterror", "connectionrefusederror", "connectionabortederror",
    "brokenpipeerror", "clienterror", "clientconnectionerror",
    "serverdisconnectederror", "urlerror", "remotedisconnected",
    "incompleteread", "providercongestionerror", "providerconnectionerror", "missingterminalevent",
    "agenttoolretryerror", "agentexecutioncapacityerror",
})
_NEW_RUN_EXCLUSIONS = frozenset({
    "authorization_error", "permission_denied", "validation", "content_filter", "content_filtered",
    "invalid_tool_arguments", "invalid_model_output", "output_schema_invalid",
    "tool_budget_exhausted", "tool_limit", "context_length_exceeded", "context_overflow",
    "context_budget_exhausted", "output_truncated", "max_output_tokens", "length",
    "send_unconfirmed", "stop_exit_unconfirmed", "interrupted_pending_confirmation",
    "retry_budget_exhausted",
})


def raise_if_host_exception(error: BaseException) -> None:
    """Guard best-effort handlers without turning host failures into warnings."""
    if isinstance(error, HOST_CONTROL_EXCEPTIONS):
        raise error


@dataclass(frozen=True, slots=True)
class FailureView:
    retryable: bool | None = None
    retryable_declared: bool = False
    category: str = ""
    code: str = ""
    status_code: int | None = None
    phase: str = "run"
    attempt_count: int | None = None
    retry_after_ms: int | None = None
    cancelled: bool = False
    budget_exhausted: bool = False
    exception_type: str = ""
    retryable_origin: str = ""
    incomplete_reason: str = ""


def _safe_int(value: Any) -> int | None:
    if isinstance(value, bool):
        return None
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _safe_text(value: Any) -> str:
    return str(value or "").strip()[:160]


def _mapping_containers(value: Any) -> list[dict[str, Any]]:
    if not isinstance(value, dict):
        return []
    containers = [value]
    for key in ("details", "incomplete_details", "failure", "error", "metadata"):
        nested = value.get(key)
        if isinstance(nested, dict):
            containers.extend(_mapping_containers(nested))
    return containers


def _view_from_containers(
    containers: list[dict[str, Any]],
    *,
    exception_type: str = "",
) -> FailureView:
    retryable: bool | None = None
    retryable_declared = False
    retryable_origin = ""
    category = ""
    code = ""
    phase = "run"
    status_code: int | None = None
    attempt_count: int | None = None
    retry_after_ms: int | None = None
    cancelled = False
    budget_exhausted = False
    resolved_exception_type = exception_type
    incomplete_reason = ""

    for container in containers:
        declared = container.get("retryable")
        origin = _safe_text(container.get("retryable_origin")) or "declared"
        if isinstance(declared, bool) and (
            retryable is None
            or declared is False and origin != "inner_budget"
            and (retryable is True or retryable_origin == "inner_budget")
        ):
            retryable = declared
            retryable_declared = True
            retryable_origin = origin
        if not category:
            category = _safe_text(container.get("category") or container.get("type"))
        if not code:
            code = _safe_text(container.get("code") or container.get("stop_reason"))
        if not incomplete_reason:
            detail = container.get("incomplete_details")
            if isinstance(detail, dict):
                incomplete_reason = _safe_text(detail.get("reason"))
        if phase == "run" and container.get("phase"):
            phase = _safe_text(container.get("phase")).casefold() or "run"
        if status_code is None:
            status_code = _safe_int(
                container.get("status_code", container.get("provider_status"))
            )
        if attempt_count is None:
            attempt_count = _safe_int(container.get("attempt_count"))
        if retry_after_ms is None:
            retry_after_ms = _safe_int(container.get("retry_after_ms"))
        cancelled = cancelled or container.get("cancelled") is True
        budget_exhausted = budget_exhausted or container.get(BUDGET_EXHAUSTED) is True
        if not resolved_exception_type:
            resolved_exception_type = _safe_text(container.get("exception_type"))

    normalized_category = category.casefold()
    normalized_code = code.casefold()
    normalized_exception = resolved_exception_type.casefold()
    cancelled = cancelled or normalized_category in {"cancelled", "cancellation"}
    cancelled = cancelled or "cancelled" in normalized_category
    cancelled = cancelled or "cancelled" in normalized_code
    cancelled = cancelled or "cancelled" in normalized_exception
    budget_exhausted = budget_exhausted or normalized_category == BUDGET_EXHAUSTED
    budget_exhausted = budget_exhausted or normalized_code == BUDGET_EXHAUSTED
    return FailureView(
        retryable=retryable,
        retryable_declared=retryable_declared,
        category=category,
        code=code,
        status_code=status_code,
        phase=phase,
        attempt_count=attempt_count,
        retry_after_ms=retry_after_ms,
        cancelled=cancelled,
        budget_exhausted=budget_exhausted,
        exception_type=resolved_exception_type,
        retryable_origin=retryable_origin,
        incomplete_reason=incomplete_reason,
    )


def view_from_exception(error: BaseException) -> FailureView:
    evidence = getattr(error, "failure", None)
    if isinstance(evidence, FailureView):
        return evidence
    retryable = getattr(error, "retryable", None)
    declared = getattr(error, "retryable_declared", None)
    retryable_declared = declared is True and isinstance(retryable, bool)
    category = _safe_text(getattr(error, "category", ""))
    code = _safe_text(getattr(error, "code", "") or getattr(error, "stop_reason", ""))
    exception_type = _safe_text(getattr(error, "provider_exception_type", None)) or type(error).__name__
    cancelled = bool(getattr(error, "cancelled", False)) or "cancelled" in exception_type.casefold()
    cancelled = cancelled or "cancelled" in category.casefold() or "cancelled" in code.casefold()
    budget_exhausted = bool(getattr(error, BUDGET_EXHAUSTED, False))
    budget_exhausted = budget_exhausted or category.casefold() == BUDGET_EXHAUSTED
    budget_exhausted = budget_exhausted or code.casefold() == BUDGET_EXHAUSTED
    incomplete = getattr(error, "incomplete_details", None)
    return FailureView(
        retryable=retryable if retryable_declared else None,
        retryable_declared=retryable_declared,
        category=category,
        code=code,
        status_code=_safe_int(
            getattr(error, "status_code", getattr(error, "provider_status", None))
        ),
        phase=_safe_text(getattr(error, "phase", "run")).casefold() or "run",
        attempt_count=_safe_int(getattr(error, "attempt_count", None)),
        retry_after_ms=_safe_int(getattr(error, "retry_after_ms", None)),
        cancelled=cancelled,
        budget_exhausted=budget_exhausted,
        exception_type=exception_type,
        retryable_origin=_safe_text(getattr(error, "retryable_origin", "")) or ("declared" if retryable_declared else ""),
        incomplete_reason=_safe_text(incomplete.get("reason")) if isinstance(incomplete, dict) else "",
    )


def view_from_event(event: Any) -> FailureView:
    containers: list[dict[str, Any]] = []
    error = getattr(event, "error", None)
    metadata = getattr(event, "metadata", None)
    containers.extend(_mapping_containers(error))
    containers.extend(_mapping_containers(metadata))
    return _view_from_containers(containers)


def view_from_error(error: Any) -> FailureView:
    if isinstance(error, BaseException):
        return view_from_exception(error)
    return view_from_event(RunEvent(type="error", error=error if isinstance(error, dict) else {}))


def attempt_budget(request: dict[str, Any] | None) -> int:
    raw = (request or {}).get("_auto_retry_max_attempts", MAX_ATTEMPTS)
    if isinstance(raw, bool):
        return MAX_ATTEMPTS
    value = _safe_int(raw)
    if value is None:
        return MAX_ATTEMPTS
    return max(1, min(MAX_ATTEMPTS, value))


def should_retry(view: FailureView, *, cancelled: bool = False) -> bool:
    """Only transient failures retry; remote flags may restrict, never expand."""

    if cancelled or view.cancelled or view.budget_exhausted:
        return False
    if view.exception_type.casefold() in _INTERNAL_ERRORS:
        return False
    if view.category.casefold() in _DETERMINISTIC_CATEGORIES:
        return False
    if view.status_code is not None and 400 <= view.status_code < 500 and view.status_code not in {408, 429}:
        return False
    if view.retryable is False:
        return False
    if view.status_code is not None:
        return view.status_code in {408, 429} or 500 <= view.status_code < 600
    return (
        view.category.casefold() in _TRANSIENT_CATEGORIES
        or view.exception_type.casefold() in _TRANSIENT_ERRORS
    )


def should_retry_new_run(view: FailureView) -> bool:
    """A new task attempt has fresh request retries, not fresh business budgets."""
    category, code = view.category.casefold(), view.code.casefold()
    inner_budget = view.retryable_origin == "inner_budget"
    if ({category, code, view.incomplete_reason.casefold()} & (_NEW_RUN_EXCLUSIONS | _DETERMINISTIC_CATEGORIES)
            or view.exception_type in {"AgentToolLimitError", "AgentInputError", "AgentOutputError",
                                       "AgentToolRetryError", "ContextLengthExceededError"}):
        return False
    if category in {"network_error", "stream_interrupted"}:
        category = "transport_error"
    elif category in {"provider_incomplete", "tool_error"}:
        category = ""  # Require a transport subtype or a transient HTTP status.
    return should_retry(replace(
        view, budget_exhausted=view.budget_exhausted and not inner_budget, category=category,
        retryable=None if inner_budget else view.retryable,
    ))


def must_commit_now(view: FailureView, *, cancelled: bool = False) -> bool:
    return not should_retry(view, cancelled=cancelled)


def is_progress_signal(event: RunEvent) -> bool:
    """Conservative outer fallback when no accepted Provider response is visible."""

    return event.type in PROGRESS_SIGNAL_EVENT_TYPES


def failure_retry_follows(
    *, ledger: Any, progress: bool, view: FailureView, cancelled: bool = False
) -> bool:
    if ledger is None or not should_retry(view, cancelled=cancelled):
        return False
    return bool(ledger.would_allow_retry(progress))


def backoff_seconds(failed_attempt: int, view: FailureView) -> float:
    if view.retry_after_ms is not None and view.retry_after_ms >= 0:
        return min(120.0, max(0.25, view.retry_after_ms / 1000.0))
    return min(2.0, 0.25 * (2 ** max(0, failed_attempt - 1)))


def retry_reason(view: FailureView) -> str:
    raw = view.code or view.category or view.exception_type or "run_error"
    safe = "".join(
        character if character.isalnum() or character in "-_" else "_"
        for character in raw
    )
    return safe[:80] or "run_error"


def retrying_event(
    event: RunEvent,
    *,
    run_id: str,
    failed_attempt: int,
    next_attempt: int,
    max_attempts: int,
    run_attempt: int | None = None,
    progress: bool | None = None,
) -> RunEvent:
    view = view_from_event(event)
    metadata = {
        "run_id": run_id,
        "failed_attempt": failed_attempt,
        "next_attempt": next_attempt,
        "max_attempts": max_attempts,
        "max_retries": max(0, max_attempts - 1),
        "consecutive_failures": failed_attempt,
        "exception_type": (view.exception_type or "RuntimeError")[:80],
        "reason": retry_reason(view),
    }
    if run_attempt is not None:
        metadata["run_attempt"] = run_attempt
    if progress is not None:
        metadata["retry_progress"] = bool(progress)
    if view.retry_after_ms is not None:
        metadata["retry_after_ms"] = view.retry_after_ms
    return RunEvent(
        type="retrying",
        content=(
            "运行出现问题，正在自动重试"
            f"（本次错误第 {next_attempt}/{max_attempts} 次尝试；已连续失败 {failed_attempt} 次）"
        ),
        metadata=metadata,
    )


def mark_retry_exhausted(
    error: BaseException,
    *,
    attempts: int,
    max_attempts: int,
) -> None:
    view = view_from_exception(error)
    if view.retryable is not False:
        setattr(error, "retryable_origin", "inner_budget")
    setattr(error, "retry_exhausted", True)
    setattr(error, BUDGET_EXHAUSTED, True)
    setattr(error, "retry_attempts", attempts)
    setattr(error, "retry_max_attempts", max_attempts)
    setattr(error, "retryable_declared", True)
    setattr(error, "retryable", False)
