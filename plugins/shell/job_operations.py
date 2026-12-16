"""Shell job lookup, bounded waiting and operation replies."""

from __future__ import annotations

from pathlib import Path
import time
from typing import Any, Callable

from run.tools import (
    FOREGROUND_HANDOFF,
    JOB_TERMINAL_STATUSES,
    ToolCancelledError,
    assert_background_job_access,
    public_background_job,
    read_background_job,
    shell_status_wait_seconds,
    send_terminal_control,
    terminal_request,
    terminal_size,
)


def terminal_options(pty, action, background, lifetime, completion_mode, show_terminal,
                     cols, rows, context):
    if type(pty) is not bool or (pty and (action != "run" or not background or show_terminal
                                         or lifetime != "managed" or completion_mode == "detached")):
        raise ValueError("PTY 仅用于 background=true 的托管 required 作业，不能另开可见窗口")
    if not pty:
        if action != "resize" and (cols is not None or rows is not None):
            raise ValueError("终端尺寸仅用于启动 PTY 或 resize")
        return None
    if not (context.get("source") or context.get("caller")) or not (context.get("session_id") or context.get("task_id")):
        raise ValueError("PTY 需要明确的来源和对话空间")
    return terminal_size(100 if cols is None else cols, 30 if rows is None else rows)


def run_job_operation(
    action: str,
    *,
    root: Path,
    user: str,
    job_id: str,
    context: dict[str, Any],
    wait: bool,
    timeout: int | None,
    cursor: int | None,
    sequence: int | None,
    stdin: str,
    cols: int | None,
    rows: int | None,
    operate: Callable[[Path, str, str], dict[str, Any]],
) -> dict[str, Any]:
    deadline = (
        time.monotonic() + shell_status_wait_seconds(timeout)
        if action in {"status", "read"} and wait else None
    )
    cancel_event = context.get("cancel_event") if deadline is not None else None
    source = str(context.get("source") or context.get("caller") or "")
    scope = str(context.get("session_id") or context.get("task_id") or "")
    if cursor is not None and (action != "read" or type(cursor) is not int or cursor < 0):
        raise ValueError("cursor 仅用于 read，必须是非负整数")
    cursor = cursor or 0
    wait_outcome = None
    reply = {}
    while True:
        if cancel_event is not None and cancel_event.is_set():
            raise ToolCancelledError("工具调用因用户紧急停止而取消")
        current = read_background_job(root, user, job_id)
        assert_background_job_access(current, source=source, session_id=scope)
        if action in {"read", "write", "resize"}:
            if not current.get("pty"):
                raise ValueError("非 PTY 作业不能交互；请用 background=true、pty=true 启动")
            owner = context.get("shell_ownership") or {}
            if (not source or not scope or current.get("user") != user or current.get("job_id") != job_id
                    or any((current.get(k) or "") != (owner.get(k) or "") for k in ("root_task_id", "owner_task_id"))):
                raise KeyError("后台作业不存在")
            if action != "read":
                request = terminal_request(action, sequence, stdin, cols, rows)
                reply = send_terminal_control(current, request)
                current = read_background_job(root, user, job_id)
                break
            if cursor > current["output_cursor"]:
                raise ValueError("cursor 超出当前终端输出范围")
            if current["output_cursor"] > cursor and deadline is not None:
                wait_outcome = "output"
                break
        current = operate(root, user, job_id)
        if deadline is None:
            break
        if current.get("status") in JOB_TERMINAL_STATUSES:
            wait_outcome = "finished"
            break
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            wait_outcome = "timeout"
            break
        interval = min(0.15 if action == "read" else 5.0, remaining)
        if cancel_event is not None:
            if cancel_event.wait(interval):
                raise ToolCancelledError("工具调用因用户紧急停止而取消")
        else:
            time.sleep(interval)
    if action == "read":
        end = current["output_cursor"]
        window = current.get("terminal_window", "")
        start = end - len(window)
        reply = {"output": window[max(0, cursor - start):], "next_cursor": end,
                 "output_truncated": cursor < start}
    operation_ok = (
        reply.get("ok", True)
        if action != "cancel"
        else current.get("status") in {"cancelling", "cancelled"}
        or bool(current.get("cancel_requested"))
    )
    return {
        "ok": operation_ok,
        "operation_ok": operation_ok,
        "job_succeeded": current.get("status") == "completed",
        "operation": action,
        **({"output": f"后台作业状态：{current.get('status')}"}
           if current.get("owner_kind") != FOREGROUND_HANDOFF else {}),
        **public_background_job(current, root=root),
        **reply,
        **({"wait_outcome": wait_outcome} if wait_outcome is not None else {}),
    }
