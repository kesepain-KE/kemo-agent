"""工具发现、清单验证和执行。"""

from __future__ import annotations

import logging

from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from run.tools.batch_policy import (
        batch_admission as batch_admission,
        batch_can_admit_independently as batch_can_admit_independently,
        is_independent_read_only_call as is_independent_read_only_call,
    )
    from run.tools.contracts import ToolAnnotations as ToolAnnotations
    from run.tools.legacy import (
        legacy_coerce_control as legacy_coerce_control,
        legacy_dedup_policy as legacy_dedup_policy,
        legacy_is_independent_read_only_call as legacy_is_independent_read_only_call,
    )
    from run.tools.normalize import normalize_call_arguments as normalize_call_arguments
    from run.tools.runtime import ToolRuntime as ToolRuntime, _ToolExecution
    from run.tools.foreground_handoff import ShellHandoffUncertain as ShellHandoffUncertain
    from run.tools.background_notifications import ShellInbox as ShellInbox
    from run.tools.provider_tool_recovery import tool_argument_repair_hint as tool_argument_repair_hint
    from run.tools.background_jobs import (
        FOREGROUND_HANDOFF as FOREGROUND_HANDOFF,
        JOB_ACTIVE_STATUSES as JOB_ACTIVE_STATUSES,
        JOB_SCHEMA_VERSION as JOB_SCHEMA_VERSION,
        MAX_BACKGROUND_JOB_RECORD_BYTES as MAX_BACKGROUND_JOB_RECORD_BYTES,
        background_job_visible as background_job_visible,
        cancel_background_job as cancel_background_job,
        prepare_background_job as prepare_background_job,
        public_background_job as public_background_job,
        publish_background_result as publish_background_result,
        read_background_job as read_background_job,
        reconcile_background_job as reconcile_background_job,
        required_shell_state as required_shell_state,
        settle_required_shell_exit as settle_required_shell_exit,
        update_background_job as update_background_job,
        web_shell_sessions as web_shell_sessions,
        write_job_request as write_job_request,
    )

import asyncio
import inspect
import threading
import time
from concurrent.futures import ThreadPoolExecutor, TimeoutError as FutureTimeout, wait as _wait_futures
from pathlib import Path
from typing import Any, Callable

from provider.request_scope import provider_request_scope
from run.tools.arguments import (
    DEFAULT_QUERY_WAIT_SECONDS as DEFAULT_QUERY_WAIT_SECONDS,
    query_wait_seconds as query_wait_seconds,
    resolve_tool_timeout as resolve_tool_timeout,
    shell_status_wait_seconds as shell_status_wait_seconds,
    validate_arguments as validate_arguments,
)
from run.tools.background_output import OutputTail as OutputTail
from run.tools.terminal_control import (
    send_terminal_control as send_terminal_control,
    terminal_request as terminal_request,
    terminal_size as terminal_size,
)
from run.tools.call_tracking import (
    ConsecutiveIdenticalToolCallTracker as ConsecutiveIdenticalToolCallTracker,
    ConsecutiveToolFailureTracker as ConsecutiveToolFailureTracker,
    tool_call_signature as tool_call_signature,
)
from run.tools.execution_watchdog import (
    ExecutionCapacityError,
    abandon_execution,
    attach_execution,
    release_execution,
    reserve_execution,
)
from run.infra import run_awaitable, start_isolated_tool
from run.retry import HOST_CONTROL_EXCEPTIONS
from run.tools.errors import (
    STOP_CLEANUP_SECONDS as STOP_CLEANUP_SECONDS,
    ToolCancelledError,
    ToolError,
    ToolExecutionCapacityError,
    ToolProcessError,
    ToolResultTooLargeError,
    ToolTimeoutError,
    ToolValidationError,
    stop_snapshot_arguments as stop_snapshot_arguments,
)
from run.tools.registry import (
    ToolDefinition as ToolDefinition,
    ToolRegistry as ToolRegistry,
    apply_runtime_tool_policy as apply_runtime_tool_policy,
    discover_tools as discover_tools,
)
from run.tools.normalize import normalize_arguments as normalize_tool_arguments
from run.tools.process import (
    _CancellationSignal as _CancellationSignal,
    _cancelled_message,
    _execute_tool_process,
    _is_foreground_shell_run as _is_foreground_shell_run,
)
from run.tools.independent_shell import start_independent_shell as start_independent_shell
from run.tools.result_limits import (
    MAX_TOOL_RESULT_CHARS,
    TOOL_RESULT_VIEW_VERSION,
    limit_tool_result,
    limit_tool_result_items,
    project_tool_receipt,
    tool_result_card_view,
)
from run.tools.shell_policy import long_shell_job as long_shell_job, shell_run_timeout as shell_run_timeout


