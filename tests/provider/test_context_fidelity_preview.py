"""Synthetic HTTP for the opt-in DeepSeek direct adapter, never live models."""
import json
from typing import Any
from unittest.mock import patch

import pytest

from provider.adapters.chat_bridge import ChatBridgeProvider
from provider.protocol.models import ReasoningConfig, ToolCallItem, ToolResultItem, TextContent
from tests.provider.test_chat_profiles import config, request, response

FEATURE = "kemo_context_fidelity"
NATIVE = "call_native_A"
RAW_ARGS = '{ "value" : "A" }'


@pytest.mark.parametrize("stream", [False, True])
def test_direct_native_continuation(stream):
    model = "deepseek-flash"
    route = ChatBridgeProvider({**config(model), FEATURE: True})
    initial = request(model, reasoning=ReasoningConfig(enabled=True, effort="medium"),
                      extensions={FEATURE: {"version": 1, "turns": []}})
    bodies = []

    def endpoint(req, **kwargs):
        wire = json.loads(req.data)
        bodies.append(wire)
        if len(bodies) == 1:
            return response({"reasoning_content": "SYNTHETIC_R1",
                             "tool_calls": [{"index": 0, "id": NATIVE, "type": "function",
                                             "function": {"name": "echo", "arguments": RAW_ARGS}}]},
                            stream=stream, tool=True)
        native = wire["messages"][-2]
        assert native["reasoning_content"] == "SYNTHETIC_R1"
        assert native["tool_calls"][0]["id"] == NATIVE
        assert native["tool_calls"][0]["function"]["arguments"] == RAW_ARGS
        assert wire["messages"][-1]["tool_call_id"] == NATIVE
        return response({"content": "done", "reasoning_content": "SYNTHETIC_R2"}, stream=stream)

    def invoke(payload):
        if not stream:
            return route.create(payload)
        result = list(route.stream(payload))[-1].response
        assert result is not None
        return result

    with patch("urllib.request.urlopen", side_effect=endpoint):
        first = invoke(initial)
        assert first.status == "requires_action"
        batch = first.extensions[FEATURE]
        call = next(i for i in first.output if isinstance(i, ToolCallItem))
        assert call.call_id != NATIVE
        assert batch["turns"][0]["tool_ids"] == {call.call_id: NATIVE}
        result = ToolResultItem(id="result_preview", call_id=call.call_id, name=call.name,
                                content=[TextContent(text="A done")])
        second = invoke(initial.model_copy(update={"input": [*initial.input, *first.output, result],
                                                  "extensions": {FEATURE: batch}}))
    assert second.status == "completed"
    assert len(bodies) == 2
    assert FEATURE not in bodies[1]


def test_no_tool_reasoning_stays_associated_with_assistant():
    model = "deepseek-flash"
    route = ChatBridgeProvider({**config(model), FEATURE: True})
    initial = request(model, reasoning=ReasoningConfig(enabled=True, effort="medium"),
                      extensions={FEATURE: {"version": 1, "turns": []}})
    bodies = []

    def endpoint(req, **kwargs):
        bodies.append(json.loads(req.data))
        return response({"reasoning_content": "SYNTHETIC_NOTOOL", "content": "answer"},
                        stream=False)

    with patch("urllib.request.urlopen", side_effect=endpoint):
        first = route.create(initial)
        turn = first.extensions[FEATURE]["turns"][0]
        assert turn["tool_ids"] == {}
        route.create(initial.model_copy(update={"input": [*initial.input, *first.output],
                                                "extensions": {FEATURE: first.extensions[FEATURE]}}))
    assert bodies[1]["messages"][-1] == {"role": "assistant", "content": "answer",
                                          "reasoning_content": "SYNTHETIC_NOTOOL"}


