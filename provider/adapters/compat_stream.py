from __future__ import annotations

import copy
from collections.abc import Iterable, Iterator
from typing import Any

from events import RunEvent
from provider.adapters.compat_fields import (
    _chat_usage_from_raw,
    _id,
    _protocol_annotations,
    _protocol_logprobs,
    _protocol_usage_from_chat,
    _unique_id,
)
from provider.adapters.compat_response import _chat_incomplete_details
from provider.adapters.context_fidelity import FEATURE, turn_metadata
from provider.chat_compat import CHAT_RAW_STATE_KEY
from provider.protocol.diagnostics import (
    sanitize_provider_diagnostic,
    tool_arguments_diagnostic,
)
from provider.protocol.enums import (
    ErrorCode,
    MessagePhase,
    MessageRole,
    ResponseStatus,
    StreamEventType,
)
from provider.protocol.models import (
    KemoRequest,
    KemoResponse,
    MessageItem,
    ModelCapabilities,
    ReasoningItem,
    TextContent,
    ToolCallItem,
    Usage,
    validate_structured_output_text,
)
from provider.protocol.streaming import (
    MessageItemStart,
    ProviderStreamEvent,
    ReasoningItemStart,
    ToolCallItemStart,
)
from provider.protocol.validation import validate_request_against_capabilities
from provider.token_usage import complete_usage


