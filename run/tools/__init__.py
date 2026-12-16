"""工具发现、清单验证和执行。"""

from __future__ import annotations

import logging

from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from run.tools.runtime import ToolRuntime as ToolRuntime, _ToolExecution
    from run.tools.foreground_handoff import ShellHandoffUncertain as ShellHandoffUncertain
    from run.tools.background_notifications import ShellInbox as ShellInbox
    from run.tools.provider_tool_recovery import tool_argument_repair_hint as tool_argument_repair_hint
    from run.tools.background_jobs import (
        FOREGROUND_HANDOFF as FOREGROUND_HANDOFF,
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
import copy
import importlib.util
import inspect
import math
import os
import sys
import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor, TimeoutError as FutureTimeout
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Protocol

from plugins.manifest import TOOL_TIMEOUT_POLICIES, PluginManifest, PluginManifestError, discover_plugin_manifests
from provider.request_scope import provider_request_scope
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
from run.infra import diagnostic_text, run_awaitable, start_isolated_tool
from run.config import MainAgentSourcePolicy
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


_TOOL_PERMISSIONS = frozenset({"read", "write", "delete", "external"})
_TOOL_TIMEOUT_CLEANUP_GRACE = 1.0
_TOOL_CANCEL_CLEANUP_GRACE = 0.1
_AGENT_TOOL_WATCHDOG_GRACE = 5.0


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


@dataclass(slots=True)
class ToolDefinition:
    name: str
    description: str
    input_schema: dict[str, Any]
    version: str
    enabled: bool
    entrypoint: str
    source: str
    directory: Path
    strict: bool = False
    timeout_policy: str = "argument_or_default"
    timeout_grace_seconds: float = 0.0
    execution_mode: str = "thread"
    permission: str = "write"
    overrides: list[str] = field(default_factory=list)
    _callable: Callable[..., Any] | None = field(default=None, repr=False)
    _loaded_from_entrypoint: bool = field(default=False, init=False, repr=False)

    def openai_schema(self) -> dict[str, Any]:
        return {
            "type": "function",
            "function": {
                "name": self.name,
                "description": self.description,
                "parameters": self.input_schema,
                "strict": self.strict,
            },
        }

    def load_callable(self) -> Callable[..., Any]:
        if self._callable is not None:
            return self._callable
        file_name, separator, function_name = self.entrypoint.partition(":")
        if not separator or not file_name or not function_name:
            raise ToolError(f"工具 {self.name} entrypoint 无效：{self.entrypoint}")
        module_path = self.directory / file_name
        if not module_path.is_file():
            raise ToolError(f"工具 {self.name} 入口文件不存在：{module_path}")
        module_name = f"kemo_tool_{self.name}_{uuid.uuid4().hex}"
        spec = importlib.util.spec_from_file_location(module_name, module_path)
        if spec is None or spec.loader is None:
            raise ToolError(f"无法加载工具模块：{module_path}")
        module = importlib.util.module_from_spec(spec)
        sys.modules[module_name] = module
        try:
            spec.loader.exec_module(module)
        finally:
            sys.modules.pop(module_name, None)
        function = getattr(module, function_name, None)
        if not callable(function):
            raise ToolError(f"工具 {self.name} 入口不可调用：{self.entrypoint}")
        self._callable = function
        self._loaded_from_entrypoint = True
        return function


@dataclass(slots=True)
class ToolRegistry:
    tools: dict[str, ToolDefinition]
    plugin_manifests: tuple[PluginManifest, ...] = ()

    def enabled_tools(self, *, exclude: set[str] | None = None) -> list[ToolDefinition]:
        blocked = exclude or set()
        return [
            tool
            for tool in self.tools.values()
            if tool.enabled and tool.name not in blocked
        ]

    def schemas(self, *, exclude: set[str] | None = None) -> list[dict[str, Any]]:
        return [tool.openai_schema() for tool in self.enabled_tools(exclude=exclude)]

    def protocol_tools(self, *, exclude: set[str] | None = None):
        from provider.protocol.models import ToolDefinition as ProtocolTool
        return [ProtocolTool(
            name=tool.name, description=tool.description,
            parameters=copy.deepcopy(tool.input_schema), strict=tool.strict,
        ) for tool in self.enabled_tools(exclude=exclude)]

    def selected(self, names: set[str]) -> "ToolRegistry":
        selected = {
            name: tool
            for name, tool in self.tools.items()
            if name in names and tool.enabled
        }
        manifests = tuple(
            manifest
            for manifest in self.plugin_manifests
            if str(manifest.tool.get("name") or "") in selected
        )
        return ToolRegistry(selected, manifests)

    def get(self, name: str) -> ToolDefinition:
        tool = self.tools.get(name)
        if tool is None:
            raise ToolError(f"未知工具：{name}")
        if not tool.enabled:
            raise ToolError(f"工具已禁用：{name}")
        return tool


def _definition(manifest: PluginManifest) -> ToolDefinition:
    raw = manifest.tool
    return ToolDefinition(
        name=str(raw["name"]),
        description=str(raw["description"]),
        input_schema=raw["input_schema"],
        version=str(raw["version"]),
        enabled=bool(raw["enabled"]),
        entrypoint=str(raw["entrypoint"]),
        source="plugins",
        directory=manifest.descriptor.path.parent,
        strict=bool(raw.get("strict", False)),
        timeout_policy=str(raw.get("timeout_policy") or "argument_or_default"),
        timeout_grace_seconds=float(raw.get("timeout_grace_seconds") or 0),
        execution_mode=str(raw.get("execution_mode") or "process"),
        permission=str(raw.get("permission") or "write"),
    )


def discover_tools(root: Path, user: str) -> ToolRegistry:
    """Discover executable tools from paired SKILL.md and plugin.yaml files."""

    del user  # The executable-tool surface is intentionally user-independent.
    try:
        manifests = discover_plugin_manifests(root)
    except PluginManifestError as exc:
        raise ToolError(str(exc)) from exc
    tools = {manifest.tool["name"]: _definition(manifest) for manifest in manifests}
    return ToolRegistry(tools, manifests)


def apply_runtime_tool_policy(
    registry: ToolRegistry,
    config: dict[str, Any],
    *,
    allowed_permissions: set[str] | None = None,
    allow_run_todo: bool = False,
) -> ToolRegistry:
    """Apply global runtime switches that control individual registered tools."""

    source_policy = MainAgentSourcePolicy.from_config(config)
    memory = config.get("memory") or {}
    if not isinstance(memory, dict):
        raise ToolError("memory 配置必须是对象")
    history_read_enabled = memory.get("history_read_enabled", True)
    if not isinstance(history_read_enabled, bool):
        raise ToolError("memory.history_read_enabled 必须是布尔值")
    names = set(registry.tools)
    if not source_policy.plugins.unrestricted:
        names &= set(source_policy.plugins.names)
    if not history_read_enabled:
        names.discard("history_search")
    from run.config import interactive_decisions_enabled
    if not interactive_decisions_enabled(config):
        names.discard("user_decision")
    if not allow_run_todo:
        names.discard("todo")
    configured_permissions = set(source_policy.plugin_permissions)
    if allowed_permissions is None:
        allowed_permissions = configured_permissions
    else:
        allowed_permissions &= configured_permissions
    if allowed_permissions is not None:
        unknown_permissions = allowed_permissions - _TOOL_PERMISSIONS
        if unknown_permissions:
            raise ToolError(
                f"未知工具权限级别：{', '.join(sorted(unknown_permissions))}"
            )
        names = {
            name for name in names
            if registry.tools[name].permission in allowed_permissions
        }
    return registry.selected(names)


def validate_arguments(schema: dict[str, Any], arguments: dict[str, Any]) -> None:
    if not isinstance(arguments, dict):
        raise ToolValidationError("工具参数必须是 JSON 对象")
    properties = schema.get("properties") or {}
    required = schema.get("required") or []
    missing = [name for name in required if name not in arguments]
    if missing:
        raise ToolValidationError(f"缺少必填参数：{', '.join(missing)}")
    if schema.get("additionalProperties") is False:
        extras = [name for name in arguments if name not in properties]
        if extras:
            raise ToolValidationError(f"未知参数：{', '.join(extras)}")
    for name, value in arguments.items():
        rule = properties.get(name)
        if not isinstance(rule, dict):
            continue
        expected = rule.get("type")
        matches = {
            "string": isinstance(value, str),
            "integer": isinstance(value, int) and not isinstance(value, bool),
            "number": isinstance(value, (int, float)) and not isinstance(value, bool),
            "boolean": isinstance(value, bool),
            "object": isinstance(value, dict),
            "array": isinstance(value, list),
            "null": value is None,
        }.get(str(expected), True)
        if not matches:
            raise ToolValidationError(f"参数 {name} 类型应为 {expected}", field=name, kind="type")
        if isinstance(value, (int, float)) and not isinstance(value, bool):
            if "minimum" in rule and value < rule["minimum"]:
                raise ToolValidationError(f"参数 {name} 小于最小值 {rule['minimum']}", field=name, kind="minimum")
            if "maximum" in rule and value > rule["maximum"]:
                raise ToolValidationError(f"参数 {name} 大于最大值 {rule['maximum']}", field=name, kind="maximum")


def _positive_timeout(value: Any, *, field: str) -> float:
    if isinstance(value, bool):
        raise ToolValidationError(f"{field} 必须是正数")
    try:
        timeout = float(value)
    except (TypeError, ValueError) as exc:
        raise ToolValidationError(f"{field} 必须是正数") from exc
    if not math.isfinite(timeout) or timeout <= 0:
        raise ToolValidationError(f"{field} 必须是正数")
    return timeout


DEFAULT_QUERY_WAIT_SECONDS = 30


def query_wait_seconds(timeout: Any, *, action: str = "status") -> int:
    if type(timeout) is not int or not 1 <= timeout <= 60:
        raise ValueError(f"{action} 等待的 timeout 必须是 1..60 秒的整数")
    return timeout


def shell_status_wait_seconds(timeout: int | None) -> int:
    return query_wait_seconds(DEFAULT_QUERY_WAIT_SECONDS if timeout is None else timeout)


def resolve_tool_timeout(
    tool: ToolDefinition,
    arguments: dict[str, Any],
    *,
    default_timeout: float,
    context: dict[str, Any] | None = None,
) -> float:
    """Resolve one tool watchdog deadline from its declared runtime policy."""

    default = _positive_timeout(default_timeout, field="tools.timeout")
    if tool.timeout_policy not in TOOL_TIMEOUT_POLICIES:
        raise ToolValidationError(
            f"工具 {tool.name} timeout_policy 无效：{tool.timeout_policy}"
        )
    action = arguments.get("action")
    if arguments.get("wait") is True and (
        (tool.name in {"shell", "subagent_dispatch"} and action == "status")
        or (tool.name == "shell" and action == "read")
        or (tool.name == "user_decision" and action == "get")
    ):
        try:
            wait_seconds = query_wait_seconds(arguments.get("timeout", DEFAULT_QUERY_WAIT_SECONDS), action=action)
        except ValueError as exc:
            raise ToolValidationError(str(exc)) from exc
        # 预留执行启动、最后一次查状态和回传的时间，不延长查询本身的等待。
        return wait_seconds + 5.0
    if tool.name == "shell" and action in (None, "run") and arguments.get("background") is True:
        from run.tools.shell_policy import SHELL_DEFAULT_CAP
        requested = arguments.get("timeout")
        if (arguments.get("lifetime") == "independent" or arguments.get("no_timeout") is True
                or type(requested) is int and requested > SHELL_DEFAULT_CAP):
            # This watchdog owns submission, not the job's (possibly open-ended) execution budget.
            return 10.0
    # user_decision 的 timeout 只属于上面的等待查询，其他操作仍用原默认期限。
    if tool.timeout_policy == "submission" or tool.name == "user_decision":
        return default
    properties = tool.input_schema.get("properties") or {}
    timeout_rule = properties.get("timeout")
    if tool.timeout_policy == "agent_runtime":
        # A caller-provided subagent timeout is the deadline for this tool as
        # well.  Otherwise the process/thread watchdog can expire first and
        # hide the task id that lets the caller inspect or cancel a still-
        # running subagent.
        if "timeout" in arguments and isinstance(timeout_rule, dict):
            requested = _positive_timeout(arguments["timeout"], field="参数 timeout")
            grace = float(tool.timeout_grace_seconds)
            if not math.isfinite(grace) or grace < 0 or grace > 30:
                raise ToolValidationError(
                    f"工具 {tool.name} timeout_grace_seconds 必须是 0..30 秒之间"
                )
            return requested + grace
        runtime_timeout = (context or {}).get("agent_timeout", default)
        return _positive_timeout(
            runtime_timeout,
            field="agent_runtime.default_timeout",
        ) + _AGENT_TOOL_WATCHDOG_GRACE

    if "timeout" in arguments and isinstance(timeout_rule, dict):
        requested = _positive_timeout(arguments["timeout"], field="参数 timeout")
        grace = float(tool.timeout_grace_seconds)
        if not math.isfinite(grace) or grace < 0 or grace > 30:
            raise ToolValidationError(
                f"工具 {tool.name} timeout_grace_seconds 必须在 0..30 秒之间"
            )
        return requested + grace
    return default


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


class _CancellationSignal(Protocol):
    def is_set(self) -> bool: ...


def _is_foreground_shell_run(name: str, arguments: dict[str, Any]) -> bool:
    return name == "shell" and arguments.get("action", "run") == "run" and not arguments.get("background")


def _execute_tool_process(
    tool: ToolDefinition,
    arguments: dict[str, Any],
    *,
    context: dict[str, Any],
    effective_timeout: float,
    cancel_event: _CancellationSignal | None,
    preserve_result: bool = False,
    execution_owner: _ToolExecution | None = None,
) -> Any:
    file_name, separator, function_name = tool.entrypoint.partition(":")
    if not separator or not file_name or not function_name:
        raise ToolError(f"工具 {tool.name} entrypoint 无效：{tool.entrypoint}")
    outbound_transport = None
    if tool.name == "external_message":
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
                grace = 0.3 if foreground_shell else _TOOL_CANCEL_CLEANUP_GRACE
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
                    snapshot = _enforce_tool_result_limit(
                        tool.name, arguments, value, context=context, preserve_result=False,
                    )
                raise ToolCancelledError(_cancelled_message(execution_owner), snapshot=snapshot,
                                         exit_confirmed=exited)
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                if execution_owner is not None:
                    execution_owner.claim_terminal()
                call.request_cancel()
                exited = call.wait(_TOOL_TIMEOUT_CLEANUP_GRACE)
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
                return _enforce_tool_result_limit(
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
    if tool.name == "file" and isinstance(arguments, dict):
        mode = arguments.get("mode")
        if mode is not None and mode not in {"name", "content"}:
            raise ToolValidationError(
                "mode 只接受 name / content；旧值 file、name 对应 name，"
                "旧值 text、content、code 对应 content"
            )
    if tool.name == "web_search" and isinstance(arguments, dict):
        if "include_answer" in arguments:
            raise ToolValidationError(
                "answer 只接受 none / basic / advanced（替代原 include_answer）"
            )
        if "include_raw_content" in arguments:
            raise ToolValidationError(
                "raw_content 只接受 none / markdown / text（替代原 include_raw_content）"
            )
    validate_arguments(tool.input_schema, arguments)
    if cancel_event is not None and cancel_event.is_set():
        raise ToolCancelledError(_cancelled_message(execution_owner))
    if tool.name == "shell":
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
            try:
                value = future.result(timeout=min(0.1, remaining))
                return _enforce_tool_result_limit(
                    tool.name, arguments, value, context=context, preserve_result=preserve_result,
                )
            except FutureTimeout:
                continue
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


_DOMAIN_MODULES = (
    "runtime",
    "user_decisions",
    "result_contracts",
    "execution_watchdog",
    "provider_tool_recovery",
    "background_jobs",
    "background_notifications",
    "foreground_handoff",
)


def __getattr__(name: str):
    from importlib import import_module

    for module_name in _DOMAIN_MODULES:
        module = import_module(f"run.tools.{module_name}")
        if hasattr(module, name):
            return getattr(module, name)
    raise AttributeError(name)
