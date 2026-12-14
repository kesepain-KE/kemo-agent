"""Low-level OpenAI-compatible ``/chat/completions`` HTTP transport."""

from __future__ import annotations

from provider.chat_http import _response_content_type, _validate_chat_content_type

import http.client
import json
import math
import socket
import time  # noqa: F401 - retained for downstream monkey-patching compatibility
import urllib.error
import urllib.request
from typing import Any, Iterable

from events import RunEvent
from provider.protocol.diagnostics import (
    safe_parse_error,
    safe_provider_message,
    safe_provider_body,
    tool_arguments_diagnostic,
)
from provider.schema import (
    ChatRequest,
    ChatResponse,
    ProviderAuthError,
    ProviderError,
    ProviderTimeoutError,
    ToolCall,
    Usage,
)
from provider.tool_arguments import MISSING, parse_tool_arguments
from provider.protocol.models import Measurement, Usage as ProtocolUsage, normalize_reasoning_effort
from provider.protocol.streaming import iter_sse_payloads
from provider.chat_deepseek import (
    DEEPSEEK_REASONING_PLACEHOLDER,
    deepseek_chat_url,
    deepseek_payload,
    deepseek_reasoning_effort,
    deepseek_response_payload,
    is_deepseek_chat,
    is_official_deepseek_url,
)
from provider.chat_compat import (
    CHAT_REASONING_PLACEHOLDER, CHAT_RAW_STATE_KEY, ChatCompatibility,
    ChatReasoningAccumulator, chat_content_text, chat_reasoning_text, chat_response_payload, chat_usage,
    chat_public_frame, chat_state_from_raw, chat_transport_profile, chat_url, profile_field as _profile_field,
)
from provider.tokenizer import count_chat_request, count_text, count_value
from provider.token_usage import fill_usage


_RETRYABLE_STATUS = {408, 425, 429, 500, 502, 503, 504}
_MAX_RETRY_DELAY_SECONDS = 10.0
_TOOLS_UNSUPPORTED_PHRASES = (
    "tools are not supported",
    "tools is not supported",
    "tools not supported",
    "tool calling is not supported",
    "tool calling not supported",
    "function calling is not supported",
    "function calling not supported",
    "unsupported parameter: tools",
    "unknown parameter: tools",
    "unrecognized parameter: tools",
    "unknown argument: tools",
    "unrecognized request argument: tools",
    "unrecognized request argument supplied: tools",
)
_DEFAULT_REASONING_FIELD = "reasoning_effort"
_DEFAULT_REASONING_ENABLED_FIELD = "reasoning_enabled"
_SYNTHETIC_REASONING = CHAT_REASONING_PLACEHOLDER


def _error_detail(data: Any, fallback: str) -> tuple[str, str]:
    value = data
    if isinstance(value, dict) and "detail" in value:
        value = value["detail"]
    if isinstance(value, dict) and "error" in value:
        value = value["error"]
    if isinstance(value, dict):
        message = safe_provider_message(
            value.get("message") or value.get("detail"),
            fallback,
        )
        category = safe_provider_message(value.get("type"), "provider_error")
        return message, category
    if value not in (None, ""):
        return safe_provider_message(value, fallback), "provider_error"
    return fallback, "provider_error"


def _decode_json(raw: bytes, context: str) -> dict[str, Any]:
    try:
        data = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ProviderError(f"{context} 返回了无效 JSON", body=safe_provider_body(raw)) from exc
    if not isinstance(data, dict):
        raise ProviderError(
            f"{context} 返回根节点必须是 JSON 对象",
            body=safe_provider_body(data),
        )
    return data


def _parse_arguments(
    value: Any,
) -> tuple[dict[str, Any], str | None, dict[str, Any] | None]:
    parsed = parse_tool_arguments(value)
    return parsed.arguments, parsed.arguments_raw, parsed.parse_error


