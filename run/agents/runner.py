"""仅通过显式输入独立执行子代理。"""

from __future__ import annotations

import copy
import importlib.util
import math
import sys
import threading
import time
import uuid
from collections.abc import Collection
from concurrent.futures import ThreadPoolExecutor
from contextlib import nullcontext
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable

from events import RunEvent
from provider.factory import create_provider
from provider.protocol.models import (
    ToolDefinition,
    Usage,
)
from provider.request_scope import provider_priority, provider_request_scope
from agents._runtime.resources import (
    AgentPromptBundle,
    build_agent_prompt_bundle,
    build_agent_tool_registry,
)
from run.agents import AgentDefinition, AgentRegistry, discover_agents
from run.agents.card_stream import AgentCardStream
from run.config import load_config
from run.tools import (
    ExecutionCapacityError,
    abandon_execution,
    attach_execution,
    release_execution,
    reserve_execution,
)
from run.agents.model_loop import run_model as _run_model_loop
from run.agents.continuation import ContinuationState, definition_digest
from run.agents.budgets import SegmentBudget, execution_error_detail, execution_timeout
from run.retry import HOST_CONTROL_EXCEPTIONS, RetryLedger, RunAttemptContext, run_attempts
from run.tools import ToolRegistry


_AGENT_TIMEOUT_CLEANUP_GRACE = 1.0
_AGENT_CANCEL_CLEANUP_GRACE = 0.1
_SERIAL_EXECUTION_LOCKS_GUARD = threading.RLock()
_SERIAL_EXECUTION_LOCKS: dict[tuple[str, str], threading.Lock] = {}
_SERIAL_EXECUTION_LOCAL = threading.local()


from run.agents.retry_policy import (
    _MAX_AGENT_RETRY_ATTEMPTS,
    _AgentRetryState,
    _agent_error_is_retryable,
    _agent_retry_delay_seconds,
    _agent_retry_reason,
)

def _run_agent_with_retries(
    function: Callable[[Any, dict[str, Any]], "AgentRunResult"],
    context: Any,
    input_data: dict[str, Any],
    *,
    max_attempts: int,
) -> "AgentRunResult":
    state = _AgentRetryState()
    ledger = RetryLedger(max_attempts=max(1, int(max_attempts)))

    def run_once(attempt: RunAttemptContext) -> "AgentRunResult":
        context.attempt = attempt.attempt_index
        context.max_attempts = max_attempts
        context.retry_state = state
        context.retry_ledger = ledger
        state.progress = False
        try:
            result = function(context, input_data)
        except BaseException as exc:
            if isinstance(exc, HOST_CONTROL_EXCEPTIONS):
                raise
            setattr(exc, "retry_progress", state.progress)
            raise
        if not isinstance(result, AgentRunResult):
            raise AgentRunError(
                f"子代理 {context.definition.name} executor 必须返回 AgentRunResult"
            )
        result.metadata = {
            **result.metadata,
            "retry_attempts": attempt.attempt_index,
            "retry_max_attempts": attempt.max_attempts,
        }
        return result

    def retryable(exc: BaseException) -> bool:
        if isinstance(exc, AgentCancelledError):
            return False
        if context.cancel_event.is_set():
            raise AgentCancelledError(
                f"子代理 {context.definition.name} 已取消"
            ) from exc
        continuation = getattr(context, "continuation", None)
        if continuation is not None and continuation.wrap_up.is_set():
            return False
        allowed = _agent_error_is_retryable(exc, cancel_event=context.cancel_event)
        if allowed and continuation is not None and continuation.available:
            with continuation.lock:
                continuation.initial = copy.deepcopy(continuation.payload)
                continuation.initial["usage"] = copy.deepcopy(state.usage)
                continuation.initial["retry_resume"] = True
        return allowed

    def on_retry(attempt: RunAttemptContext, exc: BaseException) -> None:
        _event(
            context.event_callback,
            agent=context.definition.name,
            status="retrying",
            task_id=context.task_id,
            source=context.source,
            session_id=context.session_id,
            detail={
                "failed_attempt": attempt.attempt_index,
                "next_attempt": attempt.attempt_index + 1,
                "max_attempts": attempt.max_attempts,
                "max_retries": max(0, attempt.max_attempts - 1),
                "consecutive_failures": ledger.consecutive_failures,
                "run_attempt": attempt.attempt_index,
                "retry_progress": bool(getattr(exc, "retry_progress", False)),
                "exception_type": type(exc).__name__,
                "reason": _agent_retry_reason(exc),
            },
        )

    def wait_before_retry(attempt: RunAttemptContext, exc: BaseException) -> None:
        if context.cancel_event.wait(
            _agent_retry_delay_seconds(exc, attempt.attempt_index)
        ):
            raise AgentCancelledError(
                f"子代理 {context.definition.name} 重试等待期间已取消"
            ) from exc

    return run_attempts(
        run_once,
        ledger=ledger,
        should_retry_error=retryable,
        on_retry=on_retry,
        wait_before_retry=wait_before_retry,
    )


