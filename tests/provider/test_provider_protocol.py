from __future__ import annotations

from typing import Any

from provider.protocol.models import KemoResponse

from tests.type_assertions import http_headers, require_type

from tests.type_assertions import require_present

import io
import hashlib
import http.client
import json
import os
import tempfile
import unittest
import urllib.error
import urllib.request
from pathlib import Path
from unittest.mock import patch

from pydantic import ValidationError

from events import RunEvent
from provider.adapters.compat_inbound import _content_blocks
from provider.adapters.compat import (
    chat_request_to_kemo,
    chat_response_to_kemo,
    chat_stream_to_protocol,
    kemo_request_to_chat,
    kemo_response_to_chat,
)
from provider.adapters.gateway import KemoGatewayAdapter
from provider.openai_chat import OpenAIChatTransport, _error_detail
from provider.chat_deepseek import DEEPSEEK_REASONING_PLACEHOLDER
from provider.protocol.diagnostics import (
    incomplete_retry_metadata,
    safe_provider_body,
    safe_provider_message,
    sanitize_provider_diagnostic,
)
from provider.protocol.enums import (
    MessagePhase,
    MessageRole,
    ResponseStatus,
    StreamEventType,
)
from provider.protocol.errors import (
    CapabilityError,
    ProtocolValidationError,
    StreamProtocolError,
)
from provider.protocol.models import (
    AudioContent,
    EmbeddingInput,
    EmbeddingRequest,
    ImageContent,
    JsonContent,
    KemoRequest,
    KemoResponse,
    Measurement,
    MessageItem,
    ModelCapabilities,
    ProviderState,
    ReasoningConfig,
    ReasoningItem,
    RerankDocument,
    RerankRequest,
    TextContent,
    ToolCallItem,
    ToolResultItem,
    Usage,
    text_from_content,
)
from provider.protocol.serialization import parse_request, parse_response, to_json_bytes
from provider.protocol.streaming import (
    MessageItemStart,
    ProviderStreamEvent,
    StreamSequenceGuard,
    encode_sse,
    parse_sse_events,
)
from provider.protocol.validation import validate_request
from provider.tool_arguments import parse_tool_arguments
from provider.schema import (
    ChatRequest,
    ChatResponse,
    ProviderError,
    ToolCall,
    Usage as ChatUsage,
)
from run.engine import handle_request, iter_request_events
from run.cards import CardStore
from run.conversation import (
    events_for_protocol_response,
    run_events_for_protocol_event,
)


def make_request(*, stream: bool = True) -> KemoRequest:
    return KemoRequest(
        protocol_version="2.0",
        request_id="req_test",
        model="gateway/test",
        stream=stream,
        system_prompt="system",
        input=[
            MessageItem(
                id="msg_user",
                role=MessageRole.USER,
                content=[
                    TextContent(text="look"),
                    ImageContent(asset_id="asset_image", mime_type="image/png"),
                    JsonContent(data={"mode": "detail"}),
                ],
            )
        ],
        metadata={"session_id": "s1"},
    )


def make_response(
    request: KemoRequest, *, response_id: str = "resp_test"
) -> KemoResponse:
    return KemoResponse(
        protocol_version="2.0",
        id=response_id,
        request_id=request.request_id,
        status=ResponseStatus.COMPLETED,
        model=request.model,
        output=[
            ReasoningItem(id="rs_answer", summary="checked"),
            MessageItem.text(
                MessageRole.ASSISTANT,
                "answer",
                phase=MessagePhase.FINAL_ANSWER,
                item_id="msg_answer",
            ),
        ],
        usage=Usage(
            input_tokens=10,
            cached_input_tokens=3,
            output_tokens=4,
            reasoning_tokens=2,
            total_tokens=14,
            measurement=Measurement.model_validate({
                            'mode': "gateway",
                            'exact': True,
                            'exact_fields': ["input_tokens", "output_tokens", "total_tokens"],
                        }),
        ),
    )


class FakeHTTPResponse:
    def __init__(
        self,
        payload: bytes,
        *,
        content_type: str | None = None,
    ) -> None:
        self._stream = io.BytesIO(payload)
        self.closed = False
        self.headers = (
            {"Content-Type": content_type}
            if content_type is not None
            else {}
        )

    def read(self) -> bytes:
        return self._stream.read()

    def readline(self) -> bytes:
        return self._stream.readline()

    def close(self) -> None:
        self.closed = True

    def __enter__(self) -> "FakeHTTPResponse":
        return self

    def __exit__(self, *_args) -> None:
        self.close()


class InterruptedHTTPResponse(FakeHTTPResponse):
    def __init__(self, payload: bytes = b"") -> None:
        super().__init__(payload, content_type="text/event-stream")

    def readline(self) -> bytes:
        if self._stream.tell() < len(self._stream.getvalue()):
            return super().readline()
        raise http.client.RemoteDisconnected("test stream disconnected")


class NativeProvider:
    def __init__(self, *, stream: bool = False) -> None:
        self.requests: list[KemoRequest] = []
        self.use_stream = stream

    def create(self, request: KemoRequest) -> KemoResponse:
        self.requests.append(request)
        return make_response(request, response_id=f"resp_{len(self.requests)}")

    def capabilities(self, model: str) -> ModelCapabilities:
        return ModelCapabilities(
            protocol_version="2.0",
            model=model,
            provider_id="test",
            provider_model="model",
            input_modalities=["text", "image"],
            output_modalities=["text"],
        )

    def stream(self, request: KemoRequest):
        self.requests.append(request)
        response = make_response(request, response_id=f"resp_{len(self.requests)}")
        yield ProviderStreamEvent(
            type=StreamEventType.RESPONSE_CREATED,
            sequence=0,
            request_id=request.request_id,
            response_id=response.id,
        )
        yield ProviderStreamEvent(
            type=StreamEventType.OUTPUT_TEXT_DELTA,
            sequence=1,
            previous_sequence=0,
            request_id=request.request_id,
            response_id=response.id,
            item_id="msg_answer",
            content_index=0,
            delta="answer",
        )
        yield ProviderStreamEvent(
            type=StreamEventType.USAGE_UPDATED,
            sequence=2,
            previous_sequence=1,
            request_id=request.request_id,
            response_id=response.id,
            usage=response.usage,
        )
        yield ProviderStreamEvent(
            type=StreamEventType.RESPONSE_COMPLETED,
            sequence=3,
            previous_sequence=2,
            request_id=request.request_id,
            response_id=response.id,
            response=response,
        )


class ChatOnlyProvider:
    def __init__(self) -> None:
        self.requests: list[ChatRequest] = []

    def chat(self, request: ChatRequest) -> ChatResponse:
        self.requests.append(request)
        return ChatResponse(
            text="legacy",
            model=request.model,
            usage=ChatUsage(2, 1, 3, source="mock"),
        )

    def chat_stream(self, request: ChatRequest):
        self.requests.append(request)
        yield RunEvent(type="text_delta", content="legacy")
        yield RunEvent(
            type="usage",
            usage={"prompt_tokens": 2, "completion_tokens": 1, "total_tokens": 3},
        )
        yield RunEvent(
            type="done",
            usage={"prompt_tokens": 2, "completion_tokens": 1, "total_tokens": 3},
        )


