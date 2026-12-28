"""New contract handlers for the shell tool family."""

from __future__ import annotations

import time
from pathlib import Path
from typing import Any

from run.tools import read_background_job
from plugins.shell.tool import run as _shell_run

def _process_result(
    result: dict[str, Any],
    *,
    operation: str,
    effective_timeout: float | None = None,
    background: bool = False,
) -> dict[str, Any]:
    from run.tools import JOB_TERMINAL_STATUSES

    value = dict(result)
    value.pop("operation", None)
    value["operation"] = operation
    process_id = value.get("job_id") or value.get("process_id")
    if process_id:
        value["process_id"] = process_id
    status = str(value.get("status") or "")
    if not status:
        if value.get("exit_code") is not None:
            status = "cancelled" if value.get("cancelled") else (
                "timed_out" if value.get("timed_out") else "completed"
            )
        else:
            status = "running"
    value["status"] = status
    terminal = status in JOB_TERMINAL_STATUSES or (
        not background and status in {"completed", "failed", "cancelled", "timed_out"}
        and value.get("exit_code") is not None
    )
    value["terminal"] = bool(terminal)
    value.setdefault("exit_code", None)
    value.setdefault("signal", None)
    value["timed_out"] = bool(value.get("timed_out", status == "timed_out"))
    value["cancelled"] = bool(
        value.get("cancelled", False) or status in {"cancelled", "cancelling"}
        or value.get("cancel_requested") is True
    )
    value["truncated"] = bool(
        value.get("truncated", False) or value.get("output_truncated", False)
    )
    value["next_cursor"] = value.get(
        "next_cursor", value.get("output_cursor") if background else None,
    )
    seconds = effective_timeout
    if seconds is None:
        raw_timeout = value.get("timeout_seconds")
        if isinstance(raw_timeout, (int, float)):
            seconds = float(raw_timeout)
    if seconds is not None:
        value["effective_timeout"] = seconds
        value["effective_timeout_ms"] = int(round(seconds * 1000))
    if not value.get("ok") and not isinstance(value.get("error"), dict):
        value["error"] = {
            "code": "process_failed",
            "message": str(value.get("output") or "进程操作失败"),
            "repair_action": "inspect_process_status_before_retry",
        }
    return value


def _timeout_ms_to_seconds(value: int | None) -> int | None:
    if value is None:
        return None
    if type(value) is not int or value <= 0:
        raise ValueError("timeout_ms 必须是正整数")
    if value % 1000:
        raise ValueError("timeout_ms 必须是 1000 的整数倍")
    return value // 1000


def exec(
    command: str,
    *,
    context: dict[str, Any],
    workdir: str = "",
    timeout_ms: int | None = None,
    background: bool = False,
    label: str = "",
    shell_type: str = "auto",
    env: dict[str, Any] | None = None,
    interactive: bool = False,
    stdin: str = "",
    **kwargs: Any,
) -> dict[str, Any]:
    if not isinstance(command, str) or not command.strip():
        raise ValueError("command 不能为空")
    if interactive and not background:
        raise ValueError("interactive=true 需要同时设置 background=true")
    if background and stdin:
        raise ValueError("后台模式不接受 stdin；交互请使用 interactive=true 后用 process_write")
    timeout_seconds = _timeout_ms_to_seconds(timeout_ms)
    context_timeout = context.get("_shell_default_timeout", context.get("tool_timeout"))
    effective_timeout: float | None
    if timeout_seconds is not None:
        effective_timeout = float(timeout_seconds)
    elif context_timeout is not None:
        effective_timeout = max(1.0, min(float(context_timeout), 3600.0))
    else:
        effective_timeout = None
    result = _shell_run(
        command=command,
        working_dir=workdir,
        timeout=timeout_seconds,
        stdin=stdin,
        env=env,
        session_id="",
        reset_session=False,
        shell_type=shell_type,
        chain_timeout_mode="total",
        action="run",
        background=background,
        job_id="",
        show_terminal=False,
        label=label,
        completion_mode="required",
        lifetime="managed",
        no_timeout=False,
        wait=False,
        pty=interactive,
        context=context,
    )
    return _process_result(
        result, operation="exec", effective_timeout=effective_timeout,
        background=background,
    )


def _job_operation(
    operation: str,
    process_id: str,
    *,
    context: dict[str, Any],
    action: str,
    wait: bool = False,
    timeout_ms: int | None = None,
    cursor: int | None = None,
    sequence: int | None = None,
    chars: str = "",
    cols: int | None = None,
    rows: int | None = None,
) -> dict[str, Any]:
    if not isinstance(process_id, str) or not process_id.strip():
        raise ValueError("process_id 不能为空")
    root = Path(context.get("root") or Path.cwd()).resolve()
    user = str(context.get("user") or "").strip()
    if not user:
        raise ValueError("后台作业操作需要工具上下文 user")
    current = read_background_job(root, user, process_id.strip())
    if action == "read" and not current.get("pty"):
        return _read_background_logs(
            operation, process_id.strip(), root=root, user=user,
            context=context, current=current, cursor=cursor or 0, wait=wait,
            timeout_ms=timeout_ms,
        )
    if action in {"write", "resize"} and sequence is None:
        sequence = current.get("next_sequence") or 1
    timeout_seconds = _timeout_ms_to_seconds(timeout_ms)
    result = _shell_run(
        command="",
        working_dir="",
        timeout=timeout_seconds,
        stdin=chars if action == "write" else "",
        env=None,
        session_id="",
        reset_session=False,
        shell_type="auto",
        chain_timeout_mode="total",
        action=action,
        background=False,
        job_id=process_id.strip(),
        show_terminal=False,
        label="",
        completion_mode=None,
        lifetime="managed",
        no_timeout=False,
        wait=wait,
        pty=False,
        cursor=cursor,
        sequence=sequence,
        cols=cols,
        rows=rows,
        context=context,
    )
    return _process_result(result, operation=operation)


