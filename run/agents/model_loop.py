"""Sub-agent model loop used by AgentRunner."""

from __future__ import annotations

import copy
import json
import time
import uuid
from concurrent.futures import wait as wait_for_futures
from typing import TYPE_CHECKING, Any

from events import RunEvent
from provider.factory import ProviderCongestionError, provider_request_slot
from provider.protocol.diagnostics import redact_diagnostic_text, safe_provider_message
from provider.protocol.enums import MessageRole, ResponseStatus
from provider.protocol.models import (
    KemoRequest, KemoResponse, MessageItem, ReasoningConfig,
    ToolCallItem, ToolDefinition, ToolResultItem, text_from_content,
)
from provider.token_usage import reported_token_fields
from agents._runtime.resources import effective_knowledge_scopes
from run.config import DEFAULT_AGENT_TIMEOUT_SECONDS, tool_argument_retry_limit
from run.extensions import (
    MediaInputHost, context_input_budget, replay_extensions, model_output_token_limit, resolve_reasoning_selection)
from run.agents.contracts import (
    AgentCancelledError, AgentInputError, AgentOutputError, AgentRunError, AgentRunResult, AgentToolRetryError,
    resolve_agent_provider_config, validate_json_schema)
from run.agents.card_stream import begin_model_attempt
from run.agents.continuation import response_items_for_next_request
from run.agents.loop_safepoints import drain_tool, wrap_request
from run.agents.model_failures import raise_provider_failure
from run.agents.model_output import STRUCTURED_OUTPUT_TOOL_NAME, guard_json_output, parse_final_text, validation_schemas
from run.agents.budgets import SegmentBudget, capture_budget, stopped_result, overridable, provider_attempt, validate_input_budget
from run.agents.controls import take_guidance
from run.agents.retry_policy import (
    _AgentRetryState, _agent_recovery_records, _agent_tool_failure_is_retryable, _record_agent_recovery,
)
from run.retry import HOST_CONTROL_EXCEPTIONS, AttemptToolDedup, view_from_error
from run.tools import (
    ConsecutiveIdenticalToolCallTracker, ConsecutiveToolFailureTracker, ShellInbox,
    ToolCancelledError, ToolExecutionCapacityError, ToolResultTooLargeError, execute_tool,
    partition_tool_call_batch,
    response_invalid_tool_arguments_error,
    system_prompt_with_tool_argument_repair, tool_argument_repair_hint, tool_call_signature,
    tool_result_payload, validate_tool_call_batch,
)
from run.conversation.batch_policy import batch_can_admit_independently

if TYPE_CHECKING:
    from run.agents.runner import AgentExecutionContext


_HEARTBEAT_INTERVAL_SECONDS = 600
_heartbeat_clock = time.monotonic


def _request_reasoning(reasoning_selection) -> ReasoningConfig | None:
    request_reasoning = None
    if reasoning_selection.enabled and reasoning_selection.capabilities is not None:
        declared = reasoning_selection.capabilities.reasoning
        return_mode = next(
            (mode for mode in ("content", "auto", "summary", "none") if mode in declared.returns),
            None,
        )
        context_mode = next((
            mode for mode in ("auto", "none", "current_turn", "all_turns")
            if mode in declared.contexts and (mode != "all_turns" or declared.persisted_state)
        ), None)
        if return_mode is not None and context_mode is not None:
            request_reasoning = ReasoningConfig.model_validate({
                "enabled": True, "effort": reasoning_selection.effort,
                "return": return_mode, "context": context_mode,
            })
    return request_reasoning


def _committed_tools(retry_state: _AgentRetryState, recovery_signatures_at_start: set[str],
                     tool_records: list[dict]) -> list[dict]:
    current_tool_ids = {
        str(record.get("id") or "") for record in tool_records if isinstance(record, dict)
    }
    return [
        *_agent_recovery_records(
            {
                signature: value
                for signature, value in retry_state.recovery.items()
                if signature in recovery_signatures_at_start
            },
            exclude_ids=current_tool_ids,
        ),
        *tool_records,
    ]


def run_model(
    agent_runner,
    context: AgentExecutionContext,
    input_data: dict[str, Any],
    *,
    retry_state: _AgentRetryState | None = None,
    attempt: int = 1,
    max_attempts: int = 1,
) -> AgentRunResult:
    run = _ModelAttempt(agent_runner, context, input_data, retry_state or _AgentRetryState(), attempt)
    with run.stream.store.wal_session():
        iteration = 0
        while True:
            iteration += 1
            response = run.exchange(iteration)
            try:
                calls = run.accept(response, iteration)
                if calls is None:
                    return run.finalize(iteration)
            except AgentOutputError as exc:
                if not run.repair_final_output(exc):
                    raise
                continue
            if calls:
                run.dispatch(calls, iteration)


