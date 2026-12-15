from __future__ import annotations

import copy
import json
from typing import Any

from provider.adapters.compat_fields import (
    _protocol_annotations,
    _protocol_logprobs,
    _unique_id,
)
from provider.adapters.image_content import (
    image_content_type,
    message_item_type,
    prepare_image_blocks,
)
from provider.chat_compat import CHAT_REASONING_PLACEHOLDER
from provider.chat_deepseek import DEEPSEEK_REASONING_PLACEHOLDER
from provider.protocol.enums import MessagePhase
from provider.protocol.errors import CapabilityError
from provider.protocol.models import (
    AudioContent,
    FileContent,
    JsonContent,
    KemoRequest,
    ReasoningConfig,
    ReasoningItem,
    ReferenceContent,
    RefusalContent,
    TextContent,
    ToolCallItem,
    ToolDefinition,
    ToolResultItem,
    VideoContent,
    normalize_kemo_reasoning_effort,
)
from provider.schema import ChatRequest
from provider.tool_arguments import MISSING, parse_tool_arguments


def _tool_definition(value: dict[str, Any]) -> ToolDefinition:
    function = (checked_336 if isinstance(checked_336 := value.get("function"), dict) else value)
    return ToolDefinition(
        name=str(function.get("name") or ""),
        description=str(function.get("description") or ""),
        parameters=dict(function.get("parameters") or function.get("input_schema") or {"type": "object"}),
        strict=function.get("strict", True),
        permission=(str(value.get("permission")) if value.get("permission") else None),
    )


def _content_blocks(value: Any, *, transport: str = "kemo") -> list[Any]:
    if isinstance(value, str):
        return [TextContent(text=value)] if value else []
    if not isinstance(value, list):
        raise CapabilityError("Chat content 必须是文本或内容块数组")
    image_type = image_content_type(transport)
    blocks: list[Any] = []
    for raw in value if isinstance(value, list) else []:
        if not isinstance(raw, dict):
            raise CapabilityError("Chat content 内容块必须是对象")
        kind = str(raw.get("type") or "")
        if kind in {"text", "input_text", "output_text"}:
            text = raw.get("text")
            if not isinstance(text, str):
                raise CapabilityError(
                    "Chat text 内容块的 text 必须是字符串"
                )
            if text:
                blocks.append(TextContent(text=text))
        elif kind == "image":
            blocks.append(image_type.model_validate(raw))
        elif kind == "audio":
            blocks.append(AudioContent.model_validate(raw))
        elif kind == "video":
            blocks.append(VideoContent.model_validate(raw))
        elif kind == "file":
            blocks.append(FileContent.model_validate(raw))
        elif kind == "json":
            blocks.append(JsonContent.model_validate(raw))
        elif kind == "reference":
            blocks.append(ReferenceContent.model_validate(raw))
        elif kind == "refusal":
            blocks.append(RefusalContent.model_validate(raw))
        elif kind in {"image_url", "input_image"}:
            image = raw.get("image_url")
            url = image.get("url") if isinstance(image, dict) else image
            if isinstance(url, str) and url:
                source_kind = "data_url" if url.startswith("data:") else "url"
                blocks.append(
                    image_type.model_validate({
                        'source': {"kind": source_kind, "uri": url},
                        'detail': image.get("detail", "auto") if isinstance(image, dict) else "auto",
                    })
                )
            else:
                raise CapabilityError("Chat image_url 缺少非空 URL")
        else:
            raise CapabilityError(f"Chat content 未支持的内容块类型：{kind or 'unknown'}")
    return blocks


