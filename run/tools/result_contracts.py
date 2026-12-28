"""Explicit business-success envelopes shared by main and child tool loops."""
from __future__ import annotations

from pathlib import Path
from typing import Any

from run.infra import diagnostic_text, record_runtime_event
from run.tools.contracts import CONTRACT_VERSION, ToolResult


def _shell_command_result(definition: Any, name: str) -> bool:
    annotations = getattr(definition, "annotations", None)
    return bool(
        (annotations is not None and getattr(annotations, "shell_command", False))
        or name in {"shell", "exec"}
    )


def _standard_error(detail: Any, *, category: str, message: str) -> dict[str, Any]:
    error: dict[str, Any] = {"message": diagnostic_text(message), "category": category}
    if isinstance(detail, dict):
        for key in (
            "code", "retryable", "field_path", "repair_action", "still_running",
            "status_code", "retry_after_ms", "attempt_count", "retry_budget_exhausted",
            "instruction",
        ):
            value = detail.get(key)
            if value is not None:
                error[key] = value
        if isinstance(detail.get("exception_type"), str):
            error["exception_type"] = detail["exception_type"]
    return error


def tool_result_payload(
    name: str,
    result: Any,
    *,
    root: Path,
    user: str,
    session_id: str = "",
    definition: Any = None,
) -> dict[str, Any]:
    """Map one plugin result to the shared envelope.

    Do not infer success for legacy/unknown results or normalize them to ok.
    """
    if isinstance(result, ToolResult):
        payload = result.to_payload()
        version = str(getattr(definition, "contract_version", "") or "")
        if version:
            payload["contract_version"] = version
        return payload
    succeeded = isinstance(result, dict) and result.get("ok") is True
    payload: dict[str, Any] = {"ok": succeeded, "result": result}
    version = str(getattr(definition, "contract_version", "") or "")
    if version:
        payload["contract_version"] = version
    if isinstance(result, dict):
        for key in ("artifacts", "attachments", "diff", "diagnostics"):
            if key in result:
                payload[key] = result[key]
    if not isinstance(result, dict) or "ok" not in result:
        record_runtime_event(
            root, user, category="backend", name="tool_result_missing_ok",
            status="failed", tool_name=name, session_id=session_id,
        )
    if not succeeded:
        detail = (
            result.get("error") or result.get("message")
            if isinstance(result, dict) else None
        )
        category = (
            detail.get("category")
            if isinstance(detail, dict) and isinstance(detail.get("category"), str)
            else "tool_result_error"
        )
        # A finished process with a nonzero exit is a failed command, not a broken executor.
        if (_shell_command_result(definition, name)
                and isinstance(result, dict) and result.get("ok") is False
                and type(result.get("exit_code")) is int and result["exit_code"] not in (0, -1)
                and result.get("timed_out") is False and not result.get("cancelled")
                and category == "tool_result_error"):
            category = "shell_command_exit"
            detail = f"命令退出码 {result['exit_code']}。请检查输出并调整命令，不要原样重复执行。"
        if name == "todo" and category == "todo_precondition" and isinstance(detail, dict):
            # Keep one machine-readable precondition, not a second Python repr of it.
            payload["error"] = {
                **{key: detail[key] for key in ("code", "current_revision", "can_create", "suggested_action")
                   if key in detail},
                "category": category,
                "message": diagnostic_text(str(detail.get("message") or "Todo 前置条件未满足")),
            }
            payload["result"] = {key: value for key, value in result.items() if key != "error"}
            return payload
        category = str(category or "tool_result_error")
        message = (
            detail.get("message") if isinstance(detail, dict) else None
        ) or detail or "工具未明确返回 ok:true，不能确认执行成功"
        payload["error"] = _standard_error(detail, category=category, message=str(message))
    if isinstance(result, dict):
        flags = [flag for flag in ("duplicate", "cached") if result.get(flag)]
        if flags:
            payload["execution"] = {
                "note": (
                    "工具报告 " + "/".join(flags)
                    + " 标记；该结果可能来自缓存或重复调用，不应视为本次重新执行的证据。"
                ),
            }
    return payload