class UnifiedProtocolTests(unittest.TestCase):
    def make_root(
        self, *, stream: bool = False
    ) -> tuple[tempfile.TemporaryDirectory[str], Path]:
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        root = Path(temporary.name)
        (root / "config").mkdir()
        (root / "users" / "alice" / "history").mkdir(parents=True)
        (root / "config" / "global_config.yaml").write_text(
            json.dumps({"tools": {"enabled": False}}), "utf-8"
        )
        (root / "users" / "alice" / "user_config.yaml").write_text(
            json.dumps(
                {
                    "schema_version": 1,
                    "provider": {
                        "type": "kemo",
                        "base_url": "http://127.0.0.1:1",
                        "api_key_env": "KEMO_API_KEY",
                        "model": "gateway/test",
                        "stream": stream,
                    },
                }
            ),
            "utf-8",
        )
        return temporary, root

    def test_incomplete_retry_classification_prioritizes_deterministic_reasons(
        self,
    ) -> None:
        for details in (
            {"reason": "output_truncated"},
            {"reason": "content_filtered"},
            {"reason": "cancelled"},
            {"reason": "incomplete", "finish_reason": "length"},
            {"reason": "incomplete", "finish_reason": "max_tokens"},
            {"reason": "incomplete", "finish_reason": "content_filter"},
        ):
            with self.subTest(details=details):
                decision = incomplete_retry_metadata(
                    {
                        **details,
                        "category": "upstream_error",
                        "status_code": 503,
                        "retryable": True,
                    }
                )
                self.assertFalse(decision["retryable"])

        self.assertTrue(
            incomplete_retry_metadata({"reason": "empty_output"})["retryable"]
        )
        self.assertTrue(
            incomplete_retry_metadata(
                {"reason": "output_truncated"},
                allow_output_truncated_retry=True,
            )["retryable"]
        )
        self.assertFalse(
            incomplete_retry_metadata(
                {
                    "reason": "output_truncated",
                    "category": "auth_error",
                    "status_code": 401,
                },
                allow_output_truncated_retry=True,
            )["retryable"]
        )
        self.assertTrue(
            incomplete_retry_metadata(
                {"reason": "output_truncated"},
                fallback_category="output_truncated",
                allow_output_truncated_retry=True,
            )["retryable"]
        )
        self.assertFalse(
            incomplete_retry_metadata(
                {"reason": "empty_output", "retryable": False}
            )["retryable"]
        )
        fallbacks: tuple[dict[str, Any], ...] = (
            {"fallback_category": "content_filter"},
            {"fallback_code": "invalid_request"},
            {"fallback_status_code": 400},
        )
        for fallback in fallbacks:
            with self.subTest(fallback=fallback):
                decision = incomplete_retry_metadata(
                    {},
                    fallback_retryable=True,
                    **fallback,
                )
                self.assertFalse(decision["retryable"])

        contradictory_details = incomplete_retry_metadata(
            {
                "reason": "empty_output",
                "category": "upstream_error",
                "status_code": 503,
                "retryable": True,
            },
            fallback_retryable=True,
            fallback_category="content_filter",
            fallback_code="invalid_request",
            fallback_status_code=400,
        )
        self.assertFalse(contradictory_details["retryable"])

    def test_chat_stream_usage_promotes_cache_and_reasoning_fields(self) -> None:
        request = KemoRequest(
            protocol_version="2.0",
            request_id="req_cache",
            model="chat-model",
            stream=True,
            system_prompt="system",
            input=[],
        )
        events = [
            RunEvent(
                type="usage",
                usage={
                    "prompt_tokens": 100,
                    "completion_tokens": 4,
                    "total_tokens": 104,
                    "prompt_tokens_details": {"cached_tokens": 60},
                    "completion_tokens_details": {"reasoning_tokens": 3},
                },
            ),
            RunEvent(type="done"),
        ]

        converted = list(chat_stream_to_protocol(events, request))
        usage_event = next(
            event for event in converted if event.type == StreamEventType.USAGE_UPDATED
        )
        self.assertEqual(require_present(usage_event.usage).cached_input_tokens, 60)
        self.assertEqual(require_present(usage_event.usage).reasoning_tokens, 3)
        completed = converted[-1]
        self.assertEqual(require_present(completed.response).usage.cached_input_tokens, 60)

    def test_chat_stream_usage_promotes_prompt_cache_hit_alias(self) -> None:
        request = KemoRequest(
            protocol_version="2.0",
            request_id="req_cache_alias",
            model="chat-model",
            stream=True,
            system_prompt="system",
            input=[],
        )
        events = [
            RunEvent(
                type="usage",
                usage={
                    "prompt_tokens": 8,
                    "completion_tokens": 1,
                    "prompt_cache_hit_tokens": 5,
                },
            ),
            RunEvent(type="done"),
        ]

        converted = list(chat_stream_to_protocol(events, request))
        usage_event = next(
            event for event in converted if event.type == StreamEventType.USAGE_UPDATED
        )
        self.assertEqual(require_present(usage_event.usage).cached_input_tokens, 5)

    def test_chat_truncated_tool_call_is_incomplete_and_not_executable(self) -> None:
        request = make_request(stream=False)
        response = ChatResponse(
            text="先查询历史",
            tool_calls=[
                ToolCall(
                    id="call_truncated",
                    name="history_search",
                    arguments={},
                    arguments_raw='{"query":"unfinished',
                    parse_error={"message": "Unterminated string"},
                )
            ],
            finish_reason="length",
            model=request.model,
        )

        converted = chat_response_to_kemo(response, request)

        self.assertEqual(converted.status, ResponseStatus.INCOMPLETE)
        self.assertEqual(require_present(converted.incomplete_details)["reason"], "output_truncated")
        self.assertEqual(require_present(converted.incomplete_details).details["finish_reason"], "length")
        serialized_details = json.dumps(
            require_present(converted.incomplete_details).model_dump(mode="json"),
            ensure_ascii=False,
        )
        self.assertNotIn("arguments_raw", serialized_details)
        self.assertNotIn('{"query":"unfinished', serialized_details)
        self.assertTrue(
            require_present(converted.incomplete_details).details["invalid_tool_calls"][0][
                "arguments_diagnostic"
            ]["content_omitted"]
        )
        self.assertFalse(
            any(isinstance(item, ToolCallItem) for item in converted.output)
        )

    def test_chat_stream_length_does_not_publish_completed_tool_call(self) -> None:
        request = make_request(stream=True)
        converted = list(
            chat_stream_to_protocol(
                [
                    RunEvent(
                        type="tool_call_start",
                        tool_call_id="call_1",
                        tool_name="history_search",
                        arguments={"query": "safe"},
                        metadata={
                            "raw_arguments": '{"query":"safe"}',
                            "finish_reason": "length",
                        },
                    ),
                    RunEvent(type="done", metadata={"finish_reason": "length"}),
                ],
                request,
            )
        )

        self.assertFalse(
            any(
                event.type == StreamEventType.TOOL_CALL_COMPLETED
                for event in converted
            )
        )
        terminal = converted[-1]
        self.assertEqual(terminal.type, StreamEventType.RESPONSE_INCOMPLETE)
        self.assertEqual(require_present(terminal.response).status, ResponseStatus.INCOMPLETE)
        self.assertEqual(
            require_present(require_present(terminal.response).incomplete_details).details["finish_reason"], "length"
        )
        runtime_terminal = list(run_events_for_protocol_event(terminal))
        self.assertEqual(runtime_terminal[0].type, "error")
        self.assertEqual(
            runtime_terminal[0].error["exception_type"],
            "ProviderResponseIncomplete",
        )
        self.assertEqual(runtime_terminal[0].error["stop_reason"], "output_truncated")

    def test_kemo_parse_error_tool_call_is_rejected_before_runtime(self) -> None:
        request = make_request(stream=False)
        response = KemoResponse(
            protocol_version="2.0",
            request_id=request.request_id,
            status=ResponseStatus.REQUIRES_ACTION,
            model=request.model,
            output=[
                ToolCallItem(
                    id="call_item_bad",
                    call_id="callid_bad",
                    name="history_search",
                    arguments={},
                    arguments_raw='{"authorization":"Bearer provider-secret',
                    parse_error={"message": "provider-secret"},
                )
            ],
        )

        events = list(events_for_protocol_response(response))

        self.assertEqual([event.type for event in events], ["error"])
        self.assertEqual(
            events[0].error["exception_type"], "ProviderToolArgumentsError"
        )
        serialized_error = json.dumps(events[0].error, ensure_ascii=False)
        self.assertNotIn("provider-secret", serialized_error)
        self.assertNotIn("arguments_raw", serialized_error)

    def test_provider_response_diagnostic_omits_raw_tool_arguments(self) -> None:
        request = make_request(stream=False)
        response = KemoResponse(
            protocol_version="2.0",
            request_id=request.request_id,
            status=ResponseStatus.REQUIRES_ACTION,
            model=request.model,
            output=[
                ToolCallItem(
                    id="call_item_safe",
                    call_id="callid_safe",
                    name="history_search",
                    arguments={"query": "safe"},
                    arguments_raw="RAW_PROVIDER_ARGUMENT_MARKER",
                )
            ],
        )

        events = list(events_for_protocol_response(response))
        terminal = events[-1]
        serialized = json.dumps(terminal.metadata["provider_response"])
        durable = terminal.internal["provider_response"]

        self.assertEqual(terminal.type, "done")
        self.assertNotIn("RAW_PROVIDER_ARGUMENT_MARKER", serialized)
        self.assertNotIn("arguments_raw", serialized)
        self.assertIn("arguments_diagnostic", serialized)
        self.assertEqual(durable["output"][0]["type"], "tool_call")
        self.assertEqual(durable["output"][0]["call_id"], "callid_safe")
        self.assertEqual(durable["output"][0]["name"], "history_search")
        self.assertNotIn("internal", terminal.to_dict())

    def test_long_provider_diagnostic_cannot_truncate_durable_tool_call(self) -> None:
        request = make_request(stream=False)
        response = KemoResponse(
            protocol_version="2.0",
            request_id=request.request_id,
            status=ResponseStatus.REQUIRES_ACTION,
            model=request.model,
            output=[
                ReasoningItem(id="rs_long", content="R" * 12_000),
                ToolCallItem(
                    id="call_item_after_long_text",
                    call_id="callid_after_long_text",
                    name="file",
                    arguments={"action": "stat", "path": "safe.txt"},
                ),
            ],
        )

        terminal = list(events_for_protocol_response(response))[-1]
        public_serialized = json.dumps(
            terminal.metadata["provider_response"], ensure_ascii=False
        )
        durable_call = terminal.internal["provider_response"]["output"][-1]

        self.assertIn("诊断内容已截断", public_serialized)
        self.assertEqual(durable_call["type"], "tool_call")
        self.assertEqual(durable_call["call_id"], "callid_after_long_text")
        self.assertEqual(durable_call["name"], "file")
        self.assertEqual(durable_call["arguments"]["action"], "stat")
        self.assertNotIn("internal", terminal.to_dict())

    def test_credential_shaped_provider_state_is_omitted_from_durable_history(self) -> None:
        request = make_request(stream=False)
        response = KemoResponse(
            protocol_version="2.0",
            request_id=request.request_id,
            status=ResponseStatus.COMPLETED,
            model=request.model,
            output=[
                ReasoningItem(
                    id="rs_secret_state",
                    content="safe reasoning",
                    provider_state=ProviderState(
                        kind="opaque",
                        data="Bearer provider-secret",
                        provider="gateway",
                    ),
                )
            ],
        )

        terminal = list(events_for_protocol_response(response))[-1]
        durable_output = terminal.internal["provider_response"]["output"]

        self.assertEqual(durable_output[0]["type"], "reasoning")
        self.assertNotIn("provider_state", durable_output[0])
        self.assertNotIn("provider-secret", json.dumps(durable_output, ensure_ascii=False))

    def test_stream_terminal_keeps_durable_tool_call_for_history(self) -> None:
        request = make_request(stream=True)
        response = KemoResponse(
            protocol_version="2.0",
            request_id=request.request_id,
            status=ResponseStatus.REQUIRES_ACTION,
            model=request.model,
            output=[
                ReasoningItem(id="rs_stream_long", content="S" * 12_000),
                ToolCallItem(
                    id="call_item_stream",
                    call_id="callid_stream",
                    name="file",
                    arguments={"action": "stat", "path": "safe.txt"},
                ),
            ],
        )
        protocol_terminal = ProviderStreamEvent(
            type=StreamEventType.RESPONSE_COMPLETED,
            sequence=9,
            previous_sequence=8,
            request_id=request.request_id,
            response_id=response.id,
            response=response,
        )

        terminal = list(run_events_for_protocol_event(protocol_terminal))[-1]
        durable_call = terminal.internal["provider_response"]["output"][-1]

        self.assertEqual(terminal.type, "done")
        self.assertEqual(durable_call["type"], "tool_call")
        self.assertEqual(durable_call["call_id"], "callid_stream")
        self.assertEqual(durable_call["name"], "file")
        self.assertNotIn("internal", terminal.to_dict())

    def test_arguments_diagnostic_cannot_override_redacted_arguments(self) -> None:
        secret = "OPAQUE_PROVIDER_ARGUMENT_SECRET"
        sanitized = sanitize_provider_diagnostic(
            {
                "arguments": {"value": secret},
                "arguments_diagnostic": {
                    "available": True,
                    "length": len(secret),
                    "content_omitted": False,
                    "preview": secret,
                },
            }
        )

        serialized = json.dumps(sanitized, ensure_ascii=False)
        self.assertNotIn(secret, serialized)
        self.assertNotIn("preview", serialized)
        self.assertTrue(sanitized["arguments_diagnostic"]["content_omitted"])

    def test_provider_error_body_is_bounded_and_redacted(self) -> None:
        secret = "RAW_TOOL_ARGUMENT_SECRET"
        raw_body = (
            '{"tool_calls":[{"function":{"arguments":"'
            + secret
            + '"}}]}'
        )
        raw_summary = safe_provider_body(raw_body.encode("utf-8"))
        self.assertEqual(raw_summary["payload_type"], "bytes")
        self.assertTrue(raw_summary["content_omitted"])
        self.assertNotIn(secret, json.dumps(raw_summary, ensure_ascii=False))

        structured = safe_provider_body(
            {
                "error": {"message": "upstream failed"},
                "tool_calls": [
                    {"function": {"arguments": secret}},
                ],
            }
        )
        serialized = json.dumps(structured, ensure_ascii=False)
        self.assertIn("upstream failed", serialized)
        self.assertNotIn(secret, serialized)
        self.assertIn("arguments_diagnostic", serialized)

        nested_secret = "NESTED_TOOL_ARGUMENT_SECRET"
        nested = safe_provider_body(
            {
                "error": {
                    "message": (
                        '{"tool_calls":[{"function":{"arguments":"'
                        + nested_secret
                        + '"}}]}'
                    )
                }
            }
        )
        self.assertNotIn(nested_secret, json.dumps(nested, ensure_ascii=False))
        self.assertEqual(nested["error"]["message"], "Provider 错误信息已省略")

    def test_provider_messages_preserve_short_errors_without_echoing_payloads(self) -> None:
        self.assertEqual(
            _error_detail({"error": {"message": "upstream failed"}}, "fallback"),
            ("upstream failed", "provider_error"),
        )

        tool_payload = '{"tool_calls":[{"function":{"arguments":"SECRET"}}]}'
        message, _ = _error_detail(
            {"error": {"message": tool_payload}},
            "safe fallback",
        )
        self.assertEqual(message, "safe fallback")
        self.assertNotIn("SECRET", message)

        credential_message = "password=supersecret Bearer abc123 token=opaque"
        sanitized = safe_provider_message(credential_message, "safe fallback")
        self.assertNotIn("supersecret", sanitized)
        self.assertNotIn("abc123", sanitized)
        self.assertNotIn("opaque", sanitized)

    def test_provider_diagnostics_redact_prefixed_json_and_token_aliases(self) -> None:
        for message, secret in (
            ('upstream error: {"api_key":"PREFIXED_API_SECRET"}', "PREFIXED_API_SECRET"),
            ('gateway: {"authToken":"PREFIXED_AUTH_SECRET"}', "PREFIXED_AUTH_SECRET"),
        ):
            sanitized = safe_provider_message(message, "safe fallback")
            self.assertEqual(sanitized, "safe fallback")
            self.assertNotIn(secret, sanitized)

        structured = sanitize_provider_diagnostic(
            {
                "authToken": "AUTH_TOKEN_SECRET",
                "id_token": "ID_TOKEN_SECRET",
                "secret_key": "SECRET_KEY_SECRET",
                "authorization_token": "AUTHORIZATION_TOKEN_SECRET",
            }
        )
        self.assertEqual(
            structured,
            {
                "authToken": "***",
                "id_token": "***",
                "secret_key": "***",
                "authorization_token": "***",
            },
        )

    def test_provider_diagnostic_depth_and_collection_limits_are_bounded(self) -> None:
        nested: dict[str, object] = {"value": "leaf"}
        for _ in range(1200):
            nested = {"next": nested}
        sanitized = safe_provider_body(nested)
        serialized = json.dumps(sanitized, ensure_ascii=False)
        self.assertIn("diagnostic_limit", serialized)
        self.assertLess(len(serialized), 10000)

        wide = {f"field_{index}": index for index in range(5000)}
        bounded = safe_provider_body(wide)
        self.assertIn("_omitted_items", bounded)

    def test_provider_diagnostics_bound_large_strings_and_recursion(self) -> None:
        bounded = safe_provider_body({"payload": "x" * 5_000_000})
        serialized = json.dumps(bounded, ensure_ascii=False)
        self.assertLess(len(serialized), 10000)
        self.assertIn("诊断内容已截断", serialized)
        self.assertEqual(
            safe_provider_message("[" * 8192, "safe fallback"),
            "safe fallback",
        )

    def test_provider_tool_argument_parser_handles_deep_and_oversized_values(self) -> None:
        deep = parse_tool_arguments("[" * 8000 + "0" + "]" * 8000)
        self.assertEqual(require_present(deep.parse_error)["kind"], "invalid_json")
        oversized = parse_tool_arguments({"payload": "x" * 1_100_000})
        self.assertEqual(require_present(oversized.parse_error)["kind"], "arguments_too_large")

    def test_provider_tool_argument_parser_rejects_oversized_valid_prefix(self) -> None:
        prefix = '{"x":1}'
        oversized = prefix + (" " * (1024 * 1024 - len(prefix))) + "TRAILING"

        parsed = parse_tool_arguments(oversized)

        self.assertEqual(parsed.arguments, {})
        self.assertEqual(require_present(parsed.parse_error)["kind"], "arguments_too_large")
        self.assertIsNone(parsed.arguments_raw)

    def test_provider_tool_argument_parser_enforces_strict_json_contract(self) -> None:
        wrapper_bytes = len('{"x":""}'.encode("utf-8"))
        boundary = '{"x":"' + ("a" * (1024 * 1024 - wrapper_bytes)) + '"}'
        accepted = parse_tool_arguments(boundary)
        self.assertIsNone(accepted.parse_error)
        self.assertEqual(len(require_present(accepted.arguments_raw).encode("utf-8")), 1024 * 1024)

        over = parse_tool_arguments(boundary[:-2] + 'a"}')
        self.assertEqual(require_present(over.parse_error)["kind"], "arguments_too_large")
        self.assertEqual(
            require_present(parse_tool_arguments('{"x":1,"x":2}').parse_error)["kind"],
            "duplicate_key",
        )
        self.assertEqual(
            require_present(parse_tool_arguments('{"x":Infinity}').parse_error)["kind"],
            "non_finite_number",
        )
        self.assertEqual(
            require_present(parse_tool_arguments({"x": float("nan")}).parse_error)["kind"],
            "non_finite_number",
        )

        deep: dict[str, object] = {"leaf": True}
        for _ in range(65):
            deep = {"next": deep}
        self.assertEqual(
            require_present(parse_tool_arguments(deep).parse_error)["kind"],
            "arguments_too_complex",
        )

    def test_gateway_http_error_message_is_sanitized(self) -> None:
        adapter = KemoGatewayAdapter(
            {
                "base_url": "https://gateway.test/v1",
                "api_key": "secret",
                "model": "m",
            }
        )
        request = urllib.request.Request("https://gateway.test/v1/model/responses")

        def raise_http_error(payload: bytes) -> ProviderError:
            error = urllib.error.HTTPError(
                request.full_url,
                400,
                "bad request",
                http_headers({}),
                io.BytesIO(payload),
            )
            with patch(
                "provider.adapters.gateway.urllib.request.urlopen",
                side_effect=error,
            ):
                with self.assertRaises(ProviderError) as raised:
                    adapter._open(request)
            return raised.exception

        ordinary = raise_http_error(b'{"error":{"message":"upstream failed"}}')
        self.assertEqual(str(ordinary), "upstream failed")

        secret = "GATEWAY_TOOL_SECRET"
        malformed = raise_http_error(
            (
                '{"error":{"message":"{\\"tool_calls\\":[{'
                '\\"function\\":{\\"arguments\\":\\"'
                + secret
                + '\\"}}]}"}}'
            ).encode("utf-8")
        )
        self.assertEqual(str(malformed), "Kemo gateway HTTP 400")
        self.assertNotIn(secret, str(malformed))
        self.assertNotIn(secret, json.dumps(malformed.body, ensure_ascii=False))

    def test_json_roundtrip_and_protocol_version_validation(self) -> None:
        request = make_request()
        parsed = parse_request(to_json_bytes(request))
        self.assertEqual(parsed, request)
        response = make_response(request)
        self.assertEqual(parse_response(to_json_bytes(response)), response)
        invalid = request.model_dump(mode="json")
        invalid["protocol_version"] = "2.1"
        with self.assertRaises(ProtocolValidationError):
            parse_request(invalid)

    def test_gateway_nullable_created_at_and_extensible_incomplete_details_parse(
        self,
    ) -> None:
        request = make_request(stream=False)
        payload = make_response(request).model_dump(mode="json")
        payload["output"][0]["created_at"] = None
        payload["status"] = "incomplete"
        payload["incomplete_details"] = {
            "reason": "other",
            "details": {
                "provider_reason": "provider_timeout",
                "retry_after_ms": 1200,
                "provider_code": "UPSTREAM_BUSY",
            },
        }
        parsed = parse_response(payload)
        self.assertIsNone(parsed.output[0].created_at)
        self.assertEqual(require_present(parsed.incomplete_details).details["retry_after_ms"], 1200)
        self.assertEqual(
            require_present(parsed.incomplete_details).details["provider_code"], "UPSTREAM_BUSY"
        )

    def test_ids_tool_linkage_and_asset_path_are_strict(self) -> None:
        with self.assertRaises(ValidationError):
            ImageContent(asset_id="C:\\secret\\image.png")
        call = ToolCallItem(
            id="call_item", call_id="callid_1", name="lookup", arguments={"q": "x"}
        )
        result = ToolResultItem(
            id="result_item",
            call_id="callid_1",
            name="lookup",
            content=[JsonContent(data={"ok": True})],
        )
        request = KemoRequest(
            protocol_version="2.0",
            request_id="req_linkage",
            model="gateway/test",
            system_prompt="",
            input=[call, result],
        )
        self.assertIs(validate_request(request), request)
        invalid_name = request.model_copy(
            update={
                "input": [
                    call,
                    result.model_copy(update={"name": "other"}),
                ]
            }
        )
        with self.assertRaisesRegex(Exception, "不一致"):
            validate_request(invalid_name)
        with self.assertRaises(ValidationError):
            KemoRequest(
                protocol_version="2.0",
                request_id="req_duplicate_items",
                model="gateway/test",
                system_prompt="",
                input=[
                    MessageItem.text("user", "a", item_id="msg_same"),
                    MessageItem.text("assistant", "b", item_id="msg_same"),
                ],
            )

    def test_sse_roundtrip_sequence_dedup_and_terminal_guard(self) -> None:
        request = make_request()
        response = make_response(request)
        events = [
            ProviderStreamEvent(
                type=StreamEventType.RESPONSE_CREATED,
                event_id="evt_0",
                sequence=0,
                request_id=request.request_id,
                response_id=response.id,
            ),
            ProviderStreamEvent(
                type=StreamEventType.RESPONSE_COMPLETED,
                event_id="evt_1",
                sequence=1,
                previous_sequence=0,
                request_id=request.request_id,
                response_id=response.id,
                response=response,
            ),
        ]
        payload = b"".join(encode_sse(event) for event in events)
        parsed = list(parse_sse_events(payload.splitlines(keepends=True)))
        self.assertEqual([event.event_id for event in parsed], ["evt_0", "evt_1"])
        guard = StreamSequenceGuard()
        self.assertTrue(guard.accept(parsed[0]))
        self.assertFalse(guard.accept(parsed[0]))
        self.assertTrue(guard.accept(parsed[1]))
        after = ProviderStreamEvent(
            type=StreamEventType.USAGE_UPDATED,
            sequence=2,
            previous_sequence=1,
            request_id=request.request_id,
            response_id=response.id,
            usage=response.usage,
        )
        with self.assertRaises(StreamProtocolError):
            guard.accept(after)
        gap_guard = StreamSequenceGuard()
        with self.assertRaises(StreamProtocolError):
            gap_guard.accept(parsed[1])

    def test_stream_guard_isolates_text_blocks_and_rejects_delta_after_done(self) -> None:
        guard = StreamSequenceGuard()
        response_id = "resp_block_guard"
        request_id = "req_block_guard"

        def event(sequence: int, event_type, **kwargs):
            return ProviderStreamEvent(
                type=event_type,
                event_id=f"evt_block_{sequence}",
                sequence=sequence,
                previous_sequence=None if sequence == 0 else sequence - 1,
                request_id=request_id,
                response_id=response_id,
                **kwargs,
            )

        frames = [
            event(0, StreamEventType.RESPONSE_CREATED),
            event(
                1,
                StreamEventType.OUTPUT_ITEM_ADDED,
                item_id="msg_first",
                item=MessageItemStart(
                    id="msg_first", phase=MessagePhase.FINAL_ANSWER
                ),
            ),
            event(
                2,
                StreamEventType.OUTPUT_TEXT_DELTA,
                item_id="msg_first",
                content_index=0,
                delta="一",
            ),
            event(
                3,
                StreamEventType.OUTPUT_TEXT_DONE,
                item_id="msg_first",
                content_index=0,
                text="一",
            ),
            event(
                4,
                StreamEventType.OUTPUT_ITEM_ADDED,
                item_id="msg_second",
                item=MessageItemStart(
                    id="msg_second", phase=MessagePhase.FINAL_ANSWER
                ),
            ),
            event(
                5,
                StreamEventType.OUTPUT_TEXT_DELTA,
                item_id="msg_second",
                content_index=0,
                delta="二",
            ),
            event(
                6,
                StreamEventType.OUTPUT_TEXT_DONE,
                item_id="msg_second",
                content_index=0,
                text="二",
            ),
        ]
        self.assertTrue(all(guard.accept(frame) for frame in frames))

        with self.assertRaisesRegex(StreamProtocolError, "done 后"):
            guard.accept(
                event(
                    7,
                    StreamEventType.OUTPUT_TEXT_DELTA,
                    item_id="msg_second",
                    content_index=0,
                    delta="!",
                )
            )

        double_done_guard = StreamSequenceGuard()
        for frame in frames[:4]:
            self.assertTrue(double_done_guard.accept(frame))
        with self.assertRaisesRegex(StreamProtocolError, "不得重复"):
            double_done_guard.accept(
                event(
                    4,
                    StreamEventType.OUTPUT_TEXT_DONE,
                    item_id="msg_first",
                    content_index=0,
                    text="一",
                )
            )

    def test_stream_guard_rejects_cross_response_continuation(self) -> None:
        guard = StreamSequenceGuard()
        first = ProviderStreamEvent(
            type=StreamEventType.RESPONSE_CREATED,
            event_id="evt_identity_0",
            sequence=0,
            request_id="req_identity",
            response_id="resp_identity_a",
        )
        self.assertTrue(guard.accept(first))
        with self.assertRaisesRegex(StreamProtocolError, "必须保持不变"):
            guard.accept(
                ProviderStreamEvent(
                    type=StreamEventType.RESPONSE_CREATED,
                    event_id="evt_identity_1",
                    sequence=0,
                    request_id="req_identity",
                    response_id="resp_identity_b",
                )
            )

    def test_chat_bridge_mapping_and_multimodal_capability_error(self) -> None:
        chat = ChatRequest(
            model="test",
            stream=False,
            messages=[
                {"role": "system", "content": "system"},
                {
                    "role": "user",
                    "content": [
                        {"type": "text", "text": "look"},
                        {
                            "type": "image_url",
                            "image_url": {
                                "url": "https://example.test/a.png",
                                "detail": "low",
                            },
                        },
                    ],
                },
                {
                    "role": "assistant",
                    "content": None,
                    "tool_calls": [
                        {
                            "id": "call_1",
                            "type": "function",
                            "function": {"name": "lookup", "arguments": '{"q":"x"}'},
                        }
                    ],
                },
                {
                    "role": "tool",
                    "tool_call_id": "call_1",
                    "name": "lookup",
                    "content": "ok",
                },
            ],
        )
        request = chat_request_to_kemo(chat)
        self.assertIsNone(request.reasoning)
        restored = kemo_request_to_chat(request)
        self.assertNotIn("reasoning_effort", restored.extra)
        self.assertEqual(restored.messages[0]["role"], "system")
        self.assertEqual(restored.messages[1]["content"][1]["type"], "image_url")
        restored_call_id = restored.messages[-1]["tool_call_id"]
        self.assertTrue(restored_call_id.startswith("callid_"))
        self.assertEqual(
            restored.messages[-2]["tool_calls"][0]["id"], restored_call_id
        )
        response = make_response(request)
        self.assertEqual(kemo_response_to_chat(response).text, "answer")

        unsupported = KemoRequest.model_validate({
                          'protocol_version': "2.0",
                          'request_id': "req_chat_unsupported",
                          'model': "chat-only",
                          'system_prompt': "",
                          'input': [
                MessageItem(
                    id="msg_audio",
                    role=MessageRole.USER,
                    content=[
                        AudioContent(asset_id="asset_audio", mime_type="audio/wav")
                    ],
                )
            ],
                      })
        with self.assertRaises(CapabilityError):
            kemo_request_to_chat(unsupported)

    def test_chat_bridge_skips_legacy_empty_native_reasoning(self) -> None:
        chat = ChatRequest(
            model="test",
            messages=[
                {
                    "role": "assistant",
                    "content": "legacy answer",
                    "_kemo_reasoning": {
                        "id": "rs_empty",
                        "type": "reasoning",
                        "status": "completed",
                        "content": "",
                        "summary": None,
                        "provider_state": None,
                        "metadata": {"round": 1},
                    },
                },
                {
                    "role": "assistant",
                    "content": "current answer",
                    "_kemo_reasoning": {
                        "id": "rs_valid",
                        "type": "reasoning",
                        "status": "completed",
                        "summary": "valid summary",
                        "metadata": {"round": 2},
                    },
                },
            ],
        )

        request = chat_request_to_kemo(chat)

        reasoning = [item for item in request.input if isinstance(item, ReasoningItem)]
        self.assertEqual([item.id for item in reasoning], ["rs_valid"])
        self.assertEqual(reasoning[0].summary, "valid summary")

    def test_chat_bridge_preserves_kemo_max_and_honors_explicit_disable(
        self,
    ) -> None:
        enabled = chat_request_to_kemo(
            ChatRequest(
                model="test",
                messages=[{"role": "user", "content": "hello"}],
                extra={"reasoning_effort": "max", "reasoning_enabled": True},
            )
        )
        self.assertEqual(require_present(enabled.reasoning).effort, "max")
        self.assertTrue(require_present(enabled.reasoning).enabled)

        disabled = chat_request_to_kemo(
            ChatRequest(
                model="test",
                messages=[{"role": "user", "content": "hello"}],
                extra={"reasoning_effort": "max", "reasoning_enabled": False},
            )
        )
        self.assertFalse(require_present(disabled.reasoning).enabled)
        self.assertEqual(require_present(disabled.reasoning).effort, "none")
        self.assertEqual(disabled.provider_options, {})

    def test_kemo_reasoning_uses_gateway_declared_efforts_and_excludes_none(self) -> None:
        capabilities = ModelCapabilities.model_validate(
            {
                "protocol_version": "2.0",
                "model": "dynamic-model",
                "provider_id": "test",
                "provider_model": "dynamic-model",
                "reasoning": {
                    "supported": True,
                    "efforts": ["none", "low", "ultra"],
                },
            }
        )
        self.assertEqual(capabilities.reasoning.efforts, ["low", "ultra"])
        reasoning = ReasoningConfig(enabled=True, effort="ultra")
        self.assertEqual(reasoning.effort, "ultra")

    def test_chat_tool_without_explicit_strict_defaults_to_strict(self) -> None:
        request = chat_request_to_kemo(
            ChatRequest(
                model="test",
                messages=[{"role": "user", "content": "call the expansion"}],
                tools=[
                    {
                        "type": "function",
                        "function": {
                            "name": "expand_call",
                            "description": "call an expansion",
                            "parameters": {
                                "type": "object",
                                "properties": {"params": {"type": "object"}},
                                "additionalProperties": False,
                            },
                        },
                    }
                ],
            )
        )
        self.assertEqual(len(request.tools), 1)
        self.assertTrue(request.tools[0].strict)
        self.assertNotIn(
            "additionalProperties",
            request.tools[0].parameters["properties"]["params"],
        )

    def test_chat_bridge_reassigns_duplicate_provider_item_and_call_ids(self) -> None:
        def assistant(content: str, reasoning: str) -> dict[str, object]:
            return {
                "role": "assistant",
                "content": content,
                "_kemo_reasoning": {
                    "id": "rs_1",
                    "type": "reasoning",
                    "status": "completed",
                    "content": reasoning,
                    "metadata": {},
                },
                "_kemo_message": {
                    "id": "msg_1",
                    "type": "message",
                    "status": "completed",
                    "role": "assistant",
                    "phase": "commentary",
                    "content": [{"type": "text", "text": content}],
                    "metadata": {},
                    "extensions": {},
                },
            }

        chat = ChatRequest(
            model="test",
            messages=[
                assistant("first", "think first"),
                {
                    "role": "assistant",
                    "content": None,
                    "tool_calls": [
                        {
                            "id": "call_1",
                            "type": "function",
                            "function": {"name": "lookup", "arguments": "{}"},
                        }
                    ],
                },
                {
                    "role": "tool",
                    "tool_call_id": "call_1",
                    "name": "lookup",
                    "content": "one",
                },
                assistant("second", "think second"),
                {
                    "role": "assistant",
                    "content": None,
                    "tool_calls": [
                        {
                            "id": "call_1",
                            "type": "function",
                            "function": {"name": "lookup", "arguments": "{}"},
                        }
                    ],
                },
                {
                    "role": "tool",
                    "tool_call_id": "call_1",
                    "name": "lookup",
                    "content": "two",
                },
            ],
        )

        request = chat_request_to_kemo(chat)

        self.assertEqual(len({item.id for item in request.input}), len(request.input))
        reasoning = [item for item in request.input if isinstance(item, ReasoningItem)]
        messages = [item for item in request.input if isinstance(item, MessageItem)]
        calls = [item for item in request.input if isinstance(item, ToolCallItem)]
        results = [item for item in request.input if isinstance(item, ToolResultItem)]
        self.assertEqual(
            [item.content for item in reasoning], ["think first", "think second"]
        )
        self.assertEqual(len({item.id for item in reasoning}), 2)
        self.assertEqual(len({item.id for item in messages}), 2)
        self.assertEqual(len({item.call_id for item in calls}), 2)
        self.assertEqual(
            [item.call_id for item in results], [item.call_id for item in calls]
        )

    def test_chat_bridge_rebuilds_legacy_empty_native_message(self) -> None:
        chat = ChatRequest(
            model="test",
            messages=[
                {
                    "role": "user",
                    "content": "[历史兼容：旧附件消息]",
                    "_kemo_message": {
                        "id": "msg_legacy_empty",
                        "type": "message",
                        "status": "completed",
                        "role": "user",
                        "content": [],
                        "metadata": {"round": 1},
                        "extensions": {},
                    },
                }
            ],
        )

        request = chat_request_to_kemo(chat)

        messages = [item for item in request.input if isinstance(item, MessageItem)]
        self.assertEqual(len(messages), 1)
        self.assertEqual(
            text_from_content(messages[0].content), "[历史兼容：旧附件消息]"
        )
        self.assertNotEqual(messages[0].id, "msg_legacy_empty")

    def test_gateway_native_json_and_sse_transport(self) -> None:
        request = make_request()
        response = make_response(request)
        adapter = KemoGatewayAdapter(
            {
                "base_url": "https://gateway.test/v1",
                "api_key": "secret",
                "model": request.model,
            }
        )
        seen = []

        def open_json(http_request):
            seen.append(http_request)
            return FakeHTTPResponse(to_json_bytes(response))

        setattr(adapter, '_open', open_json)
        created = adapter.create(request)
        self.assertEqual(require_type(created, KemoResponse).id, response.id)
        self.assertEqual(seen[0].full_url, "https://gateway.test/v1/model/responses")
        self.assertFalse(json.loads(seen[0].data)["stream"])

        setattr(adapter, '_open', lambda capability_request: FakeHTTPResponse(
            json.dumps(
                {
                    "protocol_version": "2.0",
                    "model": request.model,
                    "provider_id": "test",
                    "provider_model": "model",
                    "task": "llm",
                    "input_modalities": ["text", "image"],
                    "output_modalities": ["text"],
                    "streaming": True,
                    "reasoning": {"supported": False},
                    "tools": {
                        "function_calling": True,
                        "parallel_calls": False,
                        "multimodal_results": False,
                    },
                    "structured_output": {"supported": False},
                    "embedding": None,
                    "rerank": None,
                    "metadata": {"source": "provider_package"},
                    "extensions": {"operations": {"vision": {"supported": True}}},
                }
            ).encode("utf-8")
        ))
        capabilities = adapter.capabilities(request.model)
        self.assertEqual(capabilities.task, "llm")
        self.assertEqual(capabilities.input_modalities, ["text", "image"])
        self.assertTrue(capabilities.extensions["operations"]["vision"]["supported"])

        capability_requests = []
        setattr(adapter, '_open', lambda capability_request: (
            capability_requests.append(capability_request)
            or FakeHTTPResponse(
                json.dumps(
                    {
                        "protocol_version": "2.0",
                        "model": request.model,
                        "provider_id": "test",
                        "provider_model": "model",
                        "task": "llm",
                        "reasoning": {
                            "supported": True,
                            "efforts": ["minimal", "low", "medium", "high", "max"],
                        },
                    }
                ).encode("utf-8")
            )
        ))
        declared = adapter.capabilities(
            request.model,
            capabilities_url=f"/model/models/{request.model}/capabilities",
        )
        self.assertEqual(declared.reasoning.efforts[-1], "max")
        self.assertEqual(
            capability_requests[0].full_url,
            f"https://gateway.test/model/models/{request.model}/capabilities",
        )
        default_port_url = f"https://gateway.test:443/model/models/{request.model}/capabilities"
        same_origin = adapter.capabilities(request.model, capabilities_url=default_port_url)
        self.assertEqual(same_origin.model, request.model)
        self.assertEqual(capability_requests[-1].full_url, default_port_url)
        with self.assertRaises(ProviderError):
            adapter.capabilities(
                request.model,
                capabilities_url="https://attacker.test/model/capabilities",
            )

        seen_models = []
        setattr(adapter, '_open', lambda model_request: (
            seen_models.append(model_request)
            or FakeHTTPResponse(
                json.dumps(
                    {
                        "protocol_version": "2.0",
                        "supported_protocol_versions": ["2.0"],
                        "object": "kemo.model_list",
                        "count": 1,
                        "data": [
                            {
                                "id": request.model,
                                "object": "kemo.model",
                                "provider_id": "test",
                                "provider_model": "model",
                                "task": "llm",
                                "capabilities_available": True,
                                "capabilities_url": f"/model/models/{request.model}/capabilities",
                            }
                        ],
                    }
                ).encode("utf-8")
            )
        ))
        catalog = adapter.models(task="llm")
        self.assertEqual([item.id for item in catalog.data], [request.model])
        self.assertEqual(
            seen_models[0].full_url,
            "https://gateway.test/v1/model/models?task=llm",
        )

        stream_events = [
            ProviderStreamEvent(
                type=StreamEventType.RESPONSE_CREATED,
                sequence=0,
                request_id=request.request_id,
                response_id=response.id,
            ),
            ProviderStreamEvent(
                type=StreamEventType.RESPONSE_COMPLETED,
                sequence=1,
                previous_sequence=0,
                request_id=request.request_id,
                response_id=response.id,
                response=response,
            ),
        ]
        setattr(adapter, '_open', lambda _request: FakeHTTPResponse(
            b"".join(encode_sse(event) for event in stream_events)
        ))
        self.assertEqual(len(list(adapter.stream(request))), 2)

    def test_gateway_asset_upload_and_verified_download(self) -> None:
        payload = b"RIFF0000WAVEasset-body"
        checksum = hashlib.sha256(payload).hexdigest()
        adapter = KemoGatewayAdapter(
            {"base_url": "https://gateway.test/v1", "api_key": "secret", "model": "m"}
        )
        seen = []

        class ChunkResponse(FakeHTTPResponse):
            def read(self, size: int = -1) -> bytes:
                return self._stream.read(size)

        descriptor = {
            "protocol_version": "2.0",
            "id": "asset_audio_1",
            "object": "kemo.asset",
            "status": "ready",
            "purpose": "input",
            "created_at": "2026-10-01T00:00:00Z",
            "expires_at": "2026-10-02T00:00:00Z",
            "filename": "voice.wav",
            "mime_type": "audio/wav",
            "size": len(payload),
            "checksum_sha256": checksum,
            "metadata": {},
            "extensions": {},
        }

        def open_request(http_request):
            seen.append(http_request)
            if http_request.full_url.endswith("/content"):
                return ChunkResponse(payload)
            return ChunkResponse(json.dumps(descriptor).encode("utf-8"))

        setattr(adapter, '_open', open_request)
        with tempfile.TemporaryDirectory() as temporary:
            source = Path(temporary) / "voice.wav"
            source.write_bytes(payload)
            uploaded = adapter.upload_asset(
                source,
                metadata={"user": "alice", "session_id": "s1", "purpose": "input"},
                idempotency_key="upload_voice_1",
                checksum_sha256=checksum,
                mime_type="audio/wav",
            )
            body = b"".join(seen[0].data)
            self.assertIn(payload, body)
            self.assertEqual(seen[0].get_header("X-content-sha256"), checksum)
            self.assertEqual(uploaded.id, "asset_audio_1")
            destination = Path(temporary) / "downloaded.wav"
            adapter.download_asset(
                uploaded.id,
                destination,
                expected_sha256=checksum,
            )
            self.assertEqual(destination.read_bytes(), payload)

    def test_gateway_retrieval_endpoints_round_trip_native_protocol(self) -> None:
        adapter = KemoGatewayAdapter(
            {"base_url": "https://gateway.test/v1", "api_key": "secret", "model": "m"}
        )
        embedding_request = EmbeddingRequest(
            protocol_version="2.0",
            request_id="req_embed_1",
            model="acme-embed-v1",
            input_type="document",
            inputs=[EmbeddingInput(id="doc_1", text="hello")],
            dimensions=3,
            normalize=True,
        )
        rerank_request = RerankRequest(
            protocol_version="2.0",
            request_id="req_rerank_1",
            model="acme-rerank-v1",
            query="hello",
            documents=[
                RerankDocument(id="doc_1", text="hello world"),
                RerankDocument(id="doc_2", text="unrelated"),
            ],
            top_n=1,
            return_documents=True,
        )
        seen = []

        def open_request(http_request):
            seen.append(http_request)
            if http_request.full_url.endswith("/embeddings"):
                payload = {
                    "protocol_version": "2.0",
                    "object": "kemo.embedding_list",
                    "request_id": "req_embed_1",
                    "model": "acme-embed-v1",
                    "vector_space_id": "space-v1",
                    "dimensions": 3,
                    "data": [{"id": "doc_1", "index": 0, "vector": [0.1, 0.2, 0.3]}],
                }
            else:
                payload = {
                    "protocol_version": "2.0",
                    "object": "kemo.rerank",
                    "request_id": "req_rerank_1",
                    "model": "acme-rerank-v1",
                    "results": [
                        {
                            "rank": 1,
                            "document_id": "doc_1",
                            "index": 0,
                            "relevance_score": 0.99,
                            "document": {"id": "doc_1", "text": "hello world"},
                        }
                    ],
                }
            return FakeHTTPResponse(json.dumps(payload).encode("utf-8"))

        setattr(adapter, '_open', open_request)
        embedding = adapter.embeddings(embedding_request)
        rerank = adapter.rerank(rerank_request)

        self.assertEqual(embedding.vector_space_id, "space-v1")
        self.assertEqual(embedding.data[0].vector, [0.1, 0.2, 0.3])
        self.assertEqual(rerank.results[0].document_id, "doc_1")
        self.assertEqual(
            [request.full_url for request in seen],
            [
                "https://gateway.test/v1/model/embeddings",
                "https://gateway.test/v1/model/rerank",
            ],
        )
        self.assertEqual(seen[0].get_header("Idempotency-key"), "req_embed_1")
        self.assertEqual(seen[1].get_header("X-kemo-protocol-version"), "2.0")
        self.assertEqual(json.loads(seen[0].data)["input_type"], "document")
        self.assertEqual(json.loads(seen[1].data)["top_n"], 1)

    def test_run_native_protocol_history_items_and_rejects_chat_only_provider(
        self,
    ) -> None:
        _, root = self.make_root(stream=False)
        native = NativeProvider()
        request = {
            "user": "alice",
            "source": "web",
            "session_id": "native",
            "prompt": "describe",
            "content": [{"type": "image", "asset_id": "asset_image"}],
            "run_id": "run_native_123",
        }
        with patch.dict(os.environ, {"KEMO_API_KEY": "secret"}, clear=False):
            events = list(
                iter_request_events(
                    request, root=root, provider_factory=lambda _: native
                )
            )
        self.assertEqual(events[-1].type, "done")
        self.assertEqual(
            [event.run_sequence for event in events], list(range(len(events)))
        )
        self.assertTrue(all(event.event_id for event in events))
        self.assertEqual(native.requests[0].metadata["iteration"], 1)
        user_item = native.requests[0].input[-1]
        self.assertIsInstance(user_item, MessageItem)
        assert isinstance(user_item, MessageItem)
        self.assertEqual([block.type for block in require_present(user_item.content)], ["text", "image"])
        store = CardStore(root, "alice")
        cards = store.raw_page("web", "native", limit=500)
        self.assertTrue(any(
            card.raw_kind == "agent_text" and card.raw_payload.get("provider_state")
            for card in cards
        ))
        with store.db() as database:
            found_record = store.session("web", "native")
            assert found_record is not None
            integration = database.execute(
                "SELECT integration_id FROM card_integrations WHERE session_key=?",
                (found_record["session_key"],),
            ).fetchone()
        from run.cards import IntegrationStore
        item = IntegrationStore(store, "web", "native", require_present(integration)["integration_id"])
        diagnostics = list(item.request_diagnostics())
        self.assertEqual(len(diagnostics), len(native.requests))
        self.assertEqual(diagnostics[0]["request_id"], native.requests[0].request_id)
        self.assertEqual(
            hashlib.sha256(native.requests[0].system_prompt.encode("utf-8")).hexdigest(),
            diagnostics[0]["system_prompt_sha256"],
        )
        self.assertNotIn("describe", json.dumps(diagnostics))

        chat_only = ChatOnlyProvider()
        with patch.dict(os.environ, {"KEMO_API_KEY": "secret"}, clear=False):
            with self.assertRaisesRegex(Exception, "Kemo create"):
                handle_request(
                    {
                        "user": "alice",
                        "source": "web",
                        "session_id": "legacy",
                        "prompt": "hello",
                    },
                    root=root,
                    provider_factory=lambda _: chat_only,
                )
        self.assertEqual(len(chat_only.requests), 0)

    def test_chat_compat_preserves_missing_empty_and_non_object_arguments(self) -> None:
        for raw_arguments, expected_kind in (
            (None, "missing_arguments"),
            ("", "empty_arguments"),
            ("[]", "non_object"),
        ):
            function = {"name": "file"}
            if raw_arguments is not None:
                function["arguments"] = raw_arguments
            converted = chat_request_to_kemo(
                ChatRequest(
                    model="gateway/test",
                    stream=False,
                    messages=[
                        {
                            "role": "assistant",
                            "tool_calls": [
                                {"id": "call_state", "function": function}
                            ],
                        }
                    ],
                )
            )
            call = next(
                item for item in converted.input if isinstance(item, ToolCallItem)
            )
            self.assertEqual(call.arguments, {})
            self.assertEqual(require_present(call.parse_error)["kind"], expected_kind)

    @staticmethod
    def _chat_transport() -> OpenAIChatTransport:
        return OpenAIChatTransport(
            {
                "base_url": "https://chat.test/v1",
                "api_key": "offline-test-key",
                "model": "gateway/test",
            }
        )

    @staticmethod
    def _chat_request(*, tools: bool = False) -> ChatRequest:
        return ChatRequest(
            model="gateway/test",
            messages=[{"role": "user", "content": "hello"}],
            stream=True,
            tools=(
                [
                    {
                        "type": "function",
                        "function": {
                            "name": "search",
                            "parameters": {"type": "object"},
                        },
                    }
                ]
                if tools
                else None
            ),
            extra={
                "reasoning_effort": "medium",
                "reasoning_enabled": True,
            },
        )

    def test_chat_transport_omits_unconfigured_reasoning_fields_and_marks_synthetic_output(
        self,
    ) -> None:
        captured: list[dict[str, object]] = []
        response = {
            "id": "chat-text",
            "model": "gateway/test",
            "choices": [
                {
                    "message": {"content": "hello"},
                    "finish_reason": "stop",
                }
            ],
        }

        def open_request(request, **_kwargs):
            captured.append(json.loads(request.data.decode("utf-8")))
            return FakeHTTPResponse(json.dumps(response).encode("utf-8"))

        with patch("urllib.request.urlopen", side_effect=open_request):
            result = self._chat_transport().chat(self._chat_request())

        self.assertEqual(result.text, "hello")
        self.assertIn("compatibility placeholder", result.reasoning)
        self.assertTrue(result.reasoning_synthetic)
        self.assertEqual(len(captured), 1)
        self.assertNotIn("reasoning_effort", captured[0])
        self.assertNotIn("reasoning_enabled", captured[0])

    def test_chat_transport_preserves_real_reasoning_without_forcing_wire_controls(self) -> None:
        captured: list[dict[str, object]] = []
        response = {
            "id": "chat-no-reasoning-request",
            "model": "gateway/test",
            "choices": [
                {
                    "message": {
                        "reasoning_content": "upstream thought",
                        "content": "hello",
                    },
                    "finish_reason": "stop",
                }
            ],
        }

        def open_request(request, **_kwargs):
            captured.append(json.loads(request.data.decode("utf-8")))
            return FakeHTTPResponse(json.dumps(response).encode("utf-8"))

        request = ChatRequest(
            model="gateway/test",
            messages=[{"role": "user", "content": "hello"}],
        )
        with patch("urllib.request.urlopen", side_effect=open_request):
            result = self._chat_transport().chat(request)

        self.assertEqual(result.reasoning, "upstream thought")
        self.assertFalse(result.reasoning_synthetic)
        self.assertNotIn("reasoning_effort", captured[0])
        self.assertNotIn("reasoning_enabled", captured[0])

    def test_deepseek_chat_maps_thinking_payload_without_affecting_generic_chat(self) -> None:
        captured: list[dict[str, object]] = []
        response = {
            "id": "deepseek-text",
            "model": "deepseek-flash",
            "choices": [
                {
                    "message": {
                        "reasoning_content": "brief thought",
                        "content": "hello",
                    },
                    "finish_reason": "stop",
                }
            ],
        }

        def open_request(request, **_kwargs):
            captured.append(json.loads(request.data.decode("utf-8")))
            return FakeHTTPResponse(json.dumps(response).encode("utf-8"))

        transport = OpenAIChatTransport(
            {
                "base_url": "https://api.deepseek.com/v1",
                "api_key": "offline-test-key",
                "model": "deepseek-flash",
                "reasoning_effort": "medium",
            }
        )
        request = ChatRequest(
            model="deepseek-flash",
            messages=[{"role": "user", "content": "hello"}],
            temperature=0.2,
            extra={
                "reasoning_enabled": True,
                "reasoning_effort": "medium",
                "presence_penalty": 0.4,
                "frequency_penalty": 0.3,
                "metadata": {"trace": "omit"},
                "prompt_cache_key": "omit",
                "store": True,
            },
        )
        with patch("urllib.request.urlopen", side_effect=open_request):
            result = transport.chat(request)

        self.assertEqual(result.reasoning, "brief thought")
        self.assertEqual(
            captured[0]["thinking"],
            {"type": "enabled"},
        )
        self.assertEqual(captured[0]["reasoning_effort"], "high")
        self.assertNotIn("reasoning_enabled", captured[0])
        self.assertNotIn("temperature", captured[0])
        self.assertNotIn("presence_penalty", captured[0])
        self.assertNotIn("frequency_penalty", captured[0])
        self.assertNotIn("metadata", captured[0])
        self.assertNotIn("prompt_cache_key", captured[0])
        self.assertNotIn("store", captured[0])
        self.assertEqual(
            transport._url(),
            "https://api.deepseek.com/chat/completions",
        )

    def test_deepseek_relay_preserves_api_prefix_and_thinking_payload(self) -> None:
        response = {
            "choices": [{"message": {"content": "ok"}, "finish_reason": "stop"}],
        }
        for base_url in (
            "https://relay.test/v1",
            "https://relay.test/v1/",
            "https://relay.test/proxy/v1",
            "https://relay.test",
        ):
            with self.subTest(base_url=base_url):
                captured = []

                def open_request(request, **_kwargs):
                    captured.append(request)
                    return FakeHTTPResponse(json.dumps(response).encode("utf-8"))

                transport = OpenAIChatTransport({
                    "base_url": base_url,
                    "api_key": "offline-test-key",
                    "model": "deepseek-v4-flash",
                    "reasoning_effort": "medium",
                })
                with patch("urllib.request.urlopen", side_effect=open_request):
                    result = transport.chat(ChatRequest(
                        model="deepseek-v4-flash",
                        messages=[{"role": "user", "content": "hello"}],
                    ))
                self.assertEqual(result.text, "ok")
                self.assertEqual(
                    captured[0].full_url,
                    base_url.rstrip("/") + "/chat/completions",
                )
                payload = json.loads(captured[0].data)
                self.assertNotIn("thinking", payload)
                self.assertNotIn("reasoning_effort", payload)
                self.assertNotIn("reasoning_enabled", payload)

    def test_chat_rejects_html_page_with_actionable_endpoint_error(self) -> None:
        for stream in (False, True):
            for content_type in ("text/html; charset=utf-8", "application/xhtml+xml"):
                with self.subTest(stream=stream, content_type=content_type):
                    response = FakeHTTPResponse(
                        b"<!doctype html><html>API portal</html>",
                        content_type=content_type,
                    )
                    request = ChatRequest(
                        model="gateway/test",
                        messages=[{"role": "user", "content": "hello"}],
                    )
                    transport = self._chat_transport()
                    with patch("urllib.request.urlopen", return_value=response) as opened:
                        with self.assertRaises(ProviderError) as caught:
                            if stream:
                                list(transport.chat_stream(request))
                            else:
                                transport.chat(request)
                    self.assertEqual(caught.exception.category, "invalid_response")
                    self.assertFalse(caught.exception.retryable)
                    self.assertIn("base_url", str(caught.exception))
                    self.assertIn("/v1", str(caught.exception))
                    self.assertNotIn("API portal", str(caught.exception))
                    opened.assert_called_once()
                    self.assertTrue(response.closed)

    def test_deepseek_relay_accepts_a_single_chat_data_envelope(self) -> None:
        response = {
            "choices": [{
                "message": {"content": "ok", "reasoning_content": "checked"},
                "finish_reason": "stop",
            }],
            "usage": {"prompt_tokens": 3, "completion_tokens": 2, "total_tokens": 5},
        }
        request = ChatRequest(model="deepseek-v4-flash", messages=[])
        for stream in (False, True):
            with self.subTest(stream=stream):
                transport = OpenAIChatTransport({
                    "base_url": "https://relay.test/v1",
                    "api_key": "offline-test-key",
                    "model": request.model,
                })
                with patch("urllib.request.urlopen", return_value=FakeHTTPResponse(
                    json.dumps({"data": response}).encode(),
                    content_type="application/json",
                )) as opened:
                    if stream:
                        events = list(transport.chat_stream(request))
                        self.assertEqual(events[-1].metadata["finish_reason"], "stop")
                        self.assertEqual(
                            "".join(event.content for event in events if event.type == "text_delta"),
                            "ok",
                        )
                        self.assertEqual(require_present(events[-1].usage)["total_tokens"], 5)
                    else:
                        result = transport.chat(request)
                        self.assertEqual(result.text, "ok")
                        self.assertEqual(result.reasoning, "checked")
                        self.assertEqual(result.usage.total_tokens, 5)
                    opened.assert_called_once()
        self.assertEqual(self._chat_transport()._response({"data": response}, request).text, "ok")
        for invalid in (
            {"error": {"message": "failed"}, "data": response},
            {"success": False, "data": response},
            {"data": {"data": response}},
            {"data": {"choices": []}},
        ):
            with self.subTest(invalid_keys=list(invalid)):
                with self.assertRaises(ProviderError):
                    transport._response(invalid, request)
        self.assertEqual(transport._response(
            {**response, "data": {"choices": []}}, request,
        ).text, "ok")

    def test_deepseek_chat_can_disable_thinking_and_generic_defaults_omit_vendor_fields(self) -> None:
        deepseek = OpenAIChatTransport(
            {
                "base_url": "https://api.deepseek.com",
                "api_key": "offline-test-key",
                "model": "deepseek-flash",
            }
        )
        request = ChatRequest(
            model="deepseek-flash",
            messages=[{"role": "user", "content": "hello"}],
            temperature=0.2,
            extra={
                "reasoning_enabled": False,
                "reasoning_effort": "none",
                "presence_penalty": 0.4,
            },
        )
        payload = deepseek._payload(request, stream=False)
        self.assertEqual(payload["thinking"], {"type": "disabled"})
        self.assertEqual(payload["reasoning_effort"], "none")
        self.assertEqual(payload["temperature"], 0.2)
        self.assertEqual(payload["presence_penalty"], 0.4)

        generic = self._chat_transport()
        generic_payload = generic._payload(
            ChatRequest(
                model="gateway/test",
                messages=[{"role": "user", "content": "hello"}],
                extra={
                    "reasoning_enabled": True,
                    "reasoning_effort": "high",
                    "metadata": {"keep": True},
                },
                stream=False,
            ),
            stream=False,
        )
        self.assertNotIn("reasoning_enabled", generic_payload)
        self.assertNotIn("reasoning_effort", generic_payload)
        self.assertNotIn("metadata", generic_payload)

    def test_deepseek_tool_call_without_reasoning_uses_labelled_compatibility_placeholder(self) -> None:
        response = {
            "id": "deepseek-tool",
            "model": "deepseek-flash",
            "choices": [
                {
                    "message": {
                        "content": "",
                        "tool_calls": [
                            {
                                "id": "call_ds",
                                "type": "function",
                                "function": {
                                    "name": "search",
                                    "arguments": '{"query":"hello"}',
                                },
                            }
                        ],
                    },
                    "finish_reason": "tool_calls",
                }
            ],
        }

        with patch(
            "urllib.request.urlopen",
            return_value=FakeHTTPResponse(json.dumps(response).encode("utf-8")),
        ):
            result = OpenAIChatTransport(
                {
                    "base_url": "https://api.deepseek.com",
                    "api_key": "offline-test-key",
                    "model": "deepseek-flash",
                }
            ).chat(
                ChatRequest(
                    model="deepseek-flash",
                    messages=[{"role": "user", "content": "search"}],
                    tools=[
                        {
                            "type": "function",
                            "function": {
                                "name": "search",
                                "parameters": {"type": "object"},
                            },
                        }
                    ],
                )
            )

        self.assertEqual(result.reasoning, DEEPSEEK_REASONING_PLACEHOLDER)
        self.assertTrue(result.reasoning_synthetic)
        converted = chat_response_to_kemo(result, make_request(stream=False))
        self.assertEqual(converted.status, ResponseStatus.REQUIRES_ACTION)

    def test_deepseek_relay_tools_without_reasoning_keep_real_content_and_can_continue(self) -> None:
        tool = {
            "id": "call_relay",
            "type": "function",
            "function": {"name": "echo", "arguments": '{"value":"ok"}'},
        }
        response = {
            "choices": [{
                "message": {"content": "", "tool_calls": [tool]},
                "finish_reason": "tool_calls",
            }],
        }
        frame = {
            "choices": [{
                "delta": {"tool_calls": [{"index": 0, **tool}]},
                "finish_reason": "tool_calls",
            }],
        }
        for mode in ("json", "json_fallback", "sse"):
            with self.subTest(mode=mode):
                transport = OpenAIChatTransport({
                    "base_url": "https://relay.test/v1",
                    "api_key": "offline-test-key",
                    "model": "deepseek-v4-flash",
                })
                if mode == "sse":
                    raw = ("data: " + json.dumps(frame) + "\n\ndata: [DONE]\n\n").encode()
                    content_type = "text/event-stream"
                else:
                    raw = json.dumps(response).encode()
                    content_type = "application/json"
                request = ChatRequest(
                    model="deepseek-v4-flash",
                    messages=[{"role": "user", "content": "echo ok"}],
                )
                protocol_request = KemoRequest.create(model=request.model, input=[])
                with patch(
                    "urllib.request.urlopen",
                    return_value=FakeHTTPResponse(raw, content_type=content_type),
                ):
                    if mode == "json":
                        result = transport.chat(request)
                        self.assertEqual(result.reasoning, DEEPSEEK_REASONING_PLACEHOLDER)
                        self.assertTrue(result.reasoning_synthetic)
                        converted = chat_response_to_kemo(result, protocol_request)
                    else:
                        events = list(transport.chat_stream(request))
                        placeholders = [event for event in events if event.type == "reasoning_delta"]
                        self.assertEqual(placeholders[0].content, DEEPSEEK_REASONING_PLACEHOLDER)
                        self.assertTrue(placeholders[0].metadata["synthetic"])
                        converted = list(chat_stream_to_protocol(
                            events, protocol_request,
                        ))[-1].response
                self.assertEqual(require_present(converted).status, ResponseStatus.REQUIRES_ACTION)
                reasons = [item for item in require_present(converted).output if isinstance(item, ReasoningItem)]
                self.assertFalse(any(item.content for item in reasons))
                calls = [item for item in require_present(converted).output if isinstance(item, ToolCallItem)]
                self.assertEqual(len(calls), 1)
                self.assertEqual(calls[0].arguments, {"value": "ok"})
                continuation = kemo_request_to_chat(KemoRequest.create(
                    model=request.model,
                    input=[
                        *require_present(converted).output,
                        ToolResultItem(
                            id="result_relay",
                            call_id=calls[0].call_id, name=calls[0].name,
                            content=[TextContent(text="ok")],
                        ),
                    ],
                ), deepseek=True)
                assistant = next(m for m in continuation.messages if m["role"] == "assistant")
                self.assertNotIn("reasoning_content", assistant)
                # DeepSeek's final transport serialization supplies its required
                # wire placeholder, without storing it as model reasoning.
                self.assertEqual(continuation.messages[-1]["role"], "tool")

    def test_legacy_reasoning_without_provider_state_is_not_replayed_to_chat(self) -> None:
        request = KemoRequest.create(
            model="generic-model",
            input=[
                ReasoningItem(id="rs_old", content="legacy private reasoning"),
                MessageItem(
                    id="msg_answer_old",
                    role=MessageRole.ASSISTANT,
                    content=[TextContent(text="answer")],
                ),
                ReasoningItem(id="rs_tool", content="legacy tool reasoning"),
                ToolCallItem(
                    id="call_tool_old",
                    call_id="callid_old",
                    name="echo",
                    arguments={"value": "ok"},
                    arguments_raw='{"value":"ok"}',
                ),
            ],
        )

        converted = kemo_request_to_chat(request)

        self.assertNotIn(
            "reasoning_content",
            next(message for message in converted.messages if message["content"] == "answer"),
        )
        self.assertFalse(any(message.get("tool_calls") for message in converted.messages))
        self.assertTrue(any(
            "already registered by Runtime" in str(message.get("content") or "")
            for message in converted.messages
        ))
        self.assertNotIn("legacy private reasoning", json.dumps(converted.messages))
        self.assertNotIn("legacy tool reasoning", json.dumps(converted.messages))

    def test_chat_content_blocks_reject_non_string_text_and_keep_empty_arrays_empty(self) -> None:
        for invalid_text in (123, None, ["not", "text"]):
            with self.subTest(invalid_text=invalid_text):
                request = ChatRequest(
                    model="generic-model",
                    messages=[{
                        "role": "assistant",
                        "content": [{"type": "text", "text": invalid_text}],
                    }],
                )
                with self.assertRaises(CapabilityError):
                    chat_request_to_kemo(request)

        empty = chat_request_to_kemo(ChatRequest(
            model="generic-model",
            messages=[],
        ))
        self.assertEqual(_content_blocks([]), [])
        self.assertEqual(empty.input, [])

    def test_chat_tool_content_rejects_non_string_payload(self) -> None:
        for invalid_content in (123, None, ["not", "text"]):
            with self.subTest(invalid_content=invalid_content):
                request = ChatRequest(
                    model="generic-model",
                    messages=[{"role": "tool", "tool_call_id": "call_1", "content": invalid_content}],
                )
                with self.assertRaises(CapabilityError):
                    chat_request_to_kemo(request)

    def test_deepseek_commentary_and_tools_keep_reasoning_on_same_message(self) -> None:
        incoming = ChatRequest(
            model="deepseek-flash",
            messages=[{
                "role": "assistant",
                "content": "I will check.",
                "reasoning_content": "Original thought, unchanged.",
                "tool_calls": [{
                    "id": "call_check",
                    "type": "function",
                    "function": {"name": "echo", "arguments": '{"value":"ok"}'},
                }],
            }, {
                "role": "tool", "tool_call_id": "call_check",
                "name": "echo", "content": "ok",
            }],
        )
        converted = chat_request_to_kemo(incoming)
        outgoing = kemo_request_to_chat(converted, deepseek=True)
        assistants = [m for m in outgoing.messages if m["role"] == "assistant"]
        self.assertEqual(len(assistants), 1)
        self.assertEqual(assistants[0]["content"], "I will check.")
        self.assertEqual(
            assistants[0]["reasoning_content"], "Original thought, unchanged.",
        )
        self.assertEqual(
            assistants[0]["tool_calls"][0]["id"], outgoing.messages[-1]["tool_call_id"],
        )
        generic = kemo_request_to_chat(converted)
        self.assertEqual(len([m for m in generic.messages if m["role"] == "assistant"]), 2)

    def test_deepseek_tools_serialize_legacy_missing_reasoning_without_mutating_history(self) -> None:
        messages = [
            {"role": "user", "content": "check"},
            {"role": "assistant", "content": "old answer"},
            {"role": "assistant", "content": None, "reasoning_content": "real"},
        ]
        request = ChatRequest(
            model="deepseek-flash", messages=messages,
            tools=[{"type": "function", "function": {"name": "echo"}}],
            extra={"reasoning_enabled": True},
        )
        transport = OpenAIChatTransport({
            "base_url": "https://api.deepseek.com", "api_key": "offline",
            "model": request.model,
        })
        payload = transport._payload(request, stream=False)
        self.assertEqual(payload["messages"][1]["reasoning_content"], "")
        self.assertEqual(payload["messages"][2]["reasoning_content"], "real")
        self.assertNotIn("reasoning_content", messages[1])
        self.assertNotIn("reasoning_content", payload["messages"][0])
        generic = self._chat_transport()._payload(request, stream=False)
        self.assertNotIn("reasoning_content", generic["messages"][1])

    def test_deepseek_relay_can_explicitly_require_real_tool_reasoning(self) -> None:
        for wrapped in (False, True):
            with self.subTest(wrapped=wrapped):
                profile = {"transport": {"reasoning": {"require_tool_reasoning": True}}}
                if wrapped:
                    profile["capabilities"] = {}
                transport = OpenAIChatTransport({
                    "base_url": "https://relay.test/v1",
                    "api_key": "offline-test-key",
                    "model": "deepseek-v4-flash",
                    "capabilities": profile,
                })
                response = transport._response({
                    "choices": [{
                        "message": {
                            "tool_calls": [{
                                "id": "strict_call",
                                "function": {"name": "echo", "arguments": "{}"},
                            }],
                        },
                        "finish_reason": "tool_calls",
                    }],
                }, ChatRequest(model="deepseek-v4-flash", messages=[]))
                converted = chat_response_to_kemo(response, make_request(stream=False))
                self.assertEqual(converted.status, ResponseStatus.INCOMPLETE)
                self.assertEqual(
                    require_present(converted.incomplete_details).details["kind"], "missing_reasoning_content",
                )
                self.assertFalse(response.reasoning_synthetic)

    def test_deepseek_extra_finish_reasons_are_incomplete_only_in_deepseek_branch(self) -> None:
        for finish_reason in ("insufficient_system_resource", "aborted"):
            response = ChatResponse(
                text="partial",
                finish_reason=finish_reason,
                raw={"__kemo_chat_adapter_vendor": "deepseek"},
            )
            converted = chat_response_to_kemo(response, make_request(stream=False))
            self.assertEqual(converted.status, ResponseStatus.INCOMPLETE)
            self.assertEqual(
                require_present(converted.incomplete_details).details["finish_reason"],
                finish_reason,
            )

            generic = chat_response_to_kemo(
                ChatResponse(text="complete", finish_reason=finish_reason),
                make_request(stream=False),
            )
            self.assertEqual(generic.status, ResponseStatus.COMPLETED)

    def test_deepseek_thinking_rejects_forced_or_named_tool_choice(self) -> None:
        for mode, extra in (
            ("required", {}),
            ("named", {"name": "search"}),
        ):
            request = KemoRequest.create(
                model="deepseek-flash",
                input=[],
                tools=[
                    {
                        "name": "search",
                        "description": "search",
                        "parameters": {"type": "object"},
                    }
                ],
                tool_choice={"mode": mode, **extra},
            )
            with self.assertRaises(CapabilityError):
                kemo_request_to_chat(request, deepseek=True)

    def test_chat_stream_accepts_explicit_json_response_without_resending(self) -> None:
        captured: list[dict[str, object]] = []
        response = {
            "id": "chat-json-fallback",
            "model": "gateway/test",
            "choices": [
                {
                    "message": {
                        "reasoning_content": "brief thought",
                        "content": "plain JSON reply",
                    },
                    "finish_reason": "stop",
                }
            ],
            "usage": {
                "prompt_tokens": 3,
                "completion_tokens": 4,
                "total_tokens": 7,
            },
        }

        def open_request(request, **_kwargs):
            captured.append(json.loads(request.data.decode("utf-8")))
            return FakeHTTPResponse(
                json.dumps(response).encode("utf-8"),
                content_type="application/json; charset=utf-8",
            )

        with patch("urllib.request.urlopen", side_effect=open_request):
            events = list(self._chat_transport().chat_stream(self._chat_request()))

        self.assertEqual(len(captured), 1)
        self.assertNotIn("stream_options", captured[0])
        self.assertEqual(
            [event.type for event in events],
            ["reasoning_delta", "text_delta", "usage", "done"],
        )
        self.assertEqual(events[0].content, "brief thought")
        self.assertNotIn("synthetic", events[0].metadata)
        self.assertEqual(events[1].content, "plain JSON reply")
        self.assertEqual(events[-1].metadata["finish_reason"], "stop")
        self.assertEqual(events[-1].metadata["response_format"], "json_fallback")

    def test_chat_stream_keeps_standard_sse_and_terminal_eof_boundaries(self) -> None:
        def frame(content: str, finish_reason: str | None = None) -> str:
            choice: dict[str, object] = {"delta": {"content": content}}
            if finish_reason is not None:
                choice["finish_reason"] = finish_reason
            return "data: " + json.dumps({"choices": [choice]}) + "\n\n"

        standard = (frame("hel") + frame("lo", "stop") + "data: [DONE]\n\n").encode()
        with patch(
            "urllib.request.urlopen",
            return_value=FakeHTTPResponse(
                standard,
                content_type="text/event-stream",
            ),
        ):
            standard_events = list(
                self._chat_transport().chat_stream(self._chat_request())
            )
        self.assertEqual(
            "".join(event.content for event in standard_events if event.type == "text_delta"),
            "hello",
        )
        self.assertTrue(standard_events[-1].metadata["done_marker_received"])

        clean_eof = frame("complete", "stop").encode()
        with patch(
            "urllib.request.urlopen",
            return_value=FakeHTTPResponse(
                clean_eof,
                content_type="text/event-stream",
            ),
        ):
            eof_events = list(self._chat_transport().chat_stream(self._chat_request()))
        self.assertEqual(eof_events[-1].type, "done")
        self.assertFalse(eof_events[-1].metadata["done_marker_received"])

        interrupted = frame("partial").encode()
        with patch(
            "urllib.request.urlopen",
            return_value=FakeHTTPResponse(
                interrupted,
                content_type="text/event-stream",
            ),
        ):
            with self.assertRaises(ProviderError) as caught:
                list(self._chat_transport().chat_stream(self._chat_request()))
        self.assertEqual(caught.exception.category, "stream_interrupted")

    def test_chat_stream_tool_fragments_are_idempotent_and_accept_dict_arguments(
        self,
    ) -> None:
        frames = [
            {
                "choices": [
                    {
                        "delta": {
                            "tool_calls": [
                                {
                                    "index": 0,
                                    "id": "call_1",
                                    "function": {
                                        "name": "search",
                                        "arguments": {"query": "hello"},
                                    },
                                }
                            ]
                        }
                    }
                ]
            },
            {
                "choices": [
                    {
                        "delta": {
                            "tool_calls": [
                                {
                                    "index": 0,
                                    "id": "call_1",
                                    "function": {
                                        "name": "search",
                                        "arguments": {"query": "hello"},
                                    },
                                }
                            ]
                        },
                        "finish_reason": "tool_calls",
                    }
                ]
            },
        ]
        payload = "".join(
            f"data: {json.dumps(frame, ensure_ascii=False)}\n\n"
            for frame in frames
        ) + "data: [DONE]\n\n"
        with patch(
            "urllib.request.urlopen",
            return_value=FakeHTTPResponse(
                payload.encode("utf-8"),
                content_type="text/event-stream",
            ),
        ):
            events = list(
                self._chat_transport().chat_stream(self._chat_request(tools=True))
            )

        calls = [event for event in events if event.type == "tool_call_start"]
        self.assertEqual(len(calls), 1)
        self.assertEqual(calls[0].tool_call_id, "call_1")
        self.assertEqual(calls[0].tool_name, "search")
        self.assertEqual(calls[0].arguments, {"query": "hello"})
        self.assertEqual(calls[0].metadata["raw_arguments"], '{"query": "hello"}')

    def test_chat_stream_truncated_tool_is_incomplete_and_never_executable(self) -> None:
        frame = {
            "choices": [
                {
                    "delta": {
                        "tool_calls": [
                            {
                                "index": 0,
                                "id": "call_partial",
                                "function": {
                                    "name": "search",
                                    "arguments": '{"query":"unfinished',
                                },
                            }
                        ]
                    },
                    "finish_reason": "length",
                }
            ]
        }
        payload = f"data: {json.dumps(frame)}\n\ndata: [DONE]\n\n".encode()
        with patch(
            "urllib.request.urlopen",
            return_value=FakeHTTPResponse(
                payload,
                content_type="text/event-stream",
            ),
        ):
            legacy_events = list(
                self._chat_transport().chat_stream(self._chat_request(tools=True))
            )
        converted = list(
            chat_stream_to_protocol(legacy_events, make_request(stream=True))
        )
        self.assertFalse(
            any(
                event.type == StreamEventType.TOOL_CALL_COMPLETED
                for event in converted
            )
        )
        self.assertEqual(converted[-1].type, StreamEventType.RESPONSE_INCOMPLETE)

    def test_chat_tools_unsupported_is_returned_to_unified_retry_owner(self) -> None:
        requests: list[dict[str, object]] = []
        success = {
            "id": "chat-fallback",
            "model": "gateway/test",
            "choices": [
                {
                    "message": {"content": "plain text fallback"},
                    "finish_reason": "stop",
                }
            ],
        }

        def open_request(request, **_kwargs):
            requests.append(json.loads(request.data.decode("utf-8")))
            if len(requests) == 1:
                raise urllib.error.HTTPError(
                    request.full_url,
                    400,
                    "bad request",
                    hdrs=http_headers({}),
                    fp=io.BytesIO(
                        b'{"error":{"message":"unknown parameter: tools"}}'
                    ),
                )
            return FakeHTTPResponse(
                json.dumps(success).encode("utf-8"),
                content_type="application/json",
            )

        request = self._chat_request(tools=True)
        request.extra.update(
            {
                "tool_choice": "auto",
                "parallel_tool_calls": True,
            }
        )
        with patch("urllib.request.urlopen", side_effect=open_request):
            with self.assertRaises(ProviderError) as caught:
                list(self._chat_transport().chat_stream(request))

        self.assertEqual(len(requests), 1)
        self.assertIn("tools", requests[0])
        self.assertEqual(caught.exception.category, "tools_unsupported")
        self.assertFalse(caught.exception.retryable)

    def test_chat_plain_http_400_does_not_drop_tools_or_retry(self) -> None:
        for message in (
            "invalid model",
            "tools[0] parameters are invalid",
            "schema type in tools[0] is unsupported",
        ):
            with self.subTest(message=message):
                requests: list[dict[str, object]] = []

                def open_request(request, **_kwargs):
                    requests.append(json.loads(request.data.decode("utf-8")))
                    body = json.dumps({"error": {"message": message}}).encode()
                    raise urllib.error.HTTPError(
                        request.full_url,
                        400,
                        "bad request",
                        hdrs=http_headers({}),
                        fp=io.BytesIO(body),
                    )

                with patch("urllib.request.urlopen", side_effect=open_request):
                    with self.assertRaises(ProviderError):
                        list(
                            self._chat_transport().chat_stream(
                                self._chat_request(tools=True)
                            )
                        )
                self.assertEqual(len(requests), 1)

    def test_chat_tools_unsupported_nonstream_is_not_retried_by_transport(self) -> None:
        requests: list[dict[str, object]] = []

        def open_request(request, **_kwargs):
            requests.append(json.loads(request.data.decode("utf-8")))
            raise urllib.error.HTTPError(
                request.full_url,
                400,
                "bad request",
                hdrs=http_headers({}),
                fp=io.BytesIO(
                    b'{"error":{"message":"function calling is not supported"}}'
                ),
            )

        request = self._chat_request(tools=True)
        request.stream = False
        with patch("urllib.request.urlopen", side_effect=open_request):
            with self.assertRaises(ProviderError):
                self._chat_transport().chat(request)

        self.assertEqual(len(requests), 1)
        self.assertIn("tools", requests[0])

    def test_chat_connection_failure_is_returned_to_unified_retry_owner(self) -> None:
        requests: list[dict[str, object]] = []
        success = {
            "id": "chat-network-recovered",
            "model": "gateway/test",
            "choices": [
                {
                    "message": {"content": "recovered"},
                    "finish_reason": "stop",
                }
            ],
        }

        def open_request(request, **_kwargs):
            requests.append(json.loads(request.data.decode("utf-8")))
            if len(requests) == 1:
                raise urllib.error.URLError(ConnectionRefusedError("offline"))
            return FakeHTTPResponse(json.dumps(success).encode("utf-8"))

        with patch("urllib.request.urlopen", side_effect=open_request):
            with self.assertRaises(ProviderError) as caught:
                self._chat_transport().chat(self._chat_request())

        self.assertEqual(len(requests), 1)
        self.assertEqual(caught.exception.category, "connection_error")
        self.assertTrue(caught.exception.retryable)

    def test_chat_connection_failure_is_single_transport_attempt(self) -> None:
        requests: list[dict[str, object]] = []

        def open_request(request, **_kwargs):
            requests.append(json.loads(request.data.decode("utf-8")))
            raise urllib.error.URLError(ConnectionResetError("reset"))

        with patch("urllib.request.urlopen", side_effect=open_request):
            with self.assertRaises(ProviderError) as caught:
                self._chat_transport().chat(self._chat_request())

        self.assertEqual(caught.exception.category, "connection_error")
        self.assertTrue(caught.exception.retryable)
        self.assertTrue(caught.exception.retryable_declared)
        self.assertFalse(caught.exception.retry_budget_exhausted)
        self.assertIsNone(caught.exception.attempt_count)
        self.assertEqual(len(requests), 1)

    def test_chat_http_429_is_returned_to_unified_retry_owner(self) -> None:
        requests: list[dict[str, object]] = []
        success = {
            "id": "chat-rate-recovered",
            "model": "gateway/test",
            "choices": [
                {
                    "message": {"content": "available"},
                    "finish_reason": "stop",
                }
            ],
        }

        def open_request(request, **_kwargs):
            requests.append(json.loads(request.data.decode("utf-8")))
            if len(requests) == 1:
                raise urllib.error.HTTPError(
                    request.full_url,
                    429,
                    "rate limited",
                    hdrs=http_headers({"Retry-After": "99"}),
                    fp=io.BytesIO(
                        b'{"error":{"message":"rate limited"}}'
                    ),
                )
            return FakeHTTPResponse(json.dumps(success).encode("utf-8"))

        with patch("urllib.request.urlopen", side_effect=open_request):
            with self.assertRaises(ProviderError) as caught:
                self._chat_transport().chat(self._chat_request())

        self.assertEqual(len(requests), 1)
        self.assertEqual(caught.exception.status_code, 429)
        self.assertTrue(caught.exception.retryable)
        self.assertEqual(caught.exception.retry_after_ms, 10000)

    def test_chat_http_final_statuses_are_not_network_retried(self) -> None:
        for status in (400, 401, 403, 409):
            with self.subTest(status=status):
                requests: list[dict[str, object]] = []

                def open_request(request, **_kwargs):
                    requests.append(json.loads(request.data.decode("utf-8")))
                    raise urllib.error.HTTPError(
                        request.full_url,
                        status,
                        "final error",
                        hdrs=http_headers({}),
                        fp=io.BytesIO(
                            b'{"error":{"message":"invalid model"}}'
                        ),
                    )

                with patch("urllib.request.urlopen", side_effect=open_request):
                    with self.assertRaises(ProviderError):
                        self._chat_transport().chat(self._chat_request())
                self.assertEqual(len(requests), 1)

    @staticmethod
    def _successful_sse(text: str = "recovered") -> FakeHTTPResponse:
        frame = {
            "id": "chat-stream-recovered",
            "model": "gateway/test",
            "choices": [
                {
                    "delta": {"content": text},
                    "finish_reason": "stop",
                }
            ],
        }
        payload = f"data: {json.dumps(frame)}\n\ndata: [DONE]\n\n".encode()
        return FakeHTTPResponse(payload, content_type="text/event-stream")

    def test_chat_stream_zero_output_disconnect_is_single_attempt(self) -> None:
        requests: list[dict[str, object]] = []

        def open_request(request, **_kwargs):
            requests.append(json.loads(request.data.decode("utf-8")))
            if len(requests) == 1:
                return InterruptedHTTPResponse()
            return self._successful_sse()

        with patch("urllib.request.urlopen", side_effect=open_request):
            with self.assertRaises(ProviderError) as caught:
                list(self._chat_transport().chat_stream(self._chat_request()))

        self.assertEqual(len(requests), 1)
        self.assertEqual(caught.exception.category, "stream_interrupted")
        self.assertTrue(caught.exception.retryable)

    def test_chat_stream_never_replays_after_text_output(self) -> None:
        requests: list[dict[str, object]] = []
        frame = {"choices": [{"delta": {"content": "hello"}}]}
        payload = f"data: {json.dumps(frame)}\n\n".encode()

        def open_request(request, **_kwargs):
            requests.append(json.loads(request.data.decode("utf-8")))
            return InterruptedHTTPResponse(payload)

        with patch("urllib.request.urlopen", side_effect=open_request):
            with self.assertRaises(ProviderError) as caught:
                list(self._chat_transport().chat_stream(self._chat_request()))

        self.assertEqual(caught.exception.category, "stream_interrupted")
        self.assertEqual(len(requests), 1)

    def test_chat_stream_never_replays_after_reasoning_output(self) -> None:
        requests: list[dict[str, object]] = []
        frame = {"choices": [{"delta": {"reasoning_content": "thinking"}}]}
        payload = f"data: {json.dumps(frame)}\n\n".encode()

        def open_request(request, **_kwargs):
            requests.append(json.loads(request.data.decode("utf-8")))
            return InterruptedHTTPResponse(payload)

        with patch("urllib.request.urlopen", side_effect=open_request):
            with self.assertRaises(ProviderError) as caught:
                list(self._chat_transport().chat_stream(self._chat_request()))

        self.assertEqual(caught.exception.category, "stream_interrupted")
        self.assertEqual(len(requests), 1)

    def test_chat_stream_never_replays_after_tool_fragment(self) -> None:
        requests: list[dict[str, object]] = []
        frame = {
            "choices": [
                {
                    "delta": {
                        "tool_calls": [
                            {
                                "index": 0,
                                "id": "call_partial",
                                "function": {
                                    "name": "search",
                                    "arguments": '{"query":',
                                },
                            }
                        ]
                    }
                }
            ]
        }
        payload = f"data: {json.dumps(frame)}\n\n".encode()

        def open_request(request, **_kwargs):
            requests.append(json.loads(request.data.decode("utf-8")))
            return InterruptedHTTPResponse(payload)

        with patch("urllib.request.urlopen", side_effect=open_request):
            with self.assertRaises(ProviderError) as caught:
                list(
                    self._chat_transport().chat_stream(
                        self._chat_request(tools=True)
                    )
                )

        self.assertEqual(caught.exception.category, "stream_interrupted")
        self.assertEqual(len(requests), 1)


if __name__ == "__main__":
    unittest.main()