def _serial_execution_key(root: Path, user: str) -> tuple[str, str]:
    return str(root.resolve()).casefold(), user


def _serial_execution_lock(key: tuple[str, str]) -> threading.Lock:
    """Return the process-local write lock shared by every runner for one user."""

    with _SERIAL_EXECUTION_LOCKS_GUARD:
        return _SERIAL_EXECUTION_LOCKS.setdefault(key, threading.Lock())


def _owned_serial_execution_keys() -> set[tuple[str, str]]:
    keys = getattr(_SERIAL_EXECUTION_LOCAL, "keys", None)
    if keys is None:
        keys = set()
        _SERIAL_EXECUTION_LOCAL.keys = keys
    return keys


def _execute_agent(
    function: Callable[[Any, dict[str, Any]], "AgentRunResult"],
    context: Any,
    input_data: dict[str, Any],
    *,
    serial_lock: threading.Lock | None,
    serial_key: tuple[str, str] | None,
    max_attempts: int,
) -> "AgentRunResult":
    def execute() -> AgentRunResult:
        owned = _owned_serial_execution_keys()
        if serial_key is not None:
            owned.add(serial_key)
        status = "failed"
        try:
            priority = 1 if context.definition.capabilities.exposure != "tool" else 2
            with provider_priority(priority), provider_request_scope(
                context.runner.root, context.runner.user, context.source, context.session_id,
            ):
                result = _run_agent_with_retries(
                    function,
                    context,
                    input_data,
                    max_attempts=max_attempts,
                )
                status = "completed"
                return result
        except AgentCancelledError:
            status = "cancelled"
            raise
        finally:
            try:
                stream = context.card_stream
                if stream is not None and stream.opened:
                    state = context.continuation
                    if context.cancel_event.is_set() or status == "cancelled":
                        status = "cancelled"
                    elif state is not None and state.wrap_up.is_set():
                        status = "limited"
                    if state is not None:
                        state.finish(stream, status)
            finally:
                if serial_key is not None:
                    owned.discard(serial_key)

    if serial_lock is not None:
        with serial_lock:
            if context.cancel_event.is_set():
                raise AgentCancelledError(
                    f"子代理 {context.definition.name} 在等待用户级串行执行时已取消"
                )
            return execute()
    if serial_key is not None:
        if context.cancel_event.is_set():
            raise AgentCancelledError(
                f"子代理 {context.definition.name} 在等待用户级串行执行时已取消"
            )
        return execute()
    return execute()


from run.agents.contracts import (
    AgentCancelledError,
    AgentExecutionCapacityError,
    AgentInputError,
    AgentOutputError as AgentOutputError,
    AgentProviderError as AgentProviderError,
    AgentRunError,
    AgentRunResult,
    AgentTimeoutError,
    AgentToolLimitError,
    AgentToolRetryError as AgentToolRetryError,
    _event,
    validate_json_schema,
)