def chat_request_to_kemo(
    request: ChatRequest, *, transport: str = "kemo",
) -> KemoRequest:
    system_parts: list[str] = []
    items: list[Any] = []
    item_ids: set[str] = set()
    call_ids: set[str] = set()
    pending_call_ids: dict[str, list[str]] = {}
    message_type = message_item_type(transport)
    for raw in request.messages:
        role = str(raw.get("role") or "")
        if role == "system":
            system_parts.append(str(raw.get("content") or ""))
            continue
        native_reasoning = raw.get("_kemo_reasoning")
        native_message = raw.get("_kemo_message")
        reasoning = str(raw.get("reasoning_content") or "")
        if reasoning in {CHAT_REASONING_PLACEHOLDER, DEEPSEEK_REASONING_PLACEHOLDER}:
            reasoning = ""
        if isinstance(native_reasoning, dict):
            native_reasoning = copy.deepcopy(native_reasoning)
            native_reasoning.pop("metadata", None)
            native_reasoning.pop("extensions", None)
            native_reasoning["id"] = _unique_id(
                native_reasoning.get("id"), "rs", item_ids
            )
            content = native_reasoning.get("content")
            summary = native_reasoning.get("summary")
            provider_state = native_reasoning.get("provider_state")
            if content or summary or provider_state:
                items.append(ReasoningItem.model_validate(native_reasoning))
        elif reasoning:
            items.append(
                ReasoningItem(
                    id=_unique_id(None, "rs", item_ids), content=reasoning
                )
            )
        if role in {"user", "developer", "assistant"} and (
            raw.get("content") not in (None, "")
            or raw.get("refusal") not in (None, "")
        ):
            native_content = (
                native_message.get("content")
                if isinstance(native_message, dict)
                else None
            )
            if isinstance(native_message, dict) and isinstance(native_content, list) and native_content:
                native_message_copy = copy.deepcopy(native_message)
                native_message_copy.pop("metadata", None)
                native_message_copy.pop("extensions", None)
                native_message_copy["id"] = _unique_id(
                    native_message_copy.get("id"), "msg", item_ids
                )
                native_message_copy["content"] = prepare_image_blocks(
                    native_message_copy["content"], transport=transport,
                )
                items.append(message_type.model_validate(native_message_copy))
            else:
                try:
                    annotations = _protocol_annotations(raw.get("annotations"))
                    logprobs = _protocol_logprobs(raw.get("logprobs"))
                    items.append(
                        message_type.model_validate({
                            'id': _unique_id(None, "msg", item_ids),
                            'role': role,
                            'phase': MessagePhase.COMMENTARY if role == "assistant" else None,
                            'content': _content_blocks(raw.get("content"), transport=transport) if raw.get("content") not in (None, "") else [],
                            'refusal': str(raw.get("refusal")) if raw.get("refusal") else None,
                            'annotations': annotations,
                            'logprobs': logprobs,
                        })
                    )
                except ValueError as exc:
                    raise CapabilityError("Chat message 无法转换为 Kemo MessageItem") from exc
        for raw_call in raw.get("tool_calls") or []:
            if not isinstance(raw_call, dict):
                continue
            function = raw_call.get("function")
            if not isinstance(function, dict):
                function = {}
            parsed_arguments = parse_tool_arguments(
                function["arguments"] if "arguments" in function else MISSING
            )
            arguments = parsed_arguments.arguments
            arguments_raw = parsed_arguments.arguments_raw
            parse_error = parsed_arguments.parse_error
            original_call_id = str(raw_call.get("id") or "")
            call_id = _unique_id(original_call_id, "callid", call_ids)
            if original_call_id:
                pending_call_ids.setdefault(original_call_id, []).append(call_id)
            items.append(
                ToolCallItem(
                    id=_unique_id(None, "call", item_ids),
                    call_id=call_id,
                    name=str(function.get("name") or ""),
                    arguments=arguments,
                    arguments_raw=arguments_raw,
                    parse_error=parse_error,
                )
            )
        if role == "tool":
            content = raw.get("content")
            original_call_id = str(raw.get("tool_call_id") or "")
            call_queue = pending_call_ids.get(original_call_id) or []
            call_id = call_queue.pop(0) if call_queue else original_call_id
            native_result = raw.get("_kemo_tool_result")
            if isinstance(native_result, dict):
                native_result = copy.deepcopy(native_result)
                native_result.pop("metadata", None)
                native_result.pop("extensions", None)
                native_result.update(
                    id=_unique_id(native_result.get("id"), "result", item_ids),
                    call_id=call_id,
                    name=str(raw.get("name") or "unknown_tool"),
                )
                items.append(ToolResultItem.model_validate(native_result))
            else:
                if not isinstance(content, str):
                    raise CapabilityError("Chat tool content 必须是字符串")
                if not content:
                    raise CapabilityError("Chat tool content 必须是非空字符串")
                try:
                    parsed = json.loads(content)
                    blocks = [JsonContent(data=parsed)]
                except json.JSONDecodeError:
                    blocks = _content_blocks(content, transport=transport)
                items.append(
                    ToolResultItem.model_validate({
                        'id': _unique_id(None, "result", item_ids),
                        'call_id': call_id,
                        'name': str(raw.get("name") or "unknown_tool"),
                        'content': blocks,
                    })
                )
    reasoning_enabled = request.extra.get("reasoning_enabled")
    effort = normalize_kemo_reasoning_effort(request.extra.get("reasoning_effort"))
    mapped_chat_fields = {
        "reasoning_enabled", "reasoning_effort", "top_p", "seed", "logit_bias",
        "presence_penalty", "frequency_penalty", "verbosity", "stop", "n",
        "logprobs", "top_logprobs", "tool_choice", "allowed_tools",
        "parallel_tool_calls", "response_format", "prediction", "service_tier",
        "prompt_cache_key", "safety_identifier", "store",
        "metadata",
    }
    # This function builds the native Kemo 2.0 request used by the gateway
    # transport.  Legacy Chat extras are translated into formal Kemo fields;
    # they must not be copied into provider_options because the gateway only
    # accepts that field with a model-declared provider profile allow-list.
    provider_options: dict[str, Any] = {}
    generation: dict[str, Any] = {
        "max_output_tokens": request.max_tokens,
        "temperature": request.temperature,
    }
    for key in (
        "top_p",
        "seed",
        "logit_bias",
        "presence_penalty",
        "frequency_penalty",
        "verbosity",
        "stop",
        "n",
    ):
        if request.extra.get(key) is not None:
            generation[key] = request.extra[key]
    if request.extra.get("logprobs") is True:
        generation["logprobs"] = {
            "enabled": True,
            "top_k": int(request.extra.get("top_logprobs") or 0),
        }
    tool_choice: dict[str, Any] = {"mode": "auto"}
    raw_choice = request.extra.get("tool_choice")
    if raw_choice in {"auto", "none", "required"}:
        tool_choice = {"mode": raw_choice}
    elif isinstance(raw_choice, dict):
        function = raw_choice.get("function")
        if raw_choice.get("type") == "function" and isinstance(function, dict):
            tool_choice = {"mode": "named", "name": function.get("name")}
    raw_allowed = request.extra.get("allowed_tools")
    if isinstance(raw_allowed, dict):
        names = [
            str(item.get("function", {}).get("name") or "")
            for item in raw_allowed.get("tools", [])
            if isinstance(item, dict) and isinstance(item.get("function"), dict)
        ]
        tool_choice = {
            "mode": "allowed",
            "allowed_tools": [name for name in names if name],
            "allowed_mode": raw_allowed.get("mode"),
        }
    structured_output = None
    response_format = request.extra.get("response_format")
    if isinstance(response_format, dict):
        if response_format.get("type") == "json_object":
            structured_output = {"type": "json_object"}
        elif response_format.get("type") == "json_schema" and isinstance(
            response_format.get("json_schema"), dict
        ):
            schema = response_format["json_schema"]
            structured_output = {
                "type": "json_schema",
                "schema_name": schema.get("name"),
                "schema": schema.get("schema"),
                "strict": bool(schema.get("strict", False)),
            }
    return KemoRequest.create(
        model=request.model,
        stream=request.stream,
        system_prompt="\n\n".join(part for part in system_parts if part),
        input=items,
        tools=[_tool_definition(item) for item in (request.tools or [])],
        generation=generation,
        tool_choice=tool_choice,
        parallel_tool_calls=bool(request.extra.get("parallel_tool_calls", True)),
        structured_output=structured_output,
        prediction=request.extra.get("prediction"),
        service={
            "tier": request.extra.get("service_tier"),
            "prompt_cache_key": request.extra.get("prompt_cache_key"),
            "safety_identifier": request.extra.get("safety_identifier"),
            "store": request.extra.get("store"),
        },
        reasoning=(
            ReasoningConfig.model_validate({
                "enabled": reasoning_enabled,
                "effort": effort if reasoning_enabled else "none",
                "return_mode": "content" if reasoning_enabled else "none",
                "context": "auto",
            })
            if reasoning_enabled is not None
            else None
        ),
        provider_options=provider_options,
        metadata=(
            dict(metadata_value)
            if isinstance(metadata_value := request.extra.get("metadata"), dict)
            else {}
        ),
    )