class _ModelAttempt:
    """One provider attempt. Only the explicit retry ledger survives a new attempt."""

    def __init__(self, agent_runner, context: AgentExecutionContext, input_data: dict, retry_state: _AgentRetryState, attempt: int):
        self.agent_runner = agent_runner
        self.context = context
        self.input_data = input_data
        self.retry_state = retry_state
        self.attempt = attempt
        # Snapshots present before this attempt are the only records that should
        # be labelled as recovered. Current-attempt results are emitted via
        # ``tool_records`` and must retain statuses such as ``completed``.
        self.recovery_signatures_at_start = set(self.retry_state.recovery)
        self.definition = self.context.definition
        self.shell_inbox = ShellInbox(agent_runner.root, agent_runner.user, context.source,
                                      context.session_id, owner_task_id=context.task_id)
        self.runtime = resolve_agent_provider_config(
            self.agent_runner.config,
            self.definition,
            model_override=self.context.model_override,
        )
        continuation = context.continuation
        assert continuation is not None
        self.continuation = continuation
        self.stream = begin_model_attempt(self.context, self.runtime, self.input_data, self.retry_state)
        self.total_usage = copy.deepcopy(self.retry_state.usage)
        self.response_ids: list[str] = list(self.retry_state.response_ids)
        capture_budget(self.context)
        self.continuation.capture(self.total_usage, self.response_ids)
        self.provider = self.stream.metered_provider(self.agent_runner.provider_factory(self.runtime))
        self.reasoning_selection = resolve_reasoning_selection(
            self.agent_runner.config,
            self.runtime,
            self.provider,
            model=self.runtime["model"],
            cancel_event=self.context.cancel_event,
        )
        self.request_reasoning = _request_reasoning(self.reasoning_selection)
        self.stream.bind_reasoning(self.runtime, self.reasoning_selection)
        self.media_inputs = MediaInputHost(
            root=self.agent_runner.root, user=self.agent_runner.user,
            scope=("subagent", self.context.source, self.context.session_id, self.context.task_id, self.definition.name),
            state=self.retry_state.auxiliary, config=self.agent_runner.config,
            runtime_provider=self.runtime, provider=self.provider,
            session_id=self.context.session_id, known=[],
            user_text=json.dumps(self.input_data, ensure_ascii=False),
            cancel_event=self.context.cancel_event,
            input_limit=None,
        )
        self.system = (
            self.context.prompt_bundle.text
            + "\n\n[output_schema]\n"
            + json.dumps(self.definition.output_schema, ensure_ascii=False, sort_keys=True)
        )
        if self.context.structured_output_tool:
            self.system += (
                "\n\n[structured_output_transport]\n"
                f"必须调用 {STRUCTURED_OUTPUT_TOOL_NAME} 一次提交最终结果；"
                "工具参数必须符合 output_schema。不要把最终结果作为普通文本输出。"
            )
        self.tool_records: list[dict[str, object]] = []
        self.final_text = ""
        self.final_data: dict | None = None
        self.submitted_by_tool = False
        self.final_output_repairs = 0
        self.final_model = self.runtime["model"]
        self.parent_request_id: str | None = None
        tool_config = self.agent_runner.config.get("tools") or {}
        context.budget = context.budget or SegmentBudget(self.definition, None, self.definition.timeout)
        self.invalid_tool_arguments_retry_limit = tool_argument_retry_limit(self.agent_runner.config)
        self.tool_timeout = float(tool_config.get("timeout", 240))
        self.agent_timeout = (self.agent_runner.config.get("agent_runtime") or {}).get(
            "default_timeout", DEFAULT_AGENT_TIMEOUT_SECONDS
        )
        identical_call_limit = tool_config.get("consecutive_identical_call_limit", 3)
        if (isinstance(identical_call_limit, bool) or not isinstance(identical_call_limit, int)
                or identical_call_limit < 1):
            raise AgentRunError("tools.consecutive_identical_call_limit 必须是正整数")
        self.failure_limit = (agent_runner.config.get("history") or {}).get("consecutive_tool_fail_limit", 5)
        if isinstance(self.failure_limit, bool) or not isinstance(self.failure_limit, int) or self.failure_limit < 1:
            raise AgentRunError("history.consecutive_tool_fail_limit 必须是正整数")
        self.failures = ConsecutiveToolFailureTracker(self.failure_limit)
        self.identical_calls = ConsecutiveIdenticalToolCallTracker(identical_call_limit)
        self.seen_calls = AttemptToolDedup(self.retry_state.recovery)
        self.tool_argument_retry_count = 0
        self.shell_notices: list[tuple[tuple[str, ...], str]] = []
        self.provider_input_limit: int | None = None
        self.preventative_retry_at = 0.0
        self._pending_invalid_receipts: dict[str, dict[str, Any]] = {}

    def take_shell_notice(self) -> bool:
        before = len(self.shell_inbox.delivered)
        notice = self.shell_inbox.take(committed_jobs=self.stream.shell_jobs)
        if notice:
            job_ids = tuple(job_id for job_id in self.shell_inbox.delivered[before:]
                            if job_id not in self.stream.shell_jobs)
            self.shell_notices.append((job_ids, notice["content"]))
        return notice is not None

    def progress(self, status: str, **detail: object) -> None:
        if self.context.event_callback is not None:
            from run.agents.public_trace import public_tool_data
            # Never send raw arguments/results into event callbacks or logs.
            for key in ("arguments", "result"):
                if key in detail:
                    detail[key] = public_tool_data(detail[key])
            self.context.event_callback(RunEvent(type="subagent_progress", metadata={
                "phase": "subagent", "agent": self.definition.name,
                "task_id": self.context.task_id, "source": self.context.source,
                "session_id": self.context.session_id, "status": status,
                "budget": self.context.budget.snapshot(), "usage": self.total_usage, **detail,
            }))

    def check_boundary(self):
        if self.context.cancel_event.is_set():
            raise AgentCancelledError(f"子代理 {self.definition.name} 已取消")
        if not self.context.managed or self.context.event_callback is None:
            return
        now = _heartbeat_clock()
        last = self.retry_state.heartbeat_at
        if now - (self.context.budget.started if last is None else last) < _HEARTBEAT_INTERVAL_SECONDS:
            return
        self.retry_state.heartbeat_at = now
        self.retry_state.heartbeat_seq += 1
        self.progress("running", heartbeat=True, heartbeat_seq=self.retry_state.heartbeat_seq,
                      elapsed_seconds=round(now - self.context.budget.started, 3),
                      usage={"input_tokens": int(self.total_usage.get("prompt_tokens") or 0),
                             "output_tokens": int(self.total_usage.get("completion_tokens") or 0),
                             "total_tokens": int(self.total_usage.get("total_tokens") or 0)},
                      tool_calls_used=self.context.budget.used, recent_cards=self.stream.heartbeat_cards())

    def exchange(self, iteration: int) -> KemoResponse:
        from run.conversation import is_context_length_exceeded, response_terminal_error

        self.check_boundary()
        if overridable(self.definition) and (announcement := self.context.budget.announce()):
            message, first = announcement
            self.stream.control("budget", message, first=first)
        take_guidance(self.context, self.stream)
        capture_budget(self.context)
        if self.context.budget.limit and self.context.budget.used >= self.context.budget.limit and self.shell_inbox.pending():
            if not self.shell_inbox.wait(self.context.cancel_event,
                    wrap_up=self.continuation.wrap_up):
                raise AgentCancelledError(f"子代理 {self.definition.name} 已取消")
        self.take_shell_notice()
        tail = [MessageItem.text(MessageRole.USER, text) for _, text in self.shell_notices]
        if notice := self.failures.notice():
            tail.append(MessageItem.text(MessageRole.USER, f"[tool_availability]\n{notice}\n[/tool_availability]"))
        self.media_inputs.refresh_items(tail)
        tool_schemas = ([] if self.context.json_output_guard is not None or self.final_output_repairs else
                        self.context.tool_registry.schemas(exclude=self.failures.unavailable))
        tool_definitions = self.agent_runner._tool_definitions(tool_schemas)
        if self.context.structured_output_tool:
            if any(tool.name == STRUCTURED_OUTPUT_TOOL_NAME for tool in tool_definitions):
                raise AgentRunError(
                    f"子代理工具名与内部结构化输出工具冲突："
                    f"{STRUCTURED_OUTPUT_TOOL_NAME}"
                )
            tool_definitions.append(
                ToolDefinition(
                    name=STRUCTURED_OUTPUT_TOOL_NAME,
                    description="提交符合输出 Schema 的最终结构化结果。",
                    parameters=self.definition.output_schema,
                    # Open objects use non-strict transport; local schema validation still applies.
                    strict=self.definition.output_schema.get("additionalProperties") is not True,
                )
            )
        tool_definitions, request_max_tokens = wrap_request(self.context, tail, tool_definitions)
        configured_limit = int((self.agent_runner.config.get("agents") or {}).get("token_limit", 1000000))
        request_max_tokens = model_output_token_limit(
            self.reasoning_selection.capabilities,
            configured=request_max_tokens if request_max_tokens is not None else self.runtime.get("max_tokens"),
        )
        reservation = int((self.agent_runner.config.get("agents") or {}).get("output_reserve", 10000))
        if request_max_tokens is not None:
            reservation = min(reservation, request_max_tokens)
        capacity = context_input_budget(
            configured_limit, self.reasoning_selection.capabilities, output_reserve=reservation)
        request_input_limit = min(capacity["effective_token_limit"],
                                  self.context.input_token_limit or capacity["effective_token_limit"])
        if self.provider_input_limit is not None:
            request_input_limit = min(request_input_limit, self.provider_input_limit)
        invalid_tool_arguments_retries = 0
        repair_error = None
        advertised_schemas = {tool.name: tool.parameters for tool in tool_definitions}
        for tool_name, definition in self.context.tool_registry.tools.items():
            if not getattr(definition, "advertised", True):
                advertised_schemas.setdefault(definition.name, definition.input_schema)
        overflow_attempts = 0
        overflow_wire = None

        def recover_overflow(error, measured):
            nonlocal overflow_attempts, overflow_wire, request_input_limit
            if (overflow_attempts >= 3 or self.context.cancel_event.is_set()
                    or not is_context_length_exceeded(error)):
                return False
            overflow_attempts += 1
            overflow_wire = measured
            request_input_limit = max(1, min(request_input_limit - 1, int(measured * .7)))
            self.provider_input_limit = request_input_limit
            return True

        while True:
            if invalid_tool_arguments_retries or overflow_attempts:
                self.check_boundary()
            request_id = f"req_{uuid.uuid4().hex}"
            request_system = (
                system_prompt_with_tool_argument_repair(
                    self.system,
                    error=repair_error,
                    retry_number=invalid_tool_arguments_retries,
                    schemas=advertised_schemas,
                )
                if repair_error is not None
                else self.system
            )
            prepared = validate_input_budget(
                self.context, request_system, tool_definitions, tail, provider=self.provider,
                runtime=self.runtime, capabilities=self.reasoning_selection.capabilities, reasoning=self.request_reasoning,
                configured_limit=configured_limit, input_limit=request_input_limit,
                usage=self.total_usage, retry_state=self.retry_state, force_compact=overflow_wire is not None,
                skip_preventative=time.monotonic() < self.preventative_retry_at,
            )
            if prepared.compaction is not None or prepared.compaction_error is not None:
                self.preventative_retry_at = time.monotonic() + 60
            overflow_wire = None
            items = list(prepared.items)
            self.media_inputs.input_limit = request_input_limit
            self.media_inputs.validate_items(items, request_system, tool_definitions)
            output_limit = model_output_token_limit(
                self.reasoning_selection.capabilities, configured=request_max_tokens,
                input_tokens=prepared.wire_tokens,
            )
            try:
                self.progress("model_request", iteration=iteration)
                with provider_request_slot(
                    self.agent_runner.config,
                    cancel_event=self.context.cancel_event,
                ):
                    if self.context.cancel_event.is_set():
                        raise AgentCancelledError(f"子代理 {self.definition.name} 已取消")
                    response = provider_attempt(self.context, self.total_usage, self.retry_state, self.provider,
                        KemoRequest.create(
                            request_id=request_id,
                            parent_request_id=self.parent_request_id,
                            attempt=self.attempt + invalid_tool_arguments_retries,
                            model=self.runtime["model"],
                            stream=False,
                            system_prompt=request_system,
                            input=items,
                            tools=tool_definitions,
                            generation={"max_output_tokens": output_limit},
                            reasoning=self.request_reasoning,
                            extensions=replay_extensions(self.reasoning_selection.capabilities) if self.request_reasoning else {},
                            provider_options={},
                            metadata={
                                "capability": "conversation",
                                "user": self.agent_runner.user,
                                "source": "subagent",
                                "agent": self.definition.name,
                                "task_id": self.context.task_id,
                                "iteration": iteration,
                                "tool_argument_retry": (
                                    invalid_tool_arguments_retries
                                ),
                                "retry_attempt": self.attempt,
                            },
                        )
                    )
            except ProviderCongestionError as exc:
                if self.context.cancel_event.is_set():
                    raise AgentCancelledError(
                        f"子代理 {self.definition.name} 已取消"
                    ) from exc
                raise
            except Exception as error:
                if not recover_overflow(error, prepared.wire_tokens):
                    raise
                self.parent_request_id = self.parent_request_id or request_id
                if failed_usage := getattr(error, "failed_usage", None):
                    self.agent_runner._merge_usage(self.total_usage, {"provider_request_count": 1, **failed_usage})
                    self.retry_state.usage = copy.deepcopy(self.total_usage)
                    with self.continuation.lock:
                        self.continuation.payload["usage"] = copy.deepcopy(self.total_usage)
                continue
            if not isinstance(response, KemoResponse):
                raise AgentRunError("Provider create() 必须返回 KemoResponse")
            self.response_ids.append(response.id)
            self.retry_state.response_ids = list(self.response_ids)
            self.parent_request_id = self.parent_request_id or request_id
            self.agent_runner._merge_usage(self.total_usage, self.agent_runner._usage_dict(response.usage))
            self.retry_state.usage = copy.deepcopy(self.total_usage)
            self.final_model = response.model or self.runtime["model"]
            with self.continuation.lock:
                self.continuation.payload["usage"] = copy.deepcopy(self.total_usage)
                self.continuation.payload["model"] = self.final_model
                self.continuation.payload["response_ids"] = list(self.response_ids)[-160:]
            if response.status not in {ResponseStatus.COMPLETED, ResponseStatus.REQUIRES_ACTION}:
                if recover_overflow(response_terminal_error(response), prepared.wire_tokens):
                    continue
            elif (type(actual_input := response.usage.input_tokens) is int
                  and "input_tokens" in reported_token_fields(response.usage)):
                self.stream.store.observe_usage(
                    prepared.snapshot, request_id=request_id, estimated=prepared.estimated_tokens,
                    actual=actual_input, items=prepared.items,
                )
            if (self.context.json_output_guard is not None
                    and response.status in {ResponseStatus.COMPLETED, ResponseStatus.REQUIRES_ACTION}):
                self.final_data = guard_json_output(response, self.context)
            calls = [
                item for item in response.output
                if isinstance(item, ToolCallItem)
            ]
            provider_error = response_invalid_tool_arguments_error(response)
            valid_calls, invalid_calls, invalid = partition_tool_call_batch(
                calls, advertised_schemas,
                registry_tools=self.context.tool_registry.tools,
            )
            response_level_error = (
                provider_error is not None
                and response.status in {ResponseStatus.INCOMPLETE, ResponseStatus.FAILED}
            )
            has_invalid = bool(invalid_calls or provider_error)
            partial_admission = (
                bool(valid_calls)
                and bool(invalid_calls)
                and not response_level_error
                and invalid_tool_arguments_retries < self.invalid_tool_arguments_retry_limit
                and batch_can_admit_independently(
                    calls, self.context.tool_registry.tools,
                )
            )
            if partial_admission:
                diagnostics = (invalid or {}).get("invalid_tool_calls") or []
                receipts: dict[str, dict[str, Any]] = {}
                for index, call in enumerate(invalid_calls):
                    diag = diagnostics[index] if index < len(diagnostics) else None
                    call_hint = tool_argument_repair_hint(
                        {"incomplete_details": {"invalid_tool_calls": [diag]}}
                        if diag else (invalid or {}),
                        advertised_schemas,
                    )
                    message = (
                        "该调用参数未通过校验，未执行；同批其他独立合法调用已照常执行。"
                        "请按当前工具 Schema 修正该调用参数后重新提出。"
                    )
                    if call_hint:
                        message = f"{message} {call_hint}"
                    receipts[call.call_id] = {
                        "ok": False,
                        "execution": {"executed": False},
                        "error": {
                            "code": "invalid_tool_arguments",
                            "message": message,
                        },
                    }
                self._pending_invalid_receipts = receipts
                self.tool_argument_retry_count += 1
                break
            invalid_error = provider_error or invalid if has_invalid else None
            if invalid_error is None:
                break
            if self.continuation.wrap_injected:
                raise AgentOutputError("超时收尾输出无效，不自动重跑任务")
            if self.context.json_output_guard is not None:
                raise AgentOutputError("结构化提交格式无效", stage="schema")
            if invalid_tool_arguments_retries >= self.invalid_tool_arguments_retry_limit:
                raise AgentRunError(
                    f"{invalid_error['message']}；已重试 "
                    f"{invalid_tool_arguments_retries}/"
                    f"{self.invalid_tool_arguments_retry_limit} 次，失败批次未执行。"
                    + tool_argument_repair_hint(invalid_error, advertised_schemas)
                )
            invalid_tool_arguments_retries += 1
            self.tool_argument_retry_count += 1
            repair_error = invalid_error
        if response.status not in {ResponseStatus.COMPLETED, ResponseStatus.REQUIRES_ACTION}:
            raise_provider_failure(response, self.continuation, self.definition.name, self.final_model)
        return response

    def accept(self, response: KemoResponse, iteration: int) -> list[ToolCallItem] | None:
        """None is final; an empty batch requests another turn for pending notices."""
        normalized_output = response_items_for_next_request(response.output)
        self.stream.response(normalized_output, self.shell_notices)
        self.shell_notices.clear()
        self.media_inputs.acknowledge()
        self.shell_inbox.acknowledge()
        returned = {item.call_id for item in normalized_output if isinstance(item, ToolResultItem)}
        calls = [item for item in normalized_output
                 if isinstance(item, ToolCallItem) and item.call_id not in returned]
        if self.final_output_repairs and any(
            call.name != STRUCTURED_OUTPUT_TOOL_NAME for call in calls
        ):
            raise AgentOutputError("最终输出纠错不接受业务工具调用", stage="schema")
        messages = [item for item in normalized_output if isinstance(item, MessageItem)]
        public_text = "".join(text_from_content(item.content) for item in messages)
        fragment = ({"status": "partial", "summary": public_text[:6000],
                     "verification": ["阶段性公开正文，尚未通过最终输出校验。"]}
                    if public_text and calls else None)
        self.continuation.capture(self.total_usage, self.response_ids, conclusion=fragment)
        structured_calls = [call for call in calls if call.name == STRUCTURED_OUTPUT_TOOL_NAME]
        if (not calls or (len(calls) == 1 and len(structured_calls) == 1)) and not self.continuation.wrap_up.is_set():
            if not self.shell_inbox.wait(self.context.cancel_event,
                                    wrap_up=self.continuation.wrap_up):
                raise AgentCancelledError(f"子代理 {self.definition.name} 已取消")
            if self.take_shell_notice():
                # A proposed structured submission is not final while results
                # remain to be processed. Pair it before making another request.
                for proposed in structured_calls:
                    self.stream.result(proposed.call_id,
                                  {"ok": False, "reason": "请先处理后台 Shell 结束通知"}, "not_executed")
                return []
        if structured_calls:
            raw_structured = json.dumps(
                structured_calls[0].arguments,
                ensure_ascii=False,
                sort_keys=True,
            )
            if len(structured_calls) != 1 or len(calls) != 1:
                raise AgentOutputError(
                    "子代理结构化输出必须且只能调用一次提交工具",
                    raw_text=raw_structured,
                )
            try:
                validate_json_schema(
                    structured_calls[0].arguments,
                    self.definition.output_schema,
                )
            except AgentInputError as exc:
                raise AgentOutputError(
                    str(exc),
                    raw_text=raw_structured,
                ) from exc
            self.submitted_by_tool = True
            self.final_data = dict(structured_calls[0].arguments)
            self.final_text = raw_structured
            self.stream.result(structured_calls[0].call_id, {"ok": True}, "completed")
            self.retry_state.progress = True
            self.tool_records.append(
                {
                    "id": structured_calls[0].call_id,
                    "name": STRUCTURED_OUTPUT_TOOL_NAME,
                    "arguments": structured_calls[0].arguments,
                    "status": "structured_output",
                    "iteration": iteration,
                }
            )
            return None
        if not calls:
            self.final_text = public_text
            return None
        return calls

    def repair_final_output(self, error: AgentOutputError) -> bool:
        """Give one final-only correction turn for a parseable response boundary."""
        if (self.final_output_repairs or self.definition.name == "history_summary"
                or self.context.cancel_event.is_set()
                or self.continuation.wrap_injected or self.context.json_output_guard is not None
                or error.stage not in {"json_parse", "schema"}):
            return False
        self.final_output_repairs = 1
        self.stream.message(MessageItem.text(
            MessageRole.USER,
            "[框架最终输出纠错] 上一轮最终输出未通过 JSON 或 Schema 校验。"
            "请仅使用已有信息重新提交最终结果，不要调用业务工具或重复执行操作。"
            f"校验错误：{redact_diagnostic_text(str(error))[:1000]}",
        ), "guidance")
        self.progress("repairing_final_output", iteration=self.final_output_repairs)
        return True

    def dispatch(self, calls: list[ToolCallItem], iteration: int) -> None:
        self.retry_state.progress = True
        retryable_tool_failure: AgentToolRetryError | None = None
        pending_invalid = self._pending_invalid_receipts
        self._pending_invalid_receipts = {}
        for call in calls:
            if self.context.cancel_event.is_set():
                raise AgentCancelledError(f"子代理 {self.definition.name} 已取消")
            if self.continuation.wrap_up.is_set():
                break
            if call.call_id in pending_invalid:
                payload = pending_invalid.pop(call.call_id)
                self.tool_records.append({
                    "id": call.call_id,
                    "name": call.name,
                    "arguments": call.arguments,
                    "status": "invalid_arguments",
                    "duplicate": False,
                    "result": payload,
                    "iteration": iteration,
                    "consecutive_identical_calls": 0,
                })
                self.stream.result(call.call_id, payload, "invalid_arguments", duration_ms=0)
                self.progress(
                    "tool_finished", iteration=iteration, tool_name=call.name,
                    tool_call_id=call.call_id, tool_status="invalid_arguments",
                    arguments=call.arguments, result=payload, elapsed_ms=0,
                    summary="参数校验失败",
                )
                continue

            tool_started = time.monotonic()
            if not self.context.budget.consume(self.context, call):
                self.stream.settle_unstarted()
                capture_budget(self.context)
                self.continuation.capture(self.total_usage, self.response_ids)
                break
            signature = tool_call_signature(call.name, call.arguments)
            definition = self.context.tool_registry.get(call.name)
            duplicate = False
            identical_call_count = self.identical_calls.count if signature == self.identical_calls.signature else 0
            dedup_result = (None if self.failures.is_unavailable(call.name)
                            else self.seen_calls.check(
                                call.name, call.arguments, self.identical_calls,
                                definition=definition,
                            ))
            if self.stream.unknown_legacy_call(call):
                payload = {"ok": False, "error": {
                    "code": "legacy_execution_unknown",
                    "message": "该调用在旧续跑快照中的结果未知，未重复执行；请先核对实际状态。",
                }}
                status, duplicate = "duplicate_blocked", True
            elif dedup_result is not None:
                payload, status, duplicate, identical_call_count = dedup_result
            elif self.failures.is_unavailable(call.name):
                payload = {
                    "ok": False,
                    "error": {
                        "message": (
                            f"工具 {call.name} 已连续失败 {self.failure_limit} 次，"
                            "本轮暂时不可用；请更换工具或调整方案"
                        ),
                        "exception_type": "ToolTemporarilyUnavailable",
                        "consecutive_failures": self.failure_limit,
                        "temporarily_unavailable": True,
                    },
                }
                status = "temporarily_unavailable"
            else:
                payload, status, identical_call_count = self.execute(
                    call, iteration, tool_started, identical_call_count, definition=definition,
                )
            self.tool_records.append(
                {
                    "id": call.call_id,
                    "name": call.name,
                    "arguments": call.arguments,
                    "status": status,
                    "duplicate": duplicate,
                    "result": payload,
                    "iteration": iteration,
                    "consecutive_identical_calls": identical_call_count,
                }
            )
            duration_ms = round((time.monotonic() - tool_started) * 1000)
            self.stream.result(call.call_id, payload, status, duration_ms=duration_ms)
            self.progress("tool_finished", iteration=iteration, tool_name=call.name,
                          tool_call_id=call.call_id, tool_status=status,
                          arguments=call.arguments, result=payload, elapsed_ms=duration_ms,
                          summary="执行成功" if payload.get("ok") else "执行失败")
            _record_agent_recovery(
                self.retry_state, call, payload, iteration=iteration, definition=definition,
            )
            capture_budget(self.context)
            self.continuation.capture(self.total_usage, self.response_ids)
            if (
                (
                    self.context.retry_ledger is None
                    or self.context.retry_ledger.would_allow_retry(self.retry_state.progress)
                )
                and retryable_tool_failure is None
                and _agent_tool_failure_is_retryable(payload, status)
            ):
                error = payload.get("error")
                if not isinstance(error, dict):
                    error = {}
                failure = view_from_error(error)
                retryable_tool_failure = AgentToolRetryError(
                    call.name,
                    status_code=failure.status_code,
                    retry_after_ms=failure.retry_after_ms,
                )
        if self.continuation.wrap_up.is_set():
            self.stream.settle_unstarted()
        if retryable_tool_failure is not None:
            raise retryable_tool_failure

    def execute(self, call: ToolCallItem, iteration: int, tool_started: float, identical_call_count: int,
                *, definition: Any = None):
        capacity_limited = execution_attempted = False
        exec_id = self.stream.execution_id(call.call_id)
        self.stream.start_tool(call)
        try:
            self.provider.tool_started(call, execution_id=exec_id)
            tool = definition if definition is not None else self.context.tool_registry.get(call.name)
            self.progress("tool_running", iteration=iteration, tool_name=call.name,
                          tool_call_id=call.call_id, arguments=call.arguments,
                          tool_count=len(self.tool_records) + 1)
            execution_attempted = True
            value = execute_tool(
                tool,
                call.arguments,
                context={
                    "root": str(self.agent_runner.root),
                    "user": self.agent_runner.user,
                    "source": self.context.source,
                    "session_id": self.context.session_id,
                    "caller": "subagent",
                    "agent": self.definition.name,
                    "task_id": self.context.task_id,
                    "root_execution_id": self.stream.usage_scope.root, "parent_task_id": self.stream.usage_scope.parent, "integration_id": self.stream.usage_scope.turn,
                    "shell_ownership": {
                        **self.shell_inbox.ownership(), "tool_call_id": call.call_id,
                        "original_call": {"name": call.name,
                                          "arguments": copy.deepcopy(call.arguments)},
                    },
                    **({"tool_records": self.tool_records[-1:]} if call.name == "store_manage" else {}),
                    "agent_trigger": self.input_data.get("trigger"),
                    **({"conversion_sources": self.input_data.get("conversion_sources")}
                       if self.definition.name == "memory_temporary_important" else {}),
                    "tool_timeout": self.tool_timeout,
                    "agent_timeout": self.agent_timeout,
                    "knowledge_scopes": list(effective_knowledge_scopes(self.definition, self.agent_runner.config)),
                    "uploaded_files": list(self.media_inputs.known),
                    **({
                        "usage_scope": self.stream.usage_scope.for_tool(call.name, call.call_id, execution_id=exec_id),
                        "user_text": self.media_inputs.user_text,
                        "tool_records": copy.deepcopy(self.tool_records),
                    } if call.name == "multimodal" or tool.plugin == "multimodal" else {}),
                },
                timeout=self.tool_timeout,
                cancel_event=self.context.cancel_event,
            )
            if call.name == "attach_media":
                value = self.media_inputs.accept(
                    tool, call.arguments, value,
                    call_id=call.call_id, tool_records=self.tool_records,
                )
            payload = tool_result_payload(
                call.name, value, root=self.agent_runner.root,
                user=self.agent_runner.user, session_id=self.context.session_id,
                definition=tool,
            )
            status = "completed" if payload["ok"] is True else "failed"
        except ToolCancelledError as exc:
            payload = exc.result_payload()
            elapsed = round((time.monotonic() - tool_started) * 1000)
            future = exc.completion_future
            if future is not None and not future.done():
                self.stream.result(call.call_id, payload, "cancelling", duration_ms=elapsed)
                # Keep the child executor live until its host tool has exited.
                wait_for_futures((future,))
            live = exc.still_running and future is None
            payload["error"]["still_running"] = live
            status = "stop_exit_unconfirmed" if live else "cancelled"
            self.stream.result(call.call_id, payload, status, duration_ms=elapsed)
            self.progress("tool_finished", iteration=iteration, tool_name=call.name,
                          tool_call_id=call.call_id, tool_status=status,
                          arguments=call.arguments, result=payload, elapsed_ms=elapsed)
            raise AgentCancelledError(
                f"子代理 {self.definition.name} 已取消工具调用", process_terminated=not live,
            ) from exc
        except ToolResultTooLargeError as exc:
            payload = {"ok": False, "error": exc.error_payload()}
            status = "result_too_large"
        except HOST_CONTROL_EXCEPTIONS:
            raise
        except Exception as exc:
            capacity_limited = isinstance(exc, ToolExecutionCapacityError)
            tool_error: dict[str, object] = {
                "message": safe_provider_message(
                    str(exc),
                    "工具调用失败",
                ),
                "exception_type": str(
                    getattr(exc, "remote_exception_type", "")
                    or type(exc).__name__
                ),
            }
            for field in ("category", "retry_after_ms", "still_running"):
                value = getattr(exc, field, None)
                if isinstance(value, (bool, int, float)):
                    tool_error[field] = value
                elif isinstance(value, str) and value.strip():
                    tool_error[field] = value.strip()[:160]
            retryable = getattr(exc, "retryable", None)
            if isinstance(retryable, bool) and getattr(exc, "retryable_declared", True):
                tool_error["retryable"] = retryable
            payload = {
                "ok": False,
                "error": tool_error,
            }
            if bool(getattr(exc, "still_running", False)):
                self.failures.unavailable.add(call.name)
                status = "timed_out_running"
            else:
                status = "failed"
            recovered = drain_tool(
                exc, tool_name=call.name, arguments=call.arguments,
                root=self.agent_runner.root, user=self.agent_runner.user,
            )
            if recovered is not None:
                payload, status = recovered
        finally:
            if execution_attempted and not capacity_limited:
                identical_call_count = self.identical_calls.record(call.name, call.arguments)
        self.seen_calls.remember(call.name, call.arguments, payload, iteration)
        failure_count = (
            self.failures.record_capacity_limited(call.name)
            if capacity_limited
            else self.failures.record_result(call.name, payload, oversized=status == "result_too_large")
        )
        if failure_count >= self.failure_limit:
            payload["error"].update(
                {
                    "consecutive_failures": failure_count,
                    "temporarily_unavailable": True,
                    "instruction": "请更换工具或调整方案，不要继续重试该工具",
                }
            )
        return payload, status, identical_call_count

    def finalize(self, iteration: int) -> AgentRunResult:
        self.progress("validating", iteration=iteration)
        data = self.final_data if self.final_data is not None else parse_final_text(
            self.final_text, self.definition.output_schema,
            managed_worker=(self.context.managed and self.definition.name == "general_worker"
                            and not self.context.structured_output_tool),
        )
        stopped_result(self.context, self.total_usage, self.response_ids, conclusion=data)
        committed_tool_records = _committed_tools(self.retry_state, self.recovery_signatures_at_start, self.tool_records)
        return AgentRunResult(
            agent=self.definition.name,
            data=data,
            raw_text=self.final_text,
            usage=self.total_usage,
            model=self.final_model,
            metadata={
                "model_profile": self.definition.model_profile,
                "budget": self.context.budget.snapshot(),
                "execution": self.definition.execution,
                "write_policy": self.definition.write_policy,
                "source": self.definition.source,
                "task_id": self.context.task_id,
                "prompt": self.context.prompt_bundle.diagnostics,
                "tool_calls": committed_tool_records,
                "media_inputs": self.media_inputs.queue.snapshot(),
                "response_ids": self.response_ids,
                "tool_argument_retries": self.tool_argument_retry_count,
                "structured_output_transport": (
                    "tool" if self.submitted_by_tool else "text"
                ),
            },
        )
