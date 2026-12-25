"""Durable failure metadata and terminal events for conversation runs."""
from __future__ import annotations

import copy
from dataclasses import replace
from typing import Any

from events import RunEvent, error_event
from provider.protocol.diagnostics import sanitize_provider_diagnostic
from provider.protocol.enums import IncompleteReason
from provider.schema import ProviderError
from run.conversation.provider_events import CONTENT_FILTERED_MESSAGE
from run.retry import view_from_exception


def _compression_failure_message(error: BaseException) -> str:
    from run.cards import CardSummaryTruncatedError
    from run.context import CompressionBudgetExhausted

    if isinstance(error, CompressionBudgetExhausted):
        return str(error)
    if isinstance(error, CardSummaryTruncatedError):
        return error.public_message
    return ""


def compression_failure_event(
    error: BaseException, *, run_id: str, trigger: str, continued: bool = False, **details: Any,
) -> RunEvent:
    message = _compression_failure_message(error)
    content = message or "压缩未完成，原有上下文保持不变"
    if continued:
        content += "，继续处理"
    return RunEvent(type="context_compression", content=content, metadata={
        "status": "failed", "trigger": trigger, "run_id": run_id, "raw_preserved": True,
        **({"code": getattr(error, "code")} if message else {}),
        **({"continued": True} if continued else {}),
        **details,
    })


def build_failure_metadata(
    error, *, usage, context, guidance, argument_corrections, media_inputs,
    request_diagnostics, receipt, live_tools, cancelled, elapsed_ms: int,
) -> dict:
    """Keep provider evidence and unfinished work in the durable run receipt."""
    unfinished = [*(receipt.get("unfinished_tasks") or []), *live_tools]
    safe_error = sanitize_provider_diagnostic(error_event(error, phase="provider").error)
    missing_final = getattr(error, "code", None) == "missing_final_answer"
    if isinstance(safe_error, dict) and safe_error.get("phase") == "provider":
        if missing_final:
            safe_error["retryable"] = False
        elif safe_error.get("stop_reason") == IncompleteReason.CONTENT_FILTERED:
            safe_error["message"] = CONTENT_FILTERED_MESSAGE
        elif message := _compression_failure_message(error):
            safe_error["message"] = message
        elif safe_error.get("code") != "invalid_tool_arguments":
            safe_error["message"] = "Provider 请求失败；保留错误类别和状态码供诊断"
    return {
        "usage": copy.deepcopy(usage), "context": context,
        "guidance_details": guidance,
        "tool_argument_retries": argument_corrections,
        "error": safe_error,
        "failed_request_id": getattr(error, "failed_request_id", None),
        "partial_response": getattr(error, "partial_response", False),
        "media_inputs": copy.deepcopy(media_inputs),
        "provider_request_diagnostics": copy.deepcopy(request_diagnostics),
        **receipt,
        "elapsed_ms": elapsed_ms,
        "status": "partial" if receipt or live_tools else ("cancelled" if cancelled else "failed"),
        "cancelled": cancelled,
        **({"stop_reason": "missing_final_answer"} if missing_final and not cancelled else {}),
        **({"stop_reason": "stop_exit_unconfirmed"} if cancelled and (receipt or live_tools) else {}),
        "unfinished_tasks": unfinished[:80],
        "unfinished_task_count": int(receipt.get("unfinished_task_count") or 0) + len(live_tools),
        "unfinished_tasks_truncated": bool(receipt.get("unfinished_tasks_truncated"))
            or len(unfinished) > 80,
        "retryable": False,
        **({"provider_error": error_event(error, phase="provider").error}
           if getattr(error, "cancelled", False) is True else {}),
    }


def _terminal_evidence(event: RunEvent, error: Exception, *, phase: str) -> RunEvent:
    failure = view_from_exception(error)
    request_id = getattr(error, "failed_request_id", None)
    if failure.phase == "run":
        failure = replace(failure, phase="provider" if request_id or isinstance(error, ProviderError) else phase)
    event.internal.update(terminal_failure=failure, failed_request_id=request_id,
                          partial_response=getattr(error, "partial_response", False) is True)
    return event


def failure_event(error, *, phase: str, metadata: dict[str, Any] | None = None) -> RunEvent:
    """Build one terminal error event without duplicating orchestration branches."""
    event = error_event(error, phase=phase)
    if metadata:
        event.metadata.update(metadata)
    if event.error is not None:
        event.error["retryable"] = False
        if message := _compression_failure_message(error):
            event.error["message"] = message
        if event.error.get("stop_reason") == IncompleteReason.CONTENT_FILTERED:
            # The plan executor persists the public error, not the internal Run envelope.
            if request_id := getattr(error, "failed_request_id", None):
                event.error["failed_request_id"] = event.request_id = request_id
        if event.error.get("code") == "missing_final_answer":
            event.metadata["stop_reason"] = "missing_final_answer"
            event.request_id = getattr(error, "failed_request_id", None) or ""
    return _terminal_evidence(event, error, phase=phase)


def partial_done_event(outcome: dict[str, Any]) -> RunEvent:
    """Expose a missing final answer while preserving partial execution state."""
    detail = outcome.get("error") if outcome.get("stop_reason") == "missing_final_answer" else None
    return RunEvent(
        type="done", metadata=outcome, error=detail,
        request_id=(outcome.get("failed_request_id") or "") if detail else "")