_TOOL_TIMEOUT_CLEANUP_GRACE = 1.0
_TOOL_CANCEL_CLEANUP_GRACE = 0.1


def _enforce_tool_result_limit(
    tool_name: str,
    arguments: dict[str, Any],
    value: Any,
    context: dict[str, Any] | None = None,
    *,
    preserve_result: bool = False,
) -> Any:
    # Preserve execution truth for CardStream RAW. CardStore independently
    # applies the same shared limit to VIEW before metering/provider assembly.
    if preserve_result:
        return value
    return limit_tool_result(tool_name, arguments, value, context)


def _invoke(function: Callable[..., Any], arguments: dict[str, Any], context: dict[str, Any]) -> Any:
    signature = inspect.signature(function)
    kwargs = dict(arguments)
    if "context" in signature.parameters:
        kwargs["context"] = context
    with provider_request_scope(
        context.get("root"), str(context.get("user") or ""),
        str(context.get("source") or ""), str(context.get("session_id") or ""),
    ):
        result = function(**kwargs)
        if inspect.isawaitable(result):
            return run_awaitable(result)
        return result


def _execute_tool_impl(
    tool: ToolDefinition,
    arguments: dict[str, Any],
    *,
    context: dict[str, Any],
    timeout: float,
    cancel_event: _CancellationSignal | None = None,
    preserve_result: bool = False,
    execution_owner: _ToolExecution | None = None,
) -> Any:
    if isinstance(arguments, dict):
        arguments = normalize_tool_arguments(tool, arguments)
    validate_arguments(tool.input_schema, arguments)
    if cancel_event is not None and cancel_event.is_set():
        raise ToolCancelledError(_cancelled_message(execution_owner))
    # 工具审批接口预留：暂时不做审批，只留调用点，返回值不使用，不阻碍现有执行。
    from run.tools import approval
    approval.check_tool_approval(tool.name, arguments, context, definition=tool)
    if tool.name == "shell" or getattr(tool, "plugin", "") == "shell":
        context = {**context, "_shell_default_timeout": timeout}
    effective_timeout = resolve_tool_timeout(
        tool,
        arguments,
        default_timeout=timeout,
        context=context,
    )
    from run.tools.isolation_policy import reserve_tool_execution
    execution_id = reserve_tool_execution(tool, arguments, context)
    if execution_id is None:
        return _execute_tool_process(
            tool,
            arguments,
            context=context,
            start_isolated_tool=start_isolated_tool,
            enforce_result_limit=_enforce_tool_result_limit,
            timeout_grace=_TOOL_TIMEOUT_CLEANUP_GRACE,
            cancel_grace=_TOOL_CANCEL_CLEANUP_GRACE,
            effective_timeout=effective_timeout,
            cancel_event=cancel_event,
            preserve_result=preserve_result,
            execution_owner=execution_owner,
        )
    if execution_owner is not None:
        execution_owner.block_handoff()
    tool_cancel_event = threading.Event()
    invocation_context = dict(context)
    invocation_context["tool_timeout"] = effective_timeout
    invocation_context["cancel_event"] = tool_cancel_event
    executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix=f"tool-{tool.name}")
    try:
        future = executor.submit(
            _invoke, tool.load_callable(), arguments, invocation_context
        )
        attach_execution(execution_id, future, executor)
    except BaseException:
        release_execution(execution_id)
        executor.shutdown(wait=False, cancel_futures=True)
        raise
    deadline = time.monotonic() + effective_timeout
    try:
        while True:
            if cancel_event is not None and cancel_event.is_set():
                tool_cancel_event.set()
                future.cancel()
                cleanup_deadline = time.monotonic() + _TOOL_CANCEL_CLEANUP_GRACE
                while not future.done() and time.monotonic() < cleanup_deadline:
                    time.sleep(0.05)
                abandon_execution(execution_id)
                raise ToolCancelledError(
                    _cancelled_message(execution_owner),
                    completion_future=future,
                )
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                tool_cancel_event.set()
                future.cancel()
                cleanup_deadline = time.monotonic() + _TOOL_TIMEOUT_CLEANUP_GRACE
                while not future.done():
                    cleanup_remaining = cleanup_deadline - time.monotonic()
                    if cleanup_remaining <= 0:
                        break
                    try:
                        future.result(timeout=min(0.05, cleanup_remaining))
                    except FutureTimeout:
                        continue
                    except HOST_CONTROL_EXCEPTIONS:
                        raise
                    except BaseException:
                        break
                still_running = abandon_execution(execution_id)
                state = "；执行线程仍在后台退出中，禁止立即重试" if still_running else ""
                raise ToolTimeoutError(
                    f"工具 {tool.name} 执行超时（{effective_timeout:g}s）{state}",
                    still_running=still_running,
                    completion_future=future,
                )
            # 等待超时和工具自己抛出的 TimeoutError 同型，先等完成，再取结果。
            done, _ = _wait_futures((future,), timeout=min(0.1, remaining))
            if done:
                return _enforce_tool_result_limit(
                    tool.name, arguments, future.result(), context=context, preserve_result=preserve_result,
                )
    finally:
        if future.done():
            release_execution(execution_id)


