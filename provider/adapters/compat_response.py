from __future__ import annotations

import copy
from typing import Any

from provider.adapters.compat_fields import (
    _chat_usage,
    _id,
    _protocol_annotations,
    _protocol_logprobs,
    _protocol_usage_from_chat,
    _unique_id,
)
from provider.adapters.context_fidelity import FEATURE, turn_metadata
from provider.chat_compat import chat_state_from_raw
from provider.chat_deepseek import interrupted_finish_reason
from provider.protocol.diagnostics import invalid_tool_call_diagnostic
from provider.protocol.enums import MessagePhase, MessageRole, ResponseStatus
from provider.protocol.errors import CapabilityError
from provider.protocol.models import (
    KemoRequest,
    KemoResponse,
    MessageItem,
    ReasoningItem,
    TextContent,
    ToolCallItem,
    text_from_content,
    validate_structured_output_text,
)
from provider.schema import ChatResponse, ToolCall

_INCOMPLETE_CHAT_FINISH_REASONS = frozenset(
    {
        "length",
        "max_tokens",
        "max_output_tokens",
        "content_filter",
    }
)


_TOOL_CHAT_FINISH_REASONS = frozenset({"tool_calls", "function_call"})


def _chat_incomplete_details(
    finish_reason: str,
    *,
    calls: list[ToolCallItem],
    invalid_calls: list[ToolCallItem],
    invalid_call_diagnostics: dict[str, dict[str, Any]] | None = None,
    deepseek: bool = False,
    reasoning_required_for_tools: bool = False,
) -> dict[str, Any] | None:
    normalized = str(finish_reason or "").strip().casefold()
    if deepseek and interrupted_finish_reason(normalized):
        reason = "other"
        detail_payload = {
            "kind": "deepseek_provider_interrupted",
            "finish_reason": normalized,
        }
    elif reasoning_required_for_tools and calls:
        reason = "other"
        detail_payload = {
            "kind": "missing_reasoning_content",
            "finish_reason": normalized or None,
            "message": "DeepSeek 工具调用缺少真实 reasoning_content，不能安全续接工具轮次",
        }
    elif normalized in _INCOMPLETE_CHAT_FINISH_REASONS:
        reason = "content_filtered" if normalized == "content_filter" else "output_truncated"
        detail_payload: dict[str, Any] = {"finish_reason": normalized}
    elif invalid_calls:
        reason = "invalid_tool_arguments"
        detail_payload = {"finish_reason": normalized or None}
    elif normalized in _TOOL_CHAT_FINISH_REASONS and not calls:
        reason = "missing_tool_call"
        detail_payload = {"finish_reason": normalized}
    else:
        return None
    if invalid_calls:
        detail_payload["invalid_tool_calls"] = [
            invalid_tool_call_diagnostic(
                call_id=item.call_id,
                name=item.name,
                raw_arguments=item.arguments_raw,
                parse_error=item.parse_error,
                arguments_diagnostic=(invalid_call_diagnostics or {}).get(
                    item.call_id
                ),
            )
            for item in invalid_calls
        ]
    return {"reason": reason, "details": detail_payload}


def _chat_response_is_deepseek(response: ChatResponse) -> bool:
    return bool(
        isinstance(response.raw, dict)
        and response.raw.get("__kemo_chat_adapter_vendor") == "deepseek"
    )


def _chat_response_requires_reasoning(response: ChatResponse) -> bool:
    return bool(
        isinstance(response.raw, dict)
        and response.raw.get("__kemo_reasoning_required_for_tools")
    )