@dataclass(slots=True)
class AgentExecutionContext:
    runner: "AgentRunner"
    definition: AgentDefinition
    prompt_bundle: AgentPromptBundle
    tool_registry: ToolRegistry
    cancel_event: threading.Event
    model_override: str | None
    max_tokens: int | None
    task_id: str
    structured_output_tool: bool
    source: str = ""
    session_id: str = ""
    event_callback: Callable[[RunEvent], None] | None = field(default=None, repr=False)
    attempt: int = 1
    max_attempts: int = 1
    retry_state: _AgentRetryState | None = field(default=None, repr=False)
    retry_ledger: RetryLedger | None = field(default=None, repr=False)
    continuation: ContinuationState | None = field(default=None, repr=False)
    card_stream: AgentCardStream | None = field(default=None, repr=False)
    budget: Any = field(default=None, repr=False)
    input_token_limit: int | None = None
    compression_budget: Any = None
    managed: bool = False
    root_execution_id: str = ""
    parent_task_id: str = ""
    integration_id: str = ""
    # Some paged executors supply their own bounded continuation instead of prior turns.
    independent_inputs: bool = False
    # JSON-only executors may reject private data before it reaches cards or tools.
    json_output_guard: Callable[[Any], None] | None = field(default=None, repr=False)

    def run_model(self, input_data: dict[str, Any]) -> AgentRunResult:
        if self.cancel_event.is_set():
            raise AgentCancelledError(f"子代理 {self.definition.name} 已取消")
        with (self.budget.model_scope() if self.managed and self.budget.timeout is not None else nullcontext()):
            return self.runner._run_model(
                self,
                input_data,
                retry_state=self.retry_state,
                attempt=self.attempt,
                max_attempts=self.max_attempts,
            )


def _load_executor(
    definition: AgentDefinition,
) -> Callable[[AgentExecutionContext, dict[str, Any]], Any]:
    if definition.executor == "builtin:llm":
        return lambda context, input_data: context.run_model(input_data)
    file_name, _, function_name = definition.executor.partition(":")
    path = definition.directory / file_name
    module_name = f"kemo_agent_executor_{definition.name}_{uuid.uuid4().hex}"
    spec = importlib.util.spec_from_file_location(module_name, path)
    if spec is None or spec.loader is None:
        raise AgentRunError(f"无法加载子代理执行模块：{path}")
    module = importlib.util.module_from_spec(spec)
    sys.modules[module_name] = module
    try:
        spec.loader.exec_module(module)
    finally:
        sys.modules.pop(module_name, None)
    function = getattr(module, function_name, None)
    if not callable(function):
        raise AgentRunError(f"子代理执行入口不可调用：{definition.executor}")
    return function