def execute_tool(
    tool: ToolDefinition,
    arguments: dict[str, Any],
    *,
    context: dict[str, Any],
    timeout: float,
    cancel_event: _CancellationSignal | None = None,
    preserve_result: bool = False,
    execution_owner: _ToolExecution | None = None,
) -> Any:
    """Observe execution without copying arguments, output or exception messages."""
    started = time.monotonic()
    status, error_type, exit_code = "success", "", None
    try:
        result = _execute_tool_impl(
            tool, arguments, context=context, timeout=timeout, cancel_event=cancel_event,
            preserve_result=preserve_result, execution_owner=execution_owner,
        )
        if isinstance(result, dict):
            reported = result.get("status")
            if reported in ("queued", "pending", "starting", "running", "cancelling"):
                status = "running"
            elif reported in ("cancelled", "stopped"):
                status = "cancelled"
            elif reported in ("failed", "error", "timeout", "timed_out", "interrupted") or result.get("ok") is False:
                status = "failed"
            if type(result.get("exit_code")) is int:
                exit_code = result["exit_code"]
                if exit_code != 0 and status == "success":
                    status = "failed"
        return result
    except BaseException as exc:
        status = (
            "running" if bool(getattr(exc, "still_running", False))
            else "cancelled" if isinstance(exc, (ToolCancelledError, KeyboardInterrupt, asyncio.CancelledError))
            else "failed"
        )
        error_type = type(exc).__name__
        raise
    finally:
        try:
            if context.get("root") and context.get("user"):
                from run.infra import record_runtime_event
                record_runtime_event(
                    Path(context["root"]), str(context["user"]),
                    category="backend",
                    name=tool.name, status=status, error_type=error_type,
                    exit_code=exit_code, duration_ms=int((time.monotonic() - started) * 1000),
                )
        except Exception as error:
            logging.getLogger(__name__).warning("tool_diagnostic_failed error_type=%s", type(error).__name__)