_CURSOR_BASE = 1_000_000_000


def _read_background_logs(
    operation: str,
    process_id: str,
    *,
    root: Path,
    user: str,
    context: dict[str, Any],
    current: dict[str, Any],
    cursor: int,
    wait: bool,
    timeout_ms: int | None,
) -> dict[str, Any]:
    from run.tools import (
        ToolCancelledError,
        assert_background_job_access,
        job_paths,
        public_background_job,
        reconcile_background_job,
        shell_status_wait_seconds,
    )

    if type(cursor) is not int or cursor < 0:
        raise ValueError("cursor 必须是非负整数")
    source = str(context.get("source") or context.get("caller") or "")
    scope = str(context.get("session_id") or context.get("task_id") or "")
    assert_background_job_access(current, source=source, session_id=scope)
    timeout_seconds = _timeout_ms_to_seconds(timeout_ms)
    deadline = (
        time.monotonic() + shell_status_wait_seconds(timeout_seconds)
        if wait else None
    )
    cancel_event = context.get("cancel_event") if deadline is not None else None
    stdout_offset, stderr_offset = divmod(cursor, _CURSOR_BASE)
    wait_outcome = None
    output = ""
    next_cursor = cursor
    paths = job_paths(root, user, process_id)
    while True:
        if cancel_event is not None and cancel_event.is_set():
            raise ToolCancelledError("工具调用因用户紧急停止而取消")
        chunks: list[str] = []
        for key, offset in (("stdout", stdout_offset), ("stderr", stderr_offset)):
            path = paths[key]
            try:
                data = path.read_bytes()
            except OSError:
                data = b""
            if len(data) > offset:
                chunks.append(data[offset:].decode("utf-8", errors="replace"))
            if key == "stdout":
                stdout_offset = max(offset, len(data))
            else:
                stderr_offset = max(offset, len(data))
        output = "".join(chunks)
        next_cursor = stdout_offset * _CURSOR_BASE + stderr_offset
        if output:
            wait_outcome = "output"
            break
        current = reconcile_background_job(root, user, process_id)
        if deadline is None:
            break
        from run.tools import JOB_TERMINAL_STATUSES

        if current.get("status") in JOB_TERMINAL_STATUSES:
            wait_outcome = "finished"
            break
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            wait_outcome = "timeout"
            break
        interval = min(0.15, remaining)
        if cancel_event is not None:
            if cancel_event.wait(interval):
                raise ToolCancelledError("工具调用因用户紧急停止而取消")
        else:
            time.sleep(interval)
    result: dict[str, Any] = {
        "ok": True,
        "output": output,
        "next_cursor": next_cursor,
        "output_truncated": False,
        **public_background_job(current, root=root),
        **({"wait_outcome": wait_outcome} if wait_outcome is not None else {}),
    }
    return _process_result(result, operation=operation)


def process_read(
    process_id: str,
    *,
    context: dict[str, Any],
    cursor: int = 0,
    wait: bool = False,
    timeout_ms: int = 30_000,
    **kwargs: Any,
) -> dict[str, Any]:
    return _job_operation(
        "process_read", process_id, context=context, action="read",
        wait=wait, timeout_ms=timeout_ms, cursor=cursor,
    )


def process_write(
    process_id: str,
    chars: str,
    *,
    context: dict[str, Any],
    sequence: int | None = None,
    **kwargs: Any,
) -> dict[str, Any]:
    return _job_operation(
        "process_write", process_id, context=context, action="write",
        sequence=sequence, chars=chars,
    )


def process_status(
    process_id: str,
    *,
    context: dict[str, Any],
    wait: bool = False,
    timeout_ms: int = 30_000,
    **kwargs: Any,
) -> dict[str, Any]:
    return _job_operation(
        "process_status", process_id, context=context, action="status",
        wait=wait, timeout_ms=timeout_ms,
    )


def process_cancel(
    process_id: str,
    *,
    context: dict[str, Any],
    **kwargs: Any,
) -> dict[str, Any]:
    return _job_operation(
        "process_cancel", process_id, context=context, action="cancel",
    )


def process_resize(
    process_id: str,
    *,
    context: dict[str, Any],
    cols: int,
    rows: int,
    sequence: int | None = None,
    **kwargs: Any,
) -> dict[str, Any]:
    return _job_operation(
        "process_resize", process_id, context=context, action="resize",
        sequence=sequence, cols=cols, rows=rows,
    )