class AgentRunner:
    def __init__(
        self,
        root: Path,
        user: str,
        *,
        config: dict[str, Any] | None = None,
        registry: AgentRegistry | None = None,
        provider_factory: Callable[[dict[str, Any]], Any] = create_provider,
    ) -> None:
        self.root = root.resolve()
        self.user = user
        self.config = config or load_config(user, self.root)
        self.memory_review_leased = False
        self._fixed_registry = registry
        self.registry = registry or discover_agents(self.root, self.user)
        self.provider_factory = provider_factory

    def refresh_registry(self) -> AgentRegistry:
        if self._fixed_registry is None:
            self.registry = discover_agents(self.root, self.user)
        return self.registry

    @staticmethod
    def _usage_dict(usage: Usage) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "prompt_tokens": int(usage.input_tokens or 0),
            "completion_tokens": int(usage.output_tokens or 0),
            "total_tokens": int(
                usage.total_tokens
                if usage.total_tokens is not None
                else (usage.input_tokens or 0) + (usage.output_tokens or 0)
            ),
            "estimated": not usage.measurement.exact,
            "source": getattr(usage.measurement.mode, "value", str(usage.measurement.mode)),
            # Every successful Provider response represents one request.  This
            # marker lets the outer conversation runtime count nested requests
            # without guessing from token totals.
            "provider_request_count": 1,
        }
        if usage.cached_input_tokens is not None:
            # Preserve an explicit zero: it means the provider reported a
            # measured cache miss, not that cache information was unavailable.
            payload["cached_tokens"] = int(usage.cached_input_tokens)
        if usage.reasoning_tokens is not None:
            payload["reasoning_tokens"] = int(usage.reasoning_tokens)
        if usage.visible_output_tokens is not None:
            payload["visible_output_tokens"] = int(usage.visible_output_tokens)
        if usage.measurement is not None:
            payload["measurement"] = usage.measurement.model_dump(mode="json")
        if usage.media is not None:
            payload["media"] = usage.media.model_dump(mode="json")
        if usage.stages:
            payload["stages"] = [
                stage.model_dump(mode="json") for stage in usage.stages
            ]
        if usage.provider_raw:
            payload["provider_raw"] = dict(usage.provider_raw)
        return payload

    @staticmethod
    def _merge_usage(total: dict[str, Any], usage: dict[str, Any]) -> None:
        # Use the same cache/request-aware aggregation as the main
        # conversation runtime.  The old implementation only added
        # prompt/completion/total tokens, which silently discarded cache
        # diagnostics and every nested Provider request count.
        from run.infra import merge_usage_dict

        merge_usage_dict(total, usage)

    @staticmethod
    def _tool_definitions(schemas: list[dict[str, Any]]) -> list[ToolDefinition]:
        definitions: list[ToolDefinition] = []
        for raw in schemas:
            function = (
                (checked_432 if isinstance(checked_432 := raw.get("function"), dict) else raw)
            )
            definitions.append(
                ToolDefinition(
                    name=str(function.get("name") or ""),
                    description=str(function.get("description") or ""),
                    parameters=dict(
                        function.get("parameters")
                        or function.get("input_schema")
                        or {"type": "object"}
                    ),
                    strict=bool(function.get("strict", True)),
                )
            )
        return definitions

    def _run_model(
        self,
        context: AgentExecutionContext,
        input_data: dict[str, Any],
        *,
        retry_state: _AgentRetryState | None = None,
        attempt: int = 1,
        max_attempts: int = 1,
    ) -> AgentRunResult:
        """Compatibility entry point delegated to the model loop module."""

        return _run_model_loop(
            self,
            context,
            input_data,
            retry_state=retry_state,
            attempt=attempt,
            max_attempts=max_attempts,
        )
    def run(
        self,
        name: str,
        input_data: dict[str, Any],
        *,
        cancel_event: threading.Event | None = None,
        timeout: float | None = None,
        timeout_survival_seconds: float | None = None,
        model_override: str | None = None,
        event_callback: Callable[[RunEvent], None] | None = None,
        task_id: str = "",
        max_tokens: int | None = None,
        structured_output_tool: bool = False,
        source: str = "",
        session_id: str = "",
        resume_state: dict[str, Any] | None = None,
        run_count: int = 1,
        max_tool_calls: int | None = None,
        input_token_limit: int | None = None,
        compression_budget: Any = None,
        managed: bool = False,
        store_definition_digest: str = "",
        allowed_tools: Collection[str] | None = None,
        root_execution_id: str = "",
        parent_task_id: str = "",
        integration_id: str = "",
    ) -> AgentRunResult:
        definition = self.refresh_registry().get(name)
        expected = None
        if store_definition_digest:
            from store.runtime.queue import fingerprint
            from store.runtime.deployment import runtime_profile
            if fingerprint(definition) != store_definition_digest:
                raise AgentRunError("市场安装代理定义已变化")
            from store.runtime.contracts import StoreError
            try:
                definition, expected = runtime_profile(self.root, self.user, definition, source, session_id, task_id)
            except (StoreError, OSError) as exc:
                raise AgentRunError("市场部署未获授权") from exc
        if resume_state is not None and resume_state.get("definition_digest") != definition_digest(definition):
            raise AgentRunError("子代理定义已改变，拒绝执行旧续跑快照")
        if not isinstance(input_data, dict):
            raise AgentInputError("子代理输入必须是 JSON 对象")
        if input_token_limit is not None and (
            type(input_token_limit) is not int or input_token_limit < 1
        ):
            raise AgentInputError("input_token_limit 必须是正整数")
        try:
            validate_json_schema(input_data, definition.input_schema)
        except AgentInputError as exc:
            from run.agents.contracts import agent_input_hint
            hint = agent_input_hint(
                definition.input_schema, input_data, field_path=exc.field_path,
                expected_type=exc.expected_type, reason=exc.reason,
            )
            raise AgentInputError(
                str(exc), schema_hint=hint, field_path=exc.field_path,
                expected_type=exc.expected_type, reason=exc.reason,
            ) from exc
        caller_cancel_event = cancel_event
        if caller_cancel_event is not None and caller_cancel_event.is_set():
            raise AgentCancelledError(f"子代理 {name} 已取消")
        managed = bool(managed and source and session_id and task_id and caller_cancel_event is not None)
        stopped = caller_cancel_event if managed and caller_cancel_event is not None else threading.Event()
        effective_timeout = execution_timeout(definition, timeout, managed=managed)
        raw_survival = timeout_survival_seconds
        if raw_survival is None:
            raw_survival = (self.config.get("agent_runtime") or {}).get(
                "timeout_survival_seconds", 0.0
            )
        try:
            survival_seconds = float(raw_survival)
        except (TypeError, ValueError) as exc:
            raise AgentRunError("子代理 timeout_survival_seconds 必须是非负数") from exc
        if not math.isfinite(survival_seconds) or survival_seconds < 0:
            raise AgentRunError("子代理 timeout_survival_seconds 必须是非负数")
        prompt_bundle = build_agent_prompt_bundle(
            self.root,
            self.user,
            definition,
            self.config,
        )
        tool_registry = build_agent_tool_registry(
            self.root,
            self.user,
            definition,
            self.config,
            allowed_tools=allowed_tools,
            allow_forbidden=source == "store",
        )
        if expected is not None and set(tool_registry.tools) != expected:
            raise AgentRunError("市场安装代理工具权限已变化")
        context = AgentExecutionContext(
            runner=self,
            definition=definition,
            prompt_bundle=prompt_bundle,
            tool_registry=tool_registry,
            cancel_event=stopped,
            model_override=model_override,
            max_tokens=max_tokens,
            task_id=task_id,
            structured_output_tool=bool(structured_output_tool),
            source=str(source or "").strip(),
            session_id=str(session_id or "").strip(),
            event_callback=event_callback,
            continuation=ContinuationState(
                self, definition, task_id, str(source), str(session_id), input_data,
                resume_state=resume_state, run_count=run_count,
            ),
            budget=SegmentBudget(definition, max_tool_calls, effective_timeout, resume_state),
            input_token_limit=input_token_limit,
            compression_budget=compression_budget,
            managed=managed,
            root_execution_id=str(root_execution_id or "").strip(),
            parent_task_id=str(parent_task_id or "").strip(),
            integration_id=str(integration_id or "").strip(),
        )
        function = _load_executor(definition)
        _event(
            event_callback,
            agent=name,
            status="started",
            task_id=task_id,
            source=context.source,
            session_id=context.session_id,
        )
        try:
            execution_id = reserve_execution(
                f"agent:{self.root}:{self.user}:{name}"
            )
        except ExecutionCapacityError as exc:
            raise AgentExecutionCapacityError(str(exc)) from exc
        executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix=f"agent-{name}")
        serial_key = (
            _serial_execution_key(self.root, self.user)
            if definition.execution == "background_serial"
            else None
        )
        serial_lock = (
            None
            if serial_key is None or serial_key in _owned_serial_execution_keys()
            else _serial_execution_lock(serial_key)
        )
        try:
            context.budget.start_deadline()
            future = executor.submit(
                _execute_agent,
                function,
                context,
                input_data,
                serial_lock=serial_lock,
                serial_key=serial_key,
                max_attempts=_MAX_AGENT_RETRY_ATTEMPTS,
            )
            attach_execution(execution_id, future, executor)
        except BaseException:
            release_execution(execution_id)
            executor.shutdown(wait=False, cancel_futures=True)
            raise

        def cancel_execution():
            stopped.set()
            future.cancel()
            cleanup_deadline = time.monotonic() + _AGENT_CANCEL_CLEANUP_GRACE
            while not future.done() and time.monotonic() < cleanup_deadline:
                time.sleep(0.05)
            process_terminated = not abandon_execution(execution_id)
            if future.done() and not future.cancelled():
                inner = future.exception()
                if isinstance(inner, AgentCancelledError):
                    return inner
            return AgentCancelledError(
                (f"子代理 {name} 执行已退出" if process_terminated
                 else f"子代理 {name} 已请求中断，底层执行仍在运行"),
                process_terminated=process_terminated,
                completion_future=(None if process_terminated else future),
            )

        try:
            while True:
                if caller_cancel_event is not None and caller_cancel_event.is_set():
                    raise cancel_execution()
                if future.done():
                    result = future.result()
                    break
                remaining = context.budget.time_left()
                if remaining is not None and remaining <= 0:
                    continuation = context.continuation
                    if continuation is not None and continuation.enabled:
                        continuation.timed_out.set()
                        continuation.wrap_up.set()
                    if survival_seconds > 0:
                        survival_deadline = time.monotonic() + survival_seconds
                        while not future.done():
                            if (
                                caller_cancel_event is not None
                                and caller_cancel_event.is_set()
                            ):
                                raise cancel_execution()
                            survival_remaining = survival_deadline - time.monotonic()
                            if survival_remaining <= 0:
                                break
                            time.sleep(min(0.05, survival_remaining))
                        if future.done():
                            if caller_cancel_event is not None and caller_cancel_event.is_set():
                                raise AgentCancelledError(
                                    f"子代理 {name} 已取消", process_terminated=True,
                                )
                            try:
                                result = future.result()
                            except HOST_CONTROL_EXCEPTIONS:
                                raise
                            except Exception as exc:
                                if continuation is None or not continuation.enabled:
                                    raise
                                raise AgentTimeoutError(
                                    f"子代理 {name} 超时停止，收尾未完成",
                                    process_terminated=True,
                                    partial_result=continuation.partial(name),
                                    continuation=continuation,
                                ) from exc
                            if not isinstance(result, AgentRunResult):
                                raise AgentRunError(
                                    f"子代理 {name} executor 必须返回 AgentRunResult"
                                )
                            if continuation is not None and continuation.enabled and continuation.timed_out.is_set():
                                raise AgentTimeoutError(
                                    f"子代理 {name} 超时停止，已保存本轮结论",
                                    process_terminated=True,
                                    partial_result=continuation.partial(name, result.model),
                                    continuation=continuation,
                                )
                            result.metadata = {
                                **result.metadata,
                                "completed_after_timeout": True,
                                "timeout_seconds": effective_timeout,
                                "timeout_survival_seconds": survival_seconds,
                            }
                            _event(
                                event_callback,
                                agent=name,
                                status="completed_after_timeout",
                                task_id=task_id,
                                source=context.source,
                                session_id=context.session_id,
                                detail={
                                    "usage": result.usage,
                                    "model": result.model,
                                    "timeout_seconds": effective_timeout,
                                    "timeout_survival_seconds": survival_seconds,
                                },
                            )
                            return result
                    stopped.set()
                    future.cancel()
                    cleanup_deadline = time.monotonic() + _AGENT_TIMEOUT_CLEANUP_GRACE
                    while not future.done():
                        cleanup_remaining = cleanup_deadline - time.monotonic()
                        if cleanup_remaining <= 0:
                            break
                        time.sleep(min(0.05, cleanup_remaining))
                    process_terminated = not abandon_execution(execution_id)
                    state = (
                        "执行线程已退出"
                        if process_terminated
                        else "执行线程未在清理宽限期内退出"
                    )
                    raise AgentTimeoutError(
                        f"子代理 {name} 执行超时（{effective_timeout:g}s）；"
                        f"存活期 {survival_seconds:g}s 内未完成；"
                        f"已自动请求取消，{state}",
                        process_terminated=process_terminated,
                        completion_future=(None if process_terminated else future),
                        partial_result=(continuation.partial(name)
                                        if continuation is not None and continuation.enabled else None),
                        continuation=continuation,
                    )
                if future.done():
                    result = future.result()
                    break
                stopped.wait(0.05 if remaining is None else min(0.05, remaining))
            if not isinstance(result, AgentRunResult):
                raise AgentRunError(f"子代理 {name} executor 必须返回 AgentRunResult")
            _event(
                event_callback,
                agent=name,
                status="completed",
                task_id=task_id,
                source=context.source,
                session_id=context.session_id,
                detail={"usage": result.usage, "model": result.model},
            )
            return result
        except BaseException as exc:
            if isinstance(exc, HOST_CONTROL_EXCEPTIONS):
                raise
            if (context.continuation is not None
                    and context.continuation.stop_reason == "tool_budget_exhausted"
                    and not isinstance(exc, (AgentCancelledError, AgentTimeoutError, AgentToolLimitError))):
                exc = AgentToolLimitError("工具额度已耗尽，收尾未完成",
                    partial_result=context.continuation.partial(name), continuation=context.continuation)
            if isinstance(exc, AgentCancelledError):
                status = "cancelled"
            elif isinstance(exc, AgentTimeoutError):
                status = "timed_out" if exc.process_terminated else "timed_out_running"
            elif isinstance(exc, AgentToolLimitError):
                status = "tool_limit"
            else:
                status = "failed"
            detail = execution_error_detail(exc, context)
            _event(
                event_callback,
                agent=name,
                status=status,
                task_id=task_id,
                source=context.source,
                session_id=context.session_id,
                detail=detail,
            )
            raise exc
        finally:
            if future.done():
                release_execution(execution_id)