def test_unnegotiated_or_foreign_scope_fails_before_network():
    from provider.protocol.errors import CapabilityError
    model = "deepseek-flash"
    initial = request(model, reasoning=ReasoningConfig(enabled=True, effort="medium"),
                      extensions={FEATURE: {"version": 1, "turns": []}})
    with patch("urllib.request.urlopen", side_effect=AssertionError("network forbidden")):
        with pytest.raises(CapabilityError, match="native_replay_unavailable"):
            ChatBridgeProvider(config(model)).create(initial)
        with pytest.raises(CapabilityError, match="reasoning_scope_mismatch"):
            bridge = ChatBridgeProvider({**config(model), FEATURE: True})
            bridge.create(initial.model_copy(update={"extensions": {
                FEATURE: {"version": 1, "scope": "foreign", "turns": []},
            }}))


@pytest.mark.parametrize("finish", ["", "pretend_success"])
@pytest.mark.parametrize("stream", [False, True])
def test_preview_unknown_or_missing_terminal_is_rejected(finish, stream):
    from provider.protocol.errors import CapabilityError
    from tests.provider.test_provider_protocol import FakeHTTPResponse

    model = "deepseek-flash"
    route = ChatBridgeProvider({**config(model), FEATURE: True})
    initial = request(model, reasoning=ReasoningConfig(enabled=True, effort="medium"),
                      extensions={FEATURE: {"version": 1, "turns": []}})
    choice = {"finish_reason": finish, ("delta" if stream else "message"): {
        "content": "would otherwise look complete",
    }}
    wire = json.dumps({"choices": [choice]})
    if stream:
        wire = f"data: {wire}\n\ndata: [DONE]\n\n"
    peer = FakeHTTPResponse(wire.encode(), content_type="text/event-stream" if stream else "application/json")
    with patch("urllib.request.urlopen", return_value=peer):
        with pytest.raises(CapabilityError, match="upstream_terminal_mismatch"):
            if stream:
                list(route.stream(initial))
            else:
                route.create(initial)


@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize("commentary", [False, True])
def test_explicit_empty_reasoning_is_not_a_synthetic_item(stream, commentary):
    from provider.protocol.models import MessageItem, ReasoningItem
    model = "deepseek-flash"
    route = ChatBridgeProvider({**config(model), FEATURE: True})
    initial = request(model, reasoning=ReasoningConfig(enabled=True, effort="medium"),
                      extensions={FEATURE: {"version": 1, "turns": []}})
    sent = []
    message = {"reasoning_content": "", "tool_calls": [{
        "index": 0, "id": NATIVE, "type": "function",
        "function": {"name": "echo", "arguments": RAW_ARGS},
    }]}
    if commentary:
        message["content"] = "commentary"

    def endpoint(req, **kwargs):
        sent.append(json.loads(req.data))
        if len(sent) == 1:
            return response(message, stream=stream, tool=True)
        return response({"content": "done", "reasoning_content": ""}, stream=stream)

    def invoke(payload):
        if not stream:
            return route.create(payload)
        final = list(route.stream(payload))[-1].response
        assert final is not None
        return final

    with patch("urllib.request.urlopen", side_effect=endpoint):
        first = invoke(initial)
        assert first.status == "requires_action"
        assert not any(isinstance(i, ReasoningItem) for i in first.output)
        batch = first.extensions[FEATURE]
        turn = batch["turns"][0]
        assert turn["reasoning_empty"] is True and "reasoning_item_id" not in turn
        assert ("message_item_id" in turn) is commentary
        call = next(i for i in first.output if isinstance(i, ToolCallItem))
        earlier = MessageItem.text("assistant", "independent history")
        result = ToolResultItem(id="result_preview", call_id=call.call_id, name=call.name,
                                content=[TextContent(text="A done")])
        final = invoke(initial.model_copy(update={
            "input": [*initial.input, earlier, *first.output, result],
            "extensions": {FEATURE: batch},
        }))
    assert final.extensions[FEATURE]["turns"][0]["reasoning_empty"] is True
    assert sent[1]["messages"][-3]["content"] == "independent history"
    wire = sent[1]["messages"][-2]
    assert wire["content"] == ("commentary" if commentary else None)
    assert wire["reasoning_content"] == ""
    assert wire["tool_calls"][0]["id"] == NATIVE
    assert wire["tool_calls"][0]["function"]["arguments"] == RAW_ARGS
    assert sent[1]["messages"][-1]["tool_call_id"] == NATIVE


