"""Isolated tool process lifecycle, cancellation and verified terminal receipts."""
from __future__ import annotations

import logging
import os
import time
from typing import TYPE_CHECKING, Any, Callable, Protocol

from run.infra import diagnostic_text
from run.tools.errors import ToolCancelledError, ToolError, ToolProcessError, ToolTimeoutError
from run.tools.registry import ToolDefinition

if TYPE_CHECKING:
    from run.tools.runtime import _ToolExecution


class _CancellationSignal(Protocol):
    def is_set(self) -> bool: ...


def _is_foreground_shell_run(name: str, arguments: dict[str, Any]) -> bool:
    if name == "exec":
        return not arguments.get("background")
    return name == "shell" and arguments.get("action", "run") == "run" and not arguments.get("background")


def _execute_tool_process(
    tool: ToolDefinition,
    arguments: dict[str, Any],
    *,
    context: dict[str, Any],
    start_isolated_tool: Callable[..., Any],
    enforce_result_limit: Callable[..., Any],
    timeout_grace: float,
    cancel_grace: float,
    effective_timeout: float,
    cancel_event: _CancellationSignal | None,
    preserve_result: bool = False,
    execution_owner: _ToolExecution | None = None,
) -> Any:
    file_name, separator, function_name = tool.entrypoint.partition(":")
    if not separator or not file_name or not function_name:
        raise ToolError(f"工具 {tool.name} entrypoint 无效：{tool.entrypoint}")
    outbound_transport = None
    annotations = getattr(tool, "annotations", None)
    if annotations is not None and getattr(annotations, "outbound", False):
        from message.isolated_output import prepare_outbound
        snapshot, outbound_transport = prepare_outbound(context, str(arguments.get("platform") or ""))
        context = {**context, "_outbound_snapshot": snapshot}
    foreground_shell = _is_foreground_shell_run(tool.name, arguments)
    own_shell_group = foreground_shell and os.name == "posix"
    try:
        call = start_isolated_tool(
            module_path=tool.directory / file_name,
            function_name=function_name,
            arguments=arguments,
            context={**context, "tool_timeout": effective_timeout},
            own_shell_group=foreground_shell,
            on_shell_command_started=(
                execution_owner.command_started if foreground_shell and execution_owner is not None else None
            ),
        )
    except (OSError, RuntimeError, ValueError) as exc:
        raise ToolError(f"工具 {tool.name} 隔离进程启动失败：{exc}") from exc
    started = time.monotonic()
    deadline = started + effective_timeout
    clean_shell_group = own_shell_group
    try:
        if execution_owner is not None and not foreground_shell:
            execution_owner.command_started({"pid": call.process.pid, "started_at": started, "deadline_at": deadline})
        while True:
            if cancel_event is not None and cancel_event.is_set():
                if execution_owner is not None:
                    execution_owner.claim_terminal()
                call.request_cancel()
                grace = 0.3 if foreground_shell else cancel_grace
                reply = None
                if not call.group_start_unread:
                    reply = call.receive(grace)
                call.wait(grace)
                try:
                    exited = call.terminate()
                except OSError:
                    exited = False
                clean_shell_group = False
                if outbound_transport is not None and reply is None:
                    reply = call.receive(0)
                value = reply.get("value") if reply and reply.get("ok") is True else None
                # A real outbound receipt supersedes the pre-send snapshot.
                snapshot = None if outbound_transport is not None and isinstance(value, dict) else call.snapshot
                if snapshot is None and isinstance(value, dict) and isinstance(value.get("output"), str):
                    snapshot = {"output": diagnostic_text(value["output"])[-4000:]}
                if snapshot is None and isinstance(value, dict):
                    snapshot = enforce_result_limit(
                        tool.name, arguments, value, context=context, preserve_result=False,
                    )
                raise ToolCancelledError(_cancelled_message(execution_owner), snapshot=snapshot,
                                         exit_confirmed=exited)
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                if execution_owner is not None:
                    execution_owner.claim_terminal()
                call.request_cancel()
                exited = call.wait(timeout_grace)
                if not exited and not own_shell_group:
                    exited = call.terminate()
                payload = call.receive(0) if outbound_transport is not None else None
                if not (payload and payload.get("ok") is True) and not (
                    outbound_transport is not None and exited and call.snapshot is not None
                ):
                    live = not exited and not own_shell_group
                    state = "隔离进程尚未确认退出" if live else "隔离进程已终止"
                    raise ToolTimeoutError(f"工具 {tool.name} 执行超时（{effective_timeout:g}s）；{state}",
                                           still_running=live)
            else:
                payload = call.receive(min(0.05, remaining))
                if payload is None:
                    if call.is_alive():
                        continue
                    payload = call.receive(0)
            if execution_owner is not None:
                execution_owner.claim_terminal()
            call.wait(1)
            if payload and payload.get("ok") is True:
                value = payload.get("value")
                if own_shell_group:
                    clean_shell_group = isinstance(value, dict) and (
                        value.get("timed_out") is True or value.get("cancelled") is True
                    )
                if outbound_transport is not None and isinstance(value, dict) and value.get("ok") is True:
                    try:
                        outbound_transport._update_state(
                            lambda state: state.__setitem__(
                                "messages_sent_today", state["messages_sent_today"] + 1,
                            )
                        )
                    except Exception as error:
                        # A lost counter cannot undo a confirmed send.
                        logging.getLogger(__name__).warning("send_counter_failed error_type=%s", type(error).__name__)
                return enforce_result_limit(
                    tool.name, arguments, value, context=context, preserve_result=preserve_result,
                )
            if outbound_transport is not None and call.snapshot is not None:
                return call.snapshot
            if payload is None:
                raise ToolProcessError({
                    "message": f"工具 {tool.name} 隔离进程异常退出",
                    "exception_type": "ToolProcessExited",
                })
            detail = payload.get("error")
            raise ToolProcessError(detail if isinstance(detail, dict) else {})
    except BaseException:
        if execution_owner is not None:
            execution_owner.claim_terminal()
        raise
    finally:
        if own_shell_group:
            # For foreground Shell, cancellation, internal timeout or missing
            # results can leave the group live even after the worker exits.
            try:
                if clean_shell_group or call.is_alive():
                    call.terminate()
            finally:
                call.close()
        else:
            try:
                if call.process.is_alive():
                    call.terminate()
            finally:
                call.close()


def _cancelled_message(owner: _ToolExecution | None) -> str:
    return "用户选择停止此工具调用并继续引导" if owner and owner.guidance_cancelled else "工具调用因用户紧急停止而取消"