def chat_stream_to_protocol(
    events: Iterable[RunEvent],
    request: KemoRequest,
    *,
    capabilities: ModelCapabilities | None = None,
    native_scope: str | None = None,
) -> Iterator[ProviderStreamEvent]:
    if capabilities is not None:
        validate_request_against_capabilities(request, capabilities)
    response_id = _id("resp")
    sequence = 0
    yield ProviderStreamEvent(
        type=StreamEventType.RESPONSE_CREATED,
        sequence=sequence,
        previous_sequence=None,
        request_id=request.request_id,
        response_id=response_id,
    )
    sequence += 1
    reasoning_id = _id("rs")
    message_id = _id("msg")
    reasoning_parts: list[str] = []
    text_parts: list[str] = []
    refusal_parts: list[str] = []
    stream_annotations: list[dict[str, Any]] = []
    stream_logprobs: dict[str, Any] | None = None
    stream_system_fingerprint: str | None = None
    stream_service_tier: str | None = None
    reasoning_synthetic = False
    reasoning_empty = False
    chat_reasoning_state: dict[str, Any] | None = None
    calls: list[ToolCallItem] = []
    native_ids: dict[str, str] = {}
    call_ids: set[str] = set()
    invalid_calls: list[ToolCallItem] = []
    invalid_call_diagnostics: dict[str, dict[str, Any]] = {}
    usage = Usage()
    reasoning_added = False
    message_added = False
    message_phase = None

    def current_message_phase():
        # Chat does not announce whether a later frame will contain tools.
        # Leave the optional phase unspecified in that case; do not buffer
        # text or retroactively change the phase already sent to the client.
        if message_added:
            return message_phase
        if calls:
            return MessagePhase.COMMENTARY
        if request.tools and request.tool_choice.mode != "none":
            return None
        return MessagePhase.FINAL_ANSWER

    finish_reason = ""
    deepseek = False
    reasoning_required_for_tools = False
    for event in events:
        if event.type == "reasoning_delta":
            reasoning_synthetic = reasoning_synthetic or bool(
                event.metadata.get("synthetic")
            )
            if event.metadata.get("synthetic"):
                continue
            if not reasoning_added:
                yield ProviderStreamEvent(
                    type=StreamEventType.OUTPUT_ITEM_ADDED,
                    sequence=sequence,
            previous_sequence=None if sequence == 0 else sequence - 1,
                    request_id=request.request_id,
                    response_id=response_id,
                    item_id=reasoning_id,
                    item=ReasoningItemStart(id=reasoning_id),
                )
                sequence += 1
                reasoning_added = True
            reasoning_parts.append(event.content)
            yield ProviderStreamEvent(
                type=StreamEventType.REASONING_CONTENT_DELTA,
                sequence=sequence,
            previous_sequence=None if sequence == 0 else sequence - 1,
                request_id=request.request_id,
                response_id=response_id,
                item_id=reasoning_id,
                delta=event.content,
            )
            sequence += 1
        elif event.type == "text_delta":
            if not message_added:
                message_phase = current_message_phase()
                yield ProviderStreamEvent(
                    type=StreamEventType.OUTPUT_ITEM_ADDED,
                    sequence=sequence,
            previous_sequence=None if sequence == 0 else sequence - 1,
                    request_id=request.request_id,
                    response_id=response_id,
                    item_id=message_id,
                    item=MessageItemStart(
                        id=message_id,
                        phase=message_phase,
                    ),
                )
                sequence += 1
                message_added = True
            text_parts.append(event.content)
            yield ProviderStreamEvent(
                type=StreamEventType.OUTPUT_TEXT_DELTA,
                sequence=sequence,
            previous_sequence=None if sequence == 0 else sequence - 1,
                request_id=request.request_id,
                response_id=response_id,
                item_id=message_id,
                content_index=0,
                delta=event.content,
            )
            sequence += 1
        elif event.type == "tool_call_start":
            legacy_raw_arguments = str(
                event.metadata.get("raw_arguments") or ""
            ) or None
            item = ToolCallItem(
                id=_id("call"),
                call_id=_unique_id(event.tool_call_id, "callid", call_ids),
                name=event.tool_name,
                arguments=event.arguments or {},
                arguments_raw=legacy_raw_arguments,
                parse_error=(
                    copy.deepcopy(event.metadata.get("parse_error"))
                    if isinstance(event.metadata.get("parse_error"), dict)
                    else None
                ),
            )
            yield ProviderStreamEvent(
                type=StreamEventType.OUTPUT_ITEM_ADDED,
                sequence=sequence,
                previous_sequence=None if sequence == 0 else sequence - 1,
                    request_id=request.request_id,
                    response_id=response_id,
                    item_id=item.id,
                    item=ToolCallItemStart(
                    id=item.id,
                    call_id=item.call_id,
                    name=item.name,
                ),
            )
            sequence += 1
            calls.append(item)
            if native_scope is not None:
                native_ids[item.call_id] = str(event.internal.get("native_chat_tool_id") or "")
            if item.parse_error is not None:
                invalid_calls.append(item)
                invalid_call_diagnostics[item.call_id] = tool_arguments_diagnostic(
                    legacy_raw_arguments,
                    diagnostic=event.metadata.get("arguments_diagnostic"),
                )
        elif event.type == "usage":
            raw = event.usage or {}
            usage = _protocol_usage_from_chat(_chat_usage_from_raw(dict(raw)))
        elif event.type == "error":
            raw_error = event.error or {}
            safe_error = sanitize_provider_diagnostic(raw_error)
            if not isinstance(safe_error, dict):
                safe_error = {}
            from provider.protocol.models import UnifiedError

            yield ProviderStreamEvent.model_validate({
                      'type': StreamEventType.ERROR,
                      'sequence': sequence,
                      'previous_sequence': None if sequence == 0 else sequence - 1,
                      'request_id': request.request_id,
                      'response_id': response_id,
                      'error': UnifiedError(
                    type=str(safe_error.get("exception_type") or "provider_error"),
                    code=ErrorCode.PROVIDER_UNAVAILABLE,
                    message=str(safe_error.get("message") or "Provider stream failed"),
                    details=safe_error,
                ),
                  })
            return
        elif event.type == "done":
            reasoning_empty = event.internal.get("native_chat_reasoning_empty") is True
            state_candidate = event.internal.get(CHAT_RAW_STATE_KEY)
            if isinstance(state_candidate, dict):
                chat_reasoning_state = state_candidate
            finish_reason = str(event.metadata.get("finish_reason") or finish_reason)
            deepseek = deepseek or event.metadata.get("chat_adapter_vendor") == "deepseek"
            reasoning_required_for_tools = (
                reasoning_required_for_tools
                or bool(event.metadata.get("reasoning_required_for_tools"))
            )
            refusal = event.metadata.get("refusal")
            if refusal:
                refusal_parts.append(str(refusal))
            raw_annotations = event.metadata.get("annotations")
            if isinstance(raw_annotations, list):
                stream_annotations.extend(
                    item for item in raw_annotations if isinstance(item, dict)
                )
            if isinstance(event.metadata.get("logprobs"), dict):
                stream_logprobs = event.metadata["logprobs"]
            if event.metadata.get("system_fingerprint") is not None:
                stream_system_fingerprint = str(event.metadata["system_fingerprint"])
            if event.metadata.get("service_tier") is not None:
                stream_service_tier = str(event.metadata["service_tier"])
    output: list[Any] = []
    if reasoning_parts or chat_reasoning_state:
        output.append(ReasoningItem.model_validate({
            "id": reasoning_id, "content": "".join(reasoning_parts),
            "provider_state": chat_reasoning_state,
        }))
    stream_refusal = "".join(refusal_parts) or None
    if stream_refusal:
        if not message_added:
            message_phase = current_message_phase()
            yield ProviderStreamEvent(
                type=StreamEventType.OUTPUT_ITEM_ADDED,
                sequence=sequence, previous_sequence=sequence - 1,
                request_id=request.request_id, response_id=response_id,
                item_id=message_id,
                item=MessageItemStart(id=message_id, phase=message_phase),
            )
            sequence += 1
            message_added = True
        yield ProviderStreamEvent(
            type=StreamEventType.OUTPUT_REFUSAL_DELTA,
            sequence=sequence, previous_sequence=sequence - 1,
            request_id=request.request_id, response_id=response_id,
            item_id=message_id, delta=stream_refusal,
        )
        sequence += 1
        yield ProviderStreamEvent(
            type=StreamEventType.OUTPUT_REFUSAL_DONE,
            sequence=sequence, previous_sequence=sequence - 1,
            request_id=request.request_id, response_id=response_id,
            item_id=message_id, text=stream_refusal,
        )
        sequence += 1
    if text_parts or stream_refusal:
        output.append(
            MessageItem(
                id=message_id,
                role=MessageRole.ASSISTANT,
                # 终态已知是否出现工具调用：按最终 calls 判定，与非流式
                # chat_response_to_kemo 用 response.tool_calls 判定保持同一语义。
                # 已发出的 MessageItemStart.phase 不回改，也不延迟文本。
                phase=(
                    MessagePhase.COMMENTARY
                    if calls
                    else MessagePhase.FINAL_ANSWER
                ),
                content=[TextContent(text="".join(text_parts))] if text_parts else [],
                refusal=stream_refusal,
                annotations=_protocol_annotations(stream_annotations),
                logprobs=_protocol_logprobs(stream_logprobs),
            )
        )
    incomplete_details = _chat_incomplete_details(
        finish_reason,
        calls=calls,
        invalid_calls=invalid_calls,
        invalid_call_diagnostics=invalid_call_diagnostics,
        deepseek=deepseek,
        reasoning_required_for_tools=reasoning_required_for_tools,
    )
    if incomplete_details is None and request.structured_output is not None and text_parts:
        structured_error = validate_structured_output_text(
            "".join(text_parts), request.structured_output
        )
        if structured_error:
            incomplete_details = {
                "reason": "other",
                "message": "structured output 校验失败",
                "details": {"kind": "structured_output_invalid", "error": structured_error},
            }
    executable_calls = calls if (
        incomplete_details is None or incomplete_details["reason"] == "invalid_tool_arguments"
    ) else []
    output.extend(executable_calls)
    status = (
        ResponseStatus.INCOMPLETE
        if incomplete_details is not None
        else (
            ResponseStatus.REQUIRES_ACTION
            if executable_calls
            else (ResponseStatus.COMPLETED if output else ResponseStatus.INCOMPLETE)
        )
    )
    if status == ResponseStatus.INCOMPLETE and incomplete_details is None:
        incomplete_details = {"reason": "empty_output"}
    native = None if native_scope is None else turn_metadata(
        output, native_ids, native_scope, finish=finish_reason, status=status,
        reasoning_empty=reasoning_empty,
    )
    if text_parts:
        yield ProviderStreamEvent(
            type=StreamEventType.OUTPUT_TEXT_DONE,
            sequence=sequence,
            previous_sequence=None if sequence == 0 else sequence - 1,
            request_id=request.request_id,
            response_id=response_id,
            item_id=message_id,
            content_index=0,
            text="".join(text_parts),
        )
        sequence += 1
    for item in executable_calls:
        yield ProviderStreamEvent(
            type=StreamEventType.TOOL_CALL_COMPLETED,
            sequence=sequence,
            previous_sequence=None if sequence == 0 else sequence - 1,
            request_id=request.request_id,
            response_id=response_id,
            item_id=item.id,
            call_id=item.call_id,
            name=item.name,
            item=item,
        )
        sequence += 1
    response = KemoResponse.model_validate({
                   'protocol_version': request.protocol_version,
                   'id': response_id,
                   'request_id': request.request_id,
                   'status': status,
                   'model': request.model,
                   'output': output,
                   'usage': usage,
                   'incomplete_details': incomplete_details,
                   'system_fingerprint': stream_system_fingerprint,
                   'service': {"tier": stream_service_tier}
            if stream_service_tier is not None
            else None,
                   'extensions': {
            **({FEATURE: native} if native is not None else {}),
            "kemo.diagnostics": {
                "finish_reason": finish_reason,
                **(
                    {
                        "reasoning_synthetic": True,
                        "reason": "missing_upstream_reasoning",
                    }
                    if reasoning_synthetic
                    else {}
                ),
            }
        },
               })
    response = complete_usage(request, response)
    usage = response.usage
    if any(
        value is not None
        for value in (
            usage.input_tokens,
            usage.output_tokens,
            usage.total_tokens,
            usage.reasoning_tokens,
        )
    ):
        yield ProviderStreamEvent(
            type=StreamEventType.USAGE_UPDATED,
            sequence=sequence,
            previous_sequence=None if sequence == 0 else sequence - 1,
            request_id=request.request_id,
            response_id=response_id,
            usage=usage,
        )
        sequence += 1
    terminal_type = (
        StreamEventType.RESPONSE_INCOMPLETE
        if status == ResponseStatus.INCOMPLETE
        else StreamEventType.RESPONSE_COMPLETED
    )
    yield ProviderStreamEvent(
        type=terminal_type,
        sequence=sequence,
        previous_sequence=None if sequence == 0 else sequence - 1,
        request_id=request.request_id,
        response_id=response_id,
        response=response,
    )