def chat_response_to_kemo(response: ChatResponse, request: KemoRequest, *,
                          native_scope: str | None = None) -> KemoResponse:
    output: list[Any] = []
    call_ids: set[str] = set()
    call_items = []
    for call in response.tool_calls:
        call_items.append(
            ToolCallItem(
                id=_id("call"),
                call_id=_unique_id(call.id, "callid", call_ids),
                name=call.name,
                arguments=call.arguments,
                arguments_raw=call.arguments_raw,
                parse_error=copy.deepcopy(call.parse_error),
            )
        )
    invalid_calls = [item for item in call_items if item.parse_error is not None]
    incomplete_details = _chat_incomplete_details(
        response.finish_reason,
        calls=call_items,
        invalid_calls=invalid_calls,
        deepseek=_chat_response_is_deepseek(response),
        reasoning_required_for_tools=_chat_response_requires_reasoning(response),
    )
    if incomplete_details is None and request.structured_output is not None and response.text:
        structured_error = validate_structured_output_text(
            response.text, request.structured_output
        )
        if structured_error:
            incomplete_details = {
                "reason": "other",
                "message": "structured output 校验失败",
                "details": {"kind": "structured_output_invalid", "error": structured_error},
            }
    # Invalid arguments are proposals for Runtime correction, never permission
    # to execute. Preserve the entire batch, including the malformed originals.
    executable_calls = call_items if (
        incomplete_details is None or incomplete_details["reason"] == "invalid_tool_arguments"
    ) else []
    if (response.reasoning and not response.reasoning_synthetic) or chat_state_from_raw(response.raw):
        output.append(ReasoningItem.model_validate({
            "id": _id("rs"), "content": "" if response.reasoning_synthetic else response.reasoning,
            "provider_state": chat_state_from_raw(response.raw),
        }))
    annotations = _protocol_annotations(response.annotations)
    logprobs = _protocol_logprobs(response.logprobs)
    if response.text or response.refusal:
        output.append(
            MessageItem(
                id=_id("msg"),
                role=MessageRole.ASSISTANT,
                phase=(
                    MessagePhase.COMMENTARY
                    if response.tool_calls
                    else MessagePhase.FINAL_ANSWER
                ),
                content=([TextContent(text=response.text)] if response.text else []),
                refusal=response.refusal,
                annotations=annotations,
                logprobs=logprobs,
            )
        )
    elif annotations or logprobs:
        raise CapabilityError("Chat provider 返回了无法附着到消息的 annotations/logprobs")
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
    diagnostics: dict[str, Any] = {"finish_reason": response.finish_reason}
    if response.reasoning_synthetic:
        diagnostics.update(
            {
                "reasoning_synthetic": True,
                "reason": "missing_upstream_reasoning",
            }
        )
    extra: dict[str, Any] = {"kemo.diagnostics": diagnostics}
    if native_scope is not None:
        info = turn_metadata(
            output, {item.call_id: raw.id for item, raw in zip(call_items, response.tool_calls)},
            native_scope, finish=response.finish_reason, status=status,
            reasoning_empty=response.reasoning_empty,
        )
        if info is not None:
            extra[FEATURE] = info
    return KemoResponse.model_validate({
               'protocol_version': request.protocol_version,
               'request_id': request.request_id,
               'status': status,
               'model': response.model or request.model,
               'output': output,
               'usage': _protocol_usage_from_chat(response.usage),
               'incomplete_details': incomplete_details,
               'provider_response_id': response.response_id or None,
               'system_fingerprint': response.system_fingerprint,
               'service': {"tier": response.service_tier}
            if response.service_tier is not None
            else None,
               'choice_index': response.choice_index,
               'choice_count': response.choice_count,
               'extensions': extra,
           })


def kemo_response_to_chat(response: KemoResponse) -> ChatResponse:
    texts: list[str] = []
    reasoning: list[str] = []
    calls: list[ToolCall] = []
    refusal: str | None = None
    annotations: list[dict[str, Any]] = []
    logprobs: dict[str, Any] | None = None
    for item in response.output:
        if isinstance(item, ReasoningItem):
            reasoning.append(item.content or item.summary or "")
        elif isinstance(item, MessageItem):
            texts.append(text_from_content(item.content))
            refusal = item.refusal
            annotations.extend(
                annotation.model_dump(mode="json", exclude_none=True)
                for annotation in item.annotations
            )
            if item.logprobs is not None:
                logprobs = item.logprobs.model_dump(mode="json", exclude_none=True)
        elif isinstance(item, ToolCallItem):
            calls.append(ToolCall(item.call_id, item.name, item.arguments))
    return ChatResponse(
        text="".join(texts),
        reasoning="".join(reasoning),
        tool_calls=calls,
        refusal=refusal,
        annotations=annotations,
        logprobs=logprobs,
        finish_reason=("tool_calls" if calls else str(response.status)),
        usage=_chat_usage(response.usage),
        model=response.model,
        response_id=response.provider_response_id or response.id,
        system_fingerprint=response.system_fingerprint,
        service_tier=response.service.tier if response.service is not None else None,
        choice_index=response.choice_index,
        choice_count=response.choice_count,
        raw=response.model_dump(mode="json", by_alias=True, exclude_none=True),
    )