_LAZY_EXPORTS = {
    "ToolAnnotations": "contracts",
    "normalize_call_arguments": "normalize",
    "legacy_coerce_control": "legacy",
    "legacy_is_independent_read_only_call": "legacy",
    "legacy_dedup_policy": "legacy",
    "batch_admission": "batch_policy",
    "batch_can_admit_independently": "batch_policy",
    "is_independent_read_only_call": "batch_policy",
    "ApprovalDecision": "approval",
    "approval_context": "approval",
    "check_tool_approval": "approval",
    "describe_tool_call": "approval",
    "ToolRuntime": "runtime",
    "DecisionClosedError": "user_decisions",
    "DecisionError": "user_decisions",
    "DecisionNotFoundError": "user_decisions",
    "DecisionStore": "user_decisions",
    "TIMEOUT_SECONDS": "user_decisions",
    "validate_question": "user_decisions",
    "tool_result_payload": "result_contracts",
    "DEADLOCK_SECONDS": "execution_watchdog",
    "ExecutionIsolationRequired": "execution_watchdog",
    "MAX_ABANDONED_EXECUTIONS": "execution_watchdog",
    "execution_watchdog_snapshot": "execution_watchdog",
    "INVALID_TOOL_ARGUMENTS_STOP_REASON": "provider_tool_recovery",
    "PROVIDER_TOOL_ARGUMENTS_ERROR": "provider_tool_recovery",
    "invalid_tool_call_error": "provider_tool_recovery",
    "invalid_tool_name": "provider_tool_recovery",
    "is_invalid_tool_arguments_error": "provider_tool_recovery",
    "messages_with_tool_argument_repair": "provider_tool_recovery",
    "partition_tool_call_batch": "provider_tool_recovery",
    "response_invalid_tool_arguments_error": "provider_tool_recovery",
    "system_prompt_with_tool_argument_repair": "provider_tool_recovery",
    "tool_argument_repair_hint": "provider_tool_recovery",
    "tool_argument_repair_instruction": "provider_tool_recovery",
    "validate_tool_call_batch": "provider_tool_recovery",
    "BACKGROUND_JOB_RECONCILE_GRACE_SECONDS": "background_jobs",
    "FOREGROUND_HANDOFF": "background_jobs",
    "HEARTBEAT_LOST": "background_jobs",
    "JOB_ACTIVE_STATUSES": "background_jobs",
    "JOB_SCHEMA_VERSION": "background_jobs",
    "JOB_TERMINAL_STATUSES": "background_jobs",
    "MAX_ACTIVE_BACKGROUND_JOBS_PER_USER": "background_jobs",
    "MAX_BACKGROUND_JOB_LOG_BYTES": "background_jobs",
    "MAX_BACKGROUND_JOB_RECORD_BYTES": "background_jobs",
    "MAX_BACKGROUND_JOB_STORAGE_BYTES": "background_jobs",
    "assert_background_job_access": "background_jobs",
    "background_job_visible": "background_jobs",
    "background_reconcile_due": "background_jobs",
    "cancel_background_job": "background_jobs",
    "job_paths": "background_jobs",
    "prepare_background_job": "background_jobs",
    "public_background_job": "background_jobs",
    "publish_background_result": "background_jobs",
    "read_background_job": "background_jobs",
    "reconcile_background_job": "background_jobs",
    "required_shell_state": "background_jobs",
    "settle_required_shell_exit": "background_jobs",
    "update_background_job": "background_jobs",
    "web_shell_sessions": "background_jobs",
    "write_job_request": "background_jobs",
    "ShellInbox": "background_notifications",
    "persist_shell_result": "background_notifications",
    "ForegroundHandoff": "foreground_handoff",
    "ShellHandoffUncertain": "foreground_handoff",
    "find_handoff_receipt": "foreground_handoff",
}


def __getattr__(name: str) -> Any:
    from importlib import import_module

    module = _LAZY_EXPORTS.get(name)
    if module is None:
        raise AttributeError(name)
    return getattr(import_module(f"run.tools.{module}"), name)
