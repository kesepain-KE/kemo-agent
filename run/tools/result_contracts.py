"""Explicit business-success envelopes shared by main and child tool loops."""
from __future__ import annotations

from pathlib import Path
from typing import Any

from run.infra import diagnostic_text, record_runtime_event


def tool_result_payload(
    name: str, result: Any, *, root: Path, user: str, session_id: str = "",
) -> dict[str, Any]:
    """Do not infer success for legacy/unknown results or normalize them to ok."""
    succeeded = isinstance(result, dict) and result.get("ok") is True
    payload = {"ok": succeeded, "result": result}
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
        if (name == "shell" and isinstance(result, dict) and result.get("ok") is False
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
        payload["error"] = {
            "message": diagnostic_text(str((detail.get("message") if isinstance(detail, dict) else None)
                                           or detail or "工具未明确返回 ok:true，不能确认执行成功")),
            "category": category,
        }
        if isinstance(detail, dict) and isinstance(detail.get("exception_type"), str):
            payload["error"]["exception_type"] = detail["exception_type"]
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