@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize("null_state", [False, True])
def test_absent_or_null_native_thinking_does_not_authorize_tools(stream, null_state):
    model = "deepseek-flash"
    route = ChatBridgeProvider({**config(model), FEATURE: True})
    payload = request(model, reasoning=ReasoningConfig(enabled=True, effort="medium"),
                      extensions={FEATURE: {"version": 1, "turns": []}})
    message: dict[str, Any] = {"tool_calls": [{"index": 0, "id": NATIVE, "type": "function",
                             "function": {"name": "echo", "arguments": RAW_ARGS}}]}
    if null_state:
        message["reasoning_content"] = None
    with patch("urllib.request.urlopen", return_value=response(message, stream=stream, tool=True)):
        final = (list(route.stream(payload))[-1].response if stream else route.create(payload))
    assert final is not None and final.status == "incomplete"
    assert FEATURE not in final.extensions
    assert not any(isinstance(item, ToolCallItem) for item in final.output)


@pytest.mark.parametrize("invalid_fields", [
    {"reasoning_empty": False}, {"reasoning_empty": 1}, {"reasoning_empty": True, "reasoning_item_id": "rs_fake"},
])
def test_empty_envelope_rejects_invalid_reasoning_marker(invalid_fields):
    from provider.protocol.errors import CapabilityError
    model = "deepseek-flash"
    route = ChatBridgeProvider({**config(model), FEATURE: True})
    payload = request(model, reasoning=ReasoningConfig(enabled=True, effort="medium"),
                      extensions={FEATURE: {"version": 1, "turns": []}})
    with patch("urllib.request.urlopen", return_value=response({"content": "A", "reasoning_content": ""}, stream=False)):
        first = route.create(payload)
    batch = first.extensions[FEATURE]
    batch["turns"][0].update(invalid_fields)
    with patch("urllib.request.urlopen", side_effect=AssertionError("must reject before HTTP")):
        with pytest.raises(CapabilityError, match="invalid_native_envelope"):
            route.create(payload.model_copy(update={"input": [*payload.input, *first.output],
                                                    "extensions": {FEATURE: batch}}))


def test_direct_scope_is_stable_only_for_same_trusted_binding(tmp_path):
    from provider.protocol.errors import CapabilityError
    from provider.request_scope import provider_request_scope
    model = "deepseek-flash"
    profile = {**config(model), FEATURE: True}
    payload = request(model, reasoning=ReasoningConfig(enabled=True, effort="medium"),
                      extensions={FEATURE: {"version": 1, "turns": []}})
    with provider_request_scope(tmp_path, "alice", "web", "session"), patch(
        "urllib.request.urlopen", side_effect=lambda *_args, **_kwargs: response(
            {"content": "done", "reasoning_content": ""}, stream=False),
    ):
        initial = ChatBridgeProvider(profile).create(payload)
        envelope = initial.extensions[FEATURE]
        replay = payload.model_copy(update={"input": [*payload.input, *initial.output],
                                            "extensions": {FEATURE: envelope}})
        latest = ChatBridgeProvider(profile).create(replay)
        assert latest.extensions[FEATURE]["scope"] == envelope["scope"]

    with patch("urllib.request.urlopen", side_effect=AssertionError("must reject before HTTP")):
        scenarios = [
            (profile, replay, "bob", "session"),
            (profile, replay, "alice", "another-session"),
            ({**profile, "api_key": "changed-offline-key"}, replay, "alice", "session"),
            ({**profile, "base_url": "https://different.example"}, replay, "alice", "session"),
            (profile, replay.model_copy(update={"model": "deepseek-v4-pro"}), "alice", "session"),
            (profile, replay.model_copy(update={"reasoning": ReasoningConfig(enabled=True, effort="low")}),
             "alice", "session"),
        ]
        for changed, changed_request, user, session in scenarios:
            with provider_request_scope(tmp_path, user, "web", session), pytest.raises(
                CapabilityError, match="reasoning_scope_mismatch",
            ):
                ChatBridgeProvider(changed).create(changed_request)