def _safe_call_index(value: Any, fallback: int) -> int:
    if isinstance(value, (bool, float)):
        return fallback
    if isinstance(value, str) and not value.strip().lstrip("-").isdigit():
        return fallback
    try:
        index = int(value)
    except (TypeError, ValueError):
        return fallback
    return index if index >= 0 else fallback


def _merge_tool_arguments(part: dict[str, Any], value: Any) -> None:
    """Merge standard string fragments and tolerate one complete JSON object."""

    if value is None:
        return
    already_seen = bool(part.get("arguments_seen"))
    part["arguments_seen"] = True
    if isinstance(value, dict):
        # A dict from a compatible endpoint is a complete argument object, not
        # a textual delta.  Keep the first object if the service repeats it.
        if not already_seen:
            part["arguments"] = json.dumps(value, ensure_ascii=False)
            part["arguments_object"] = True
        return
    if part.get("arguments_object"):
        return
    fragment = (
        value
        if isinstance(value, str)
        else json.dumps(value, ensure_ascii=False, default=str)
    )
    part["arguments"] = str(part.get("arguments") or "") + fragment


def _tools_are_explicitly_unsupported(message: str) -> bool:
    normalized = str(message or "").strip().casefold()
    normalized = normalized.translate(
        str.maketrans({"'": "", '"': "", "`": ""})
    )
    return any(phrase in normalized for phrase in _TOOLS_UNSUPPORTED_PHRASES)


def _retry_after_ms(headers: Any) -> int | None:
    get_header = getattr(headers, "get", None)
    if not callable(get_header):
        return None
    try:
        raw = get_header("Retry-After")
        seconds = float(str(raw))
    except (TypeError, ValueError, OverflowError):
        return None
    if not math.isfinite(seconds):
        return None
    return round(max(0.0, min(_MAX_RETRY_DELAY_SECONDS, seconds)) * 1000)


class OpenAIChatTransport:
    def __init__(self, config: dict[str, Any]) -> None:
        self.base_url = str(config["base_url"]).rstrip("/")
        self.api_key = str(config["api_key"])
        self.model = str(config["model"])
        self.is_deepseek = is_deepseek_chat(config)
        self.timeout = float(config.get("timeout", 120))
        self.default_stream = bool(config.get("stream", True))
        self.default_reasoning_effort = (
            deepseek_reasoning_effort(config.get("reasoning_effort"))
            if self.is_deepseek
            else normalize_reasoning_effort(config.get("reasoning_effort"))
        )
        transport = chat_transport_profile(config)
        self._chat_compat = ChatCompatibility(self.base_url, transport) if not self.is_deepseek else None
        reasoning_candidate = transport.get("reasoning") if isinstance(transport, dict) else None
        reasoning_profile = reasoning_candidate if isinstance(reasoning_candidate, dict) else {}
        self.deepseek_tool_reasoning_required = self.is_deepseek and (
            reasoning_profile.get("require_tool_reasoning") is True
        )
        self.reasoning_enabled_field = _profile_field(
            reasoning_profile.get("enabled_field"),
            _DEFAULT_REASONING_ENABLED_FIELD,
        )
        self.reasoning_effort_field = _profile_field(
            reasoning_profile.get("effort_field"),
            _DEFAULT_REASONING_FIELD,
        )
        if self.reasoning_enabled_field == self.reasoning_effort_field:
            self.reasoning_enabled_field = _DEFAULT_REASONING_ENABLED_FIELD
            self.reasoning_effort_field = _DEFAULT_REASONING_FIELD

    def _url(self) -> str:
        if self.is_deepseek:
            return deepseek_chat_url(self.base_url)
        return chat_url(self.base_url)

    def _headers(self, *, stream: bool) -> dict[str, str]:
        headers = {
            "Authorization": f"Bearer {self.api_key}",
            "Content-Type": "application/json",
            "Accept": "text/event-stream" if stream else "application/json",
            # Cloudflare 1010 等 UA 黑名单会拦截 Python-urllib 默认标识。
            "User-Agent": "kemo-agent/2.2.0",
        }
        return headers

    def _open(self, request: urllib.request.Request):
        try:
            return urllib.request.urlopen(request, timeout=self.timeout)
        except urllib.error.HTTPError as exc:
            raw = exc.read()
            try:
                body: Any = json.loads(raw.decode("utf-8")) if raw else None
            except (UnicodeDecodeError, json.JSONDecodeError):
                body = raw.decode("utf-8", errors="replace")[:1000]
            message, category = _error_detail(body, f"HTTP {exc.code}")
            if exc.code == 400 and _tools_are_explicitly_unsupported(message):
                category = "tools_unsupported"
            safe_body = safe_provider_body(body)
            if exc.code in {401, 403}:
                raise ProviderAuthError(
                    message, status_code=exc.code, body=safe_body
                ) from exc
            raise ProviderError(
                message,
                category=category,
                status_code=exc.code,
                retryable=exc.code in _RETRYABLE_STATUS,
                retry_after_ms=_retry_after_ms(exc.headers),
                body=safe_body,
            ) from exc
        except (urllib.error.URLError, socket.timeout, TimeoutError) as exc:
            reason = getattr(exc, "reason", exc)
            if isinstance(reason, (socket.timeout, TimeoutError)):
                raise ProviderTimeoutError(
                    safe_provider_message(
                        f"Provider 请求超时：{reason}",
                        "Provider 请求超时",
                    )
                ) from exc
            raise ProviderError(
                safe_provider_message(
                    f"Provider 连接失败：{reason}",
                    "Provider 连接失败",
                ),
                category="connection_error",
                retryable=True,
            ) from exc

    def _payload(self, request: ChatRequest, *, stream: bool) -> dict[str, Any]:
        payload = request.to_payload()
        payload["model"] = request.model or self.model
        payload["stream"] = stream
        if "n" in payload:
            payload["n"] = 1
        if self.is_deepseek:
            return deepseek_payload(
                payload,
                reasoning_enabled_field=self.reasoning_enabled_field,
                reasoning_effort_field=self.reasoning_effort_field,
                default_reasoning_effort=self.default_reasoning_effort,
                native_fidelity=request.native_fidelity,
            )
        assert self._chat_compat is not None
        return self._chat_compat.payload(
            payload, default_effort=self.default_reasoning_effort,
            enabled_field=self.reasoning_enabled_field, effort_field=self.reasoning_effort_field,
        )
    def _request(
        self,
        payload: dict[str, Any],
        *,
        stream: bool,
    ) -> urllib.request.Request:
        return urllib.request.Request(
            self._url(),
            data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
            headers=self._headers(stream=stream),
            method="POST",
        )

    @staticmethod
    def _read_json_response(response: Any, context: str) -> dict[str, Any]:
        _validate_chat_content_type(response)
        try:
            raw = response.read()
        except (
            http.client.IncompleteRead,
            http.client.RemoteDisconnected,
            OSError,
        ) as exc:
            raise ProviderError(
                f"Provider 响应读取中断：{type(exc).__name__}: {exc}",
                category="connection_error",
                retryable=True,
            ) from exc
        return _decode_json(raw, context)

    def _usage(self, raw: Any, request: ChatRequest, output: Any) -> Usage:
        raw = chat_usage(raw) if isinstance(raw, dict) else {}
        measurement = (
            Measurement.model_validate(raw["measurement"])
            if isinstance(raw.get("measurement"), dict) else Measurement.model_validate({
                "mode": "estimated" if raw.get("estimated") else "provider",
            })
        )
        extras = {
            key: value for key, value in raw.items()
            if key not in {"prompt_tokens", "completion_tokens", "total_tokens",
                           "input_tokens", "output_tokens", "estimated", "source", "measurement"}
        }

        def generated_tokens():
            if not isinstance(output, dict):
                return count_value(output) if output else 0
            total = sum(count_text(output.get(key) or "") for key in ("text", "reasoning", "refusal"))
            for call in output.get("tool_calls") or []:
                total += count_text(call.get("name") or "") + count_value(call.get("arguments") or {})
            if not output.get("reasoning"):
                details = extras.get("completion_tokens_details") or {}
                total += int(extras.get("reasoning_tokens") or details.get("reasoning_tokens") or 0)
            return total

        usage = fill_usage(
            ProtocolUsage(
                input_tokens=raw.get("prompt_tokens"),
                output_tokens=raw.get("completion_tokens"),
                total_tokens=raw.get("total_tokens"),
                measurement=measurement,
            ),
            input_tokens=lambda: count_chat_request(request.messages, request.tools),
            output_tokens=generated_tokens,
        )
        return Usage(
            prompt_tokens=int(usage.input_tokens or 0),
            completion_tokens=int(usage.output_tokens or 0),
            total_tokens=int(usage.total_tokens or 0),
            estimated=not usage.measurement.exact,
            source="local_estimate" if usage.measurement.mode == "estimated" else str(usage.measurement.mode),
            extra={**extras, "measurement": usage.measurement.model_dump(mode="json")},
        )

    def chat(self, request: ChatRequest) -> ChatResponse:
        # Transport owns exactly one HTTP exchange.  Retry decisions belong to
        # the unified Agent retry owner so a chat adapter cannot multiply the
        # protocol's error-sequence budget or silently change request meaning.
        with self._open(self._request(self._payload(request, stream=False), stream=False)) as response:
            data = self._read_json_response(response, "Chat Completions")
        return self._response(data, request)

    def _response_events(
        self,
        response: ChatResponse,
        *,
        done_marker_received: bool,
        response_format: str,
        native_fidelity: bool = False,
    ) -> Iterable[RunEvent]:
        if response.reasoning:
            yield RunEvent(
                type="reasoning_delta",
                content=response.reasoning,
                metadata={"synthetic": True}
                if response.reasoning_synthetic
                else {},
            )
        if response.text:
            yield RunEvent(type="text_delta", content=response.text)
        for index, call in enumerate(response.tool_calls):
            metadata: dict[str, Any] = {
                "index": index,
                "parse_error": (
                    safe_parse_error(call.parse_error) if call.parse_error else None
                ),
                "arguments_diagnostic": (
                    tool_arguments_diagnostic(call.arguments_raw)
                    if call.parse_error
                    else None
                ),
                "finish_reason": response.finish_reason,
            }
            if call.arguments_raw is not None:
                metadata["raw_arguments"] = call.arguments_raw
            yield RunEvent(
                type="tool_call_start",
                tool_call_id=call.id or f"tool-call-{index}",
                tool_name=call.name,
                arguments=call.arguments,
                metadata=metadata,
                internal={"native_chat_tool_id": call.id} if native_fidelity else {},
            )
        usage = response.usage.to_dict()
        yield RunEvent(type="usage", usage=usage)
        yield RunEvent(
            type="done",
            usage=usage,
            metadata={
                "finish_reason": response.finish_reason,
                "done_marker_received": done_marker_received,
                "model": response.model,
                "response_id": response.response_id,
                "response_format": response_format,
                "refusal": response.refusal,
                "annotations": response.annotations,
                "logprobs": response.logprobs,
                "system_fingerprint": response.system_fingerprint,
                "service_tier": response.service_tier,
                "chat_adapter_vendor": (
                    "deepseek" if self.is_deepseek else None
                ),
                "reasoning_required_for_tools": bool(
                    isinstance(response.raw, dict)
                    and response.raw.get("__kemo_reasoning_required_for_tools")
                ),
            },
            internal={CHAT_RAW_STATE_KEY: chat_state_from_raw(response.raw),
                      "native_chat_reasoning_empty": response.reasoning_empty},
        )

    def _response(self, data: dict[str, Any], request: ChatRequest) -> ChatResponse:
        if self.is_deepseek:
            data = deepseek_response_payload(data)
        else:
            data = chat_response_payload(data)
        if data.get("error") or data.get("success") is False:
            message, category = _error_detail(data, "Chat 上游返回失败")
            raise ProviderError(message, category=category, body=safe_provider_body(data))
        choices = data.get("choices")
        if not isinstance(choices, list) or not choices:
            raise ProviderError(
                "Chat Completions 响应缺少 choices",
                body=safe_provider_body(data),
            )
        if request.native_fidelity and len(choices) != 1:
            raise ProviderError("upstream_terminal_mismatch", category="invalid_response", retryable=False)
        choice = choices[0] if isinstance(choices[0], dict) else {}
        if not self.is_deepseek and not isinstance(choice.get("message"), dict):
            raise ProviderError("Chat Completions 响应缺少 message 对象", category="invalid_response")
        message = (checked_501 if isinstance(checked_501 := choice.get("message"), dict) else {})
        text = (message.get("content") or "") if self.is_deepseek else chat_content_text(message.get("content"))
        raw_reasoning = message.get("reasoning_content")
        native_thinking = self.is_deepseek and request.native_fidelity
        if native_thinking and raw_reasoning is not None and not isinstance(raw_reasoning, str):
            raise ProviderError("invalid_native_reasoning", category="invalid_response", retryable=False)
        reasoning_empty = native_thinking and raw_reasoning == ""
        reasoning = (raw_reasoning or "") if self.is_deepseek else chat_reasoning_text(message)
        refusal = message.get("refusal")
        if refusal is not None:
            refusal = str(refusal)
        annotations = message.get("annotations")
        if not isinstance(annotations, list):
            annotations = []
        logprobs = choice.get("logprobs")
        if not isinstance(logprobs, dict):
            logprobs = None
        tool_calls: list[ToolCall] = []
        raw_tool_calls = message.get("tool_calls") or []
        legacy_function_call = message.get("function_call")
        if request.native_fidelity and isinstance(legacy_function_call, dict):
            raise ProviderError("native_call_identity_missing", category="invalid_response", retryable=False)
        if not raw_tool_calls and isinstance(legacy_function_call, dict):
            raw_tool_calls = [
                {
                    "id": "function-call-0",
                    "function": legacy_function_call,
                }
            ]
        for raw_call in raw_tool_calls:
            if not isinstance(raw_call, dict):
                continue
            function = (checked_526 if isinstance(checked_526 := raw_call.get("function"), dict) else {})
            arguments, arguments_raw, parse_error = _parse_arguments(
                function["arguments"] if "arguments" in function else MISSING
            )
            tool_calls.append(
                ToolCall(
                    id=str(raw_call.get("id") or ""),
                    name=str(function.get("name") or ""),
                    arguments=arguments,
                    arguments_raw=arguments_raw,
                    parse_error=parse_error,
                )
            )
        finish_reason = finish.strip() if isinstance(finish := choice.get("finish_reason"), str) else ""
        if not self.is_deepseek and not (finish_reason or text or reasoning or tool_calls or refusal):
            raise ProviderError("Chat Completions 返回空消息", category="invalid_response")
        missing_deepseek_tool_reasoning = (
            self.is_deepseek
            and bool(tool_calls)
            and (raw_reasoning is None if native_thinking else not bool(str(reasoning).strip()))
        )
        reasoning_missing_for_tools = missing_deepseek_tool_reasoning and (
            native_thinking or self.deepseek_tool_reasoning_required
        )
        reasoning_synthetic = (
            not native_thinking and not bool(str(reasoning).strip())
            and not reasoning_missing_for_tools
        )
        if reasoning_synthetic:
            reasoning = (
                DEEPSEEK_REASONING_PLACEHOLDER
                if self.is_deepseek else _SYNTHETIC_REASONING
            )
        raw_response = dict(data)
        if self._chat_compat is not None:
            raw_response[CHAT_RAW_STATE_KEY] = self._chat_compat.state(
                self._chat_compat.response_fields(message), request.model or self.model,
            )
        if self.is_deepseek:
            raw_response["__kemo_chat_adapter_vendor"] = "deepseek"
            raw_response["__kemo_reasoning_required_for_tools"] = (
                reasoning_missing_for_tools
            )
        return ChatResponse(
            text=str(text),
            reasoning=str(reasoning),
            reasoning_synthetic=reasoning_synthetic,
            reasoning_empty=reasoning_empty,
            tool_calls=tool_calls,
            refusal=refusal,
            annotations=[item for item in annotations if isinstance(item, dict)],
            logprobs=logprobs,
            finish_reason=finish_reason,
            usage=self._usage(data.get("usage"), request, {
                "text": text,
                "reasoning": reasoning if not reasoning_synthetic else "",
                "tool_calls": [
                    {"name": call.name, "arguments": call.arguments}
                    for call in tool_calls
                ],
                "refusal": refusal or "",
            }),
            model=str(data.get("model") or request.model or self.model),
            response_id=str(data.get("id") or ""),
            system_fingerprint=(
                str(data.get("system_fingerprint"))
                if data.get("system_fingerprint") is not None
                else None
            ),
            service_tier=(
                str(data.get("service_tier"))
                if data.get("service_tier") is not None
                else None
            ),
            choice_index=0,
            choice_count=1,
            raw=raw_response,
        )

    def chat_stream(self, request: ChatRequest) -> Iterable[RunEvent]:
        # As with non-streaming calls, this is one SSE exchange.  The caller
        # may retry only before any externally visible stream sequence exists.
        yield from self._chat_stream_once(request, self._payload(request, stream=True))

    def _chat_stream_once(
        self,
        request: ChatRequest,
        payload: dict[str, Any],
    ) -> Iterable[RunEvent]:
        response = self._open(self._request(payload, stream=True))
        text_parts: list[str] = []
        refusal_parts: list[str] = []
        annotations: list[dict[str, Any]] = []
        last_logprobs: dict[str, Any] | None = None
        reasoning_parts: list[str] = []
        native_reasoning_seen = False
        native_thinking = self.is_deepseek and request.native_fidelity
        tool_parts: dict[int, dict[str, Any]] = {}
        raw_usage: dict[str, Any] = {}
        done_received = False
        finish_reason = ""
        response_model = request.model or self.model
        response_id = ""
        system_fingerprint: str | None = None
        service_tier: str | None = None
        chat_reasoning = ChatReasoningAccumulator(self._chat_compat) if self._chat_compat else None
        try:
            content_type = _validate_chat_content_type(response)
            if content_type == "application/json" or content_type.endswith("+json"):
                data = self._read_json_response(
                    response,
                    "Chat Completions stream fallback",
                )
                parsed = self._response(data, request)
                yield from self._response_events(
                    parsed,
                    done_marker_received=False,
                    response_format="json_fallback",
                    native_fidelity=request.native_fidelity,
                )
                return
            def lines():
                while True:
                    try:
                        raw_line = response.readline()
                    except (http.client.IncompleteRead, http.client.RemoteDisconnected, OSError) as exc:
                        raise ProviderError(
                            f"Provider 流式传输中断：{type(exc).__name__}: {exc}",
                            category="stream_interrupted",
                            retryable=not (reasoning_parts or text_parts or tool_parts),
                        ) from exc
                    if not raw_line:
                        return
                    yield raw_line

            for _, _, value in iter_sse_payloads(lines()):
                if value == "[DONE]":
                    done_received = True
                    break
                if not value:
                    continue
                try:
                    data = json.loads(value)
                except json.JSONDecodeError as exc:
                    raise ProviderError(
                        "Provider 返回了畸形 SSE JSON",
                        body=safe_provider_body(value),
                    ) from exc
                if not isinstance(data, dict):
                    continue
                if self._chat_compat is not None:
                    data = chat_response_payload(data)
                if data.get("error") or data.get("success") is False:
                    message, category = _error_detail(data, "流式上游错误")
                    raise ProviderError(
                        message,
                        category=category,
                        body=safe_provider_body(data),
                    )
                response_id = str(data.get("id") or response_id)
                response_model = str(data.get("model") or response_model)
                if data.get("system_fingerprint") is not None:
                    system_fingerprint = str(data["system_fingerprint"])
                if data.get("service_tier") is not None:
                    service_tier = str(data["service_tier"])
                if isinstance(data.get("usage"), dict):
                    # SSE usage frames are cumulative snapshots, not increments.
                    snapshot = chat_usage(data["usage"])
                    if snapshot.get("total_tokens") is None and any(
                        key in snapshot and snapshot[key] != raw_usage.get(key)
                        for key in ("prompt_tokens", "completion_tokens")
                    ):
                        raw_usage["total_tokens"] = None
                    raw_usage.update(snapshot)
                choices = data.get("choices") or []
                if request.native_fidelity and (
                    not isinstance(choices, list) or len(choices) > 1 or
                    any(not isinstance(c, dict) or c.get("index", 0) != 0 for c in choices)
                ):
                    raise ProviderError("upstream_terminal_mismatch", category="invalid_response", retryable=False)
                for choice in choices:
                    if not isinstance(choice, dict):
                        continue
                    if choice.get("index", 0) != 0:
                        continue
                    finish_reason = (finish.strip() or finish_reason) if isinstance(finish := choice.get("finish_reason"), str) else finish_reason
                    delta = (checked_682 if isinstance(checked_682 := choice.get("delta"), dict) else {})
                    raw_reasoning = delta.get("reasoning_content")
                    if native_thinking and raw_reasoning is not None:
                        if not isinstance(raw_reasoning, str):
                            raise ProviderError("invalid_native_reasoning", category="invalid_response", retryable=False)
                        native_reasoning_seen = True
                    reasoning = (chat_reasoning.add(delta) if chat_reasoning is not None
                                 else raw_reasoning or "")
                    text = (delta.get("content") or "") if self.is_deepseek else chat_content_text(delta.get("content"))
                    refusal = delta.get("refusal") or ""
                    if refusal:
                        refusal_parts.append(str(refusal))
                    raw_annotations = delta.get("annotations")
                    if isinstance(raw_annotations, list):
                        annotations.extend(
                            item for item in raw_annotations if isinstance(item, dict)
                        )
                    if isinstance(choice.get("logprobs"), dict):
                        last_logprobs = choice["logprobs"]
                    if reasoning:
                        reasoning_parts.append(str(reasoning))
                        yield RunEvent(
                            type="reasoning_delta", content=str(reasoning),
                            metadata={"raw": chat_public_frame(data) if self._chat_compat or request.native_fidelity else data},
                        )
                    if text:
                        text_parts.append(str(text))
                        yield RunEvent(
                            type="text_delta",
                            content=str(text),
                            metadata={"raw": chat_public_frame(data) if self._chat_compat or request.native_fidelity else data},
                        )
                    for position, raw_call in enumerate(delta.get("tool_calls") or []):
                        if not isinstance(raw_call, dict):
                            continue
                        index = _safe_call_index(raw_call.get("index"), position)
                        part = tool_parts.setdefault(index, {"id": "", "name": ""})
                        if request.native_fidelity and raw_call.get("id") and part["id"] and raw_call["id"] != part["id"]:
                            raise ProviderError("native_call_identity_conflict", category="invalid_response", retryable=False)
                        if raw_call.get("id") and not part["id"]:
                            part["id"] = str(raw_call["id"])
                        function = (
                            (checked_721 if isinstance(checked_721 := raw_call.get("function"), dict) else {})
                        )
                        if function.get("name") and not part["name"]:
                            part["name"] = str(function["name"])
                        if "arguments" in function:
                            _merge_tool_arguments(part, function.get("arguments"))
                    legacy_function = delta.get("function_call")
                    if request.native_fidelity and isinstance(legacy_function, dict):
                        raise ProviderError("native_call_identity_missing", category="invalid_response", retryable=False)
                    if isinstance(legacy_function, dict):
                        part = tool_parts.setdefault(
                            0,
                            {"id": "function-call-0", "name": ""},
                        )
                        if legacy_function.get("name") and not part["name"]:
                            part["name"] = str(legacy_function["name"])
                        if "arguments" in legacy_function:
                            _merge_tool_arguments(
                                part,
                                legacy_function.get("arguments"),
                            )
            # A few OpenAI-compatible services close the HTTP body cleanly after
            # the final choice instead of sending the optional literal [DONE].
            # A real finish_reason is sufficient; EOF without either marker is
            # still treated as an interrupted stream.
            if not done_received and not finish_reason:
                raise ProviderError(
                    "Provider 流在收到 [DONE] 前关闭",
                    category="stream_interrupted",
                    retryable=(
                        not reasoning_parts
                        and not text_parts
                        and not tool_parts
                    ),
                )
            if not self.is_deepseek and not (finish_reason or text_parts or reasoning_parts or tool_parts or refusal_parts):
                raise ProviderError("Chat 流未返回正文、思考或工具调用", category="invalid_response")
            chat_state = chat_reasoning.state(request.model or self.model) if chat_reasoning else None
            missing_deepseek_tool_reasoning = (
                self.is_deepseek
                and bool(tool_parts)
                and not (native_reasoning_seen if native_thinking else bool(reasoning_parts))
            )
            reasoning_required_for_tools = (
                missing_deepseek_tool_reasoning and (native_thinking or self.deepseek_tool_reasoning_required)
            )
            reasoning_synthetic = not native_thinking and not reasoning_parts and not reasoning_required_for_tools
            if reasoning_synthetic:
                yield RunEvent(
                    type="reasoning_delta",
                    content=(
                        DEEPSEEK_REASONING_PLACEHOLDER
                        if self.is_deepseek else _SYNTHETIC_REASONING
                    ),
                    metadata={
                        "synthetic": True,
                        "reason": "missing_upstream_reasoning",
                    },
                )
            for index in sorted(tool_parts):
                part = tool_parts[index]
                arguments, arguments_raw, parse_error = _parse_arguments(
                    part["arguments"] if part.get("arguments_seen") else MISSING
                )
                yield RunEvent(
                    type="tool_call_start",
                    tool_call_id=part["id"] or f"tool-call-{index}",
                    tool_name=part["name"],
                    arguments=arguments,
                    metadata={
                        "index": index,
                        **(
                            {"raw_arguments": arguments_raw}
                            if arguments_raw is not None
                            else {}
                        ),
                        "parse_error": (
                            safe_parse_error(parse_error) if parse_error else None
                        ),
                        "arguments_diagnostic": (
                            tool_arguments_diagnostic(arguments_raw)
                            if parse_error
                            else None
                        ),
                        "finish_reason": finish_reason,
                    },
                    internal={"native_chat_tool_id": part["id"]} if request.native_fidelity else {},
                )
            final_usage = self._usage(raw_usage, request, {
                "text": "".join(text_parts),
                "reasoning": "".join(reasoning_parts),
                "refusal": "".join(refusal_parts),
                "tool_calls": [
                    {
                        "name": tool_parts[index]["name"],
                        "arguments": tool_parts[index]["arguments"],
                    }
                    for index in sorted(tool_parts)
                ],
            })
            yield RunEvent(type="usage", usage=final_usage.to_dict())
            yield RunEvent(
                type="done",
                usage=final_usage.to_dict(),
                metadata={
                    "finish_reason": finish_reason,
                    "done_marker_received": done_received,
                    "model": response_model,
                    "response_id": response_id,
                    "refusal": "".join(refusal_parts) or None,
                    "annotations": annotations,
                    "logprobs": last_logprobs,
                    "system_fingerprint": system_fingerprint,
                    "service_tier": service_tier,
                    "reasoning_synthetic": reasoning_synthetic,
                    "chat_adapter_vendor": (
                        "deepseek" if self.is_deepseek else None
                    ),
                    "reasoning_required_for_tools": reasoning_required_for_tools,
                },
                internal={CHAT_RAW_STATE_KEY: chat_state,
                          "native_chat_reasoning_empty": native_reasoning_seen and not reasoning_parts},
            )
        finally:
            response.close()
