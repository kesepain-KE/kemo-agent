import base64
import json
import sqlite3
import threading

import pytest
from unittest.mock import patch

from run.engine import iter_request_events
from run.extensions import describe_local_asset
from tests.core.test_automatic_chat_runtime import workspace
from tests.provider.test_chat_profiles import response


@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize("empty", [False, True])
def test_direct_provider_roundtrip_demands_native_reasoning_and_ids(tmp_path, stream, empty):
    cfg = workspace(tmp_path, "deepseek-flash", stream=stream)
    cfg["provider"]["kemo_context_fidelity"] = True
    cfg.setdefault("todo", {})["enabled"] = False
    for path in (tmp_path / "config/global_config.yaml", tmp_path / "users/alice/user_config.yaml"):
        path.write_text(json.dumps(cfg), encoding="utf-8")
    observed = []
    def endpoint(req, **_):
        upstream = json.loads(req.data)
        observed.append(upstream)
        turn = len(observed)
        if turn > 1:
            last_assistant = next((m for m in reversed(upstream["messages"]) if m.get("tool_calls")), None)
            if not last_assistant:
                return response({"content": "EARLY_FINAL_MISSING_NATIVE_ASSISTANT"}, stream=stream)
            last_tools = last_assistant["tool_calls"]
            prev = "A" if turn == 2 else "B"
            if (last_assistant.get("reasoning_content") != ("" if empty else f"SYNTHETIC_R_{prev}")
                    or [t["id"] for t in last_tools] != [f"call_NATIVE_{prev}"]
                    or not any(m["role"] == "tool" and m["tool_call_id"] == f"call_NATIVE_{prev}"
                               and f'"{prev}"' in m["content"] for m in upstream["messages"])):
                return response({"content": "EARLY_FINAL_NATIVE_STATE_MISMATCH"}, stream=stream)
        if turn < 3:
            value = "A" if turn == 1 else "B"
            return response({"reasoning_content": "" if empty else f"SYNTHETIC_R_{value}", "tool_calls": [
                {"index": 0, "id": f"call_NATIVE_{value}", "type": "function",
                 "function": {"name": "echo", "arguments": json.dumps({"value": value})}},
            ]}, stream=stream, tool=True)
        return response({"content": "BOTH_COMPLETED"}, stream=stream)
    with patch("urllib.request.urlopen", side_effect=endpoint):
        events = list(iter_request_events({"user": "alice", "source": "web", "session_id": "cf-red",
                                           "prompt": "Echo A and echo B as separate actions"}, root=tmp_path))
    receipts = {event.metadata.get("original_call", {}).get("arguments", {}).get("value") for event in events if event.type == "tool_call_result"}
    receipts.discard(None)
    assert receipts == {"A", "B"} and len(observed) == 3, (
        f"Independent verifier: {len(receipts)} of 2 tool receipts, {len(observed)} of 3 requests; {[(e.type, e.error) for e in events[-3:]]}"
    )
    for previous, next_request in zip(observed, observed[1:]):
        assert next_request["messages"][:len(previous["messages"])] == previous["messages"]
        assert next_request["tools"] == previous["tools"]
    assert events[-1].type == "done"
    path = tmp_path / "users/alice/history/cards.sqlite3"
    with sqlite3.connect(path) as db:
        rows = db.execute("SELECT raw_payload FROM context_cards").fetchall()
    assert all("kemo_context_fidelity" not in raw and "call_NATIVE_" not in raw for raw, in rows)


@pytest.mark.parametrize("native", [True, False])
def test_argument_repair_preserves_native_prefix_and_ordinary_prompt(tmp_path, native):
    cfg = workspace(tmp_path, "deepseek-flash")
    cfg["provider"]["kemo_context_fidelity"] = native
    cfg.setdefault("todo", {})["enabled"] = False
    for path in (tmp_path / "config/global_config.yaml", tmp_path / "users/alice/user_config.yaml"):
        path.write_text(json.dumps(cfg), encoding="utf-8")
    observed = []

    def endpoint(req, **_):
        observed.append(json.loads(req.data))
        turn = len(observed)
        if turn <= 2:
            return response({"reasoning_content": f"REASON_{turn}", "tool_calls": [{
                "index": 0, "id": f"call_repair_{turn}", "type": "function",
                "function": {"name": "echo", "arguments": '{}' if turn == 1 else '{"value":"fixed"}'},
            }]}, stream=False, tool=True)
        return response({"content": "Finished"}, stream=False)

    with patch("urllib.request.urlopen", side_effect=endpoint):
        events = list(iter_request_events({"user": "alice", "source": "web", "session_id": "repair",
                                           "prompt": "Echo fixed"}, root=tmp_path))
    assert events[-1].type == "done", events[-1].error
    assert events[-1].metadata["tool_argument_retries"] == 1
    assert events[-1].metadata["tool_calls"] == 1
    assert [d["native_replay_used"] for d in events[-1].metadata["provider_request_diagnostics"]] == [native] * 3
    first, retry, final = [body["messages"] for body in observed]
    marker = "[provider_tool_argument_repair]"
    if native:
        for previous, current in zip(observed, observed[1:]):
            assert current["messages"][:len(previous["messages"])] == previous["messages"]
            assert current["tools"] == previous["tools"]
        assert any(m.get("reasoning_content") == "REASON_1" and m["tool_calls"][0]["id"] == "call_repair_1"
                   for m in retry)
        assert any(m.get("tool_call_id") == "call_repair_1" and "invalid_tool_batch" in m["content"] for m in retry)
        assert marker in retry[-1]["content"] and "value" in retry[-1]["content"]
        assert marker not in json.dumps(final[len(retry):])
    else:
        assert marker in retry[0]["content"] and retry[0]["role"] == "system"
        assert first[0] == final[0] and marker not in json.dumps(final)


@pytest.mark.parametrize("native,prior_history", [
    (True, None), (False, None), (True, "ordinary"), (True, "native"),
])
def test_direct_image_uses_ordinary_request_without_losing_media(tmp_path, native, prior_history):
    cfg = workspace(tmp_path, "deepseek-flash")
    cfg["provider"]["input_modalities"] = ["text", "image"]
    cfg.setdefault("todo", {})["enabled"] = False

    def configure(enabled):
        cfg["provider"]["kemo_context_fidelity"] = enabled
        for path in (tmp_path / "config/global_config.yaml", tmp_path / "users/alice/user_config.yaml"):
            path.write_text(json.dumps(cfg), encoding="utf-8")

    image = tmp_path / "users/alice/download/screen.png"
    descriptor = describe_local_asset(tmp_path, "alice", {"path": str(image)})
    instruction = "只读取图片左上角的编号 IMG-TASK-7319，不要描述其他内容。"
    observed = []

    def endpoint(req, **_):
        observed.append(json.loads(req.data))
        if b"CardStream context compaction" in req.data:
            return response({"content": "## Completed & Key Decisions\nPrior result: REF-204."}, stream=False)
        if b"data:image" not in req.data:
            return response({"content": "Prior result: REF-204."}, stream=False)
        return response({"content": "Seen"}, stream=False)

    request = {"user": "alice", "source": "web", "session_id": "direct"}
    with patch("urllib.request.urlopen", side_effect=endpoint):
        if prior_history:
            configure(prior_history == "native")
            previous = list(iter_request_events({**request, "prompt": "Hello"}, root=tmp_path))
            assert previous[-1].type == "done", previous[-1].error
            observed.clear()
        configure(native)
        events = list(iter_request_events({**request, "prompt": instruction, "uploaded_files": [descriptor]},
                                          root=tmp_path))
    assert events[-1].type == "done", events[-1].error
    messages = observed[-1]["messages"]
    user_content = [msg["content"] for msg in messages if msg["role"] == "user"]
    assert json.dumps(user_content, ensure_ascii=False).count(instruction) == 1
    if prior_history:
        assert "REF-204" in json.dumps(messages)
    if prior_history != "native":
        assert not any(e.type == "context_compression" for e in events)
    assert not events[-1].metadata["provider_request_diagnostics"][-1]["native_replay_used"]
    assert "data:image" not in json.dumps(observed[:-1])
    images = [block["image_url"]["url"] for content in user_content if isinstance(content, list)
              for block in content if block["type"] == "image_url"]
    assert len(images) == 1 and base64.b64decode(images[0].split(",", 1)[1]) == image.read_bytes()
    transitions = [e for e in events if "native_transition" in e.metadata]
    if native:
        notice, = transitions
        assert "媒体" in notice.content
        transition = notice.metadata["native_transition"]
        assert transition["from"] == "native" and transition["reason"] == "native_virtual_input_unsupported"
        assert transition["to"] == ("summary" if prior_history == "native" else "ordinary")
    else:
        assert not transitions


def test_cancellation_during_media_switch_does_not_start_compaction(tmp_path, monkeypatch):
    from run.cards import switch_unstarted_native

    cfg = workspace(tmp_path, "deepseek-flash")
    cfg["provider"].update(kemo_context_fidelity=True, input_modalities=["text", "image"])
    cfg.setdefault("todo", {})["enabled"] = False
    for path in (tmp_path / "config/global_config.yaml", tmp_path / "users/alice/user_config.yaml"):
        path.write_text(json.dumps(cfg), encoding="utf-8")
    request = {"user": "alice", "source": "web", "session_id": "cancel-switch"}
    with patch("urllib.request.urlopen", return_value=response({"content": "Prior answer"}, stream=False)):
        previous = list(iter_request_events({**request, "prompt": "Hello"}, root=tmp_path))
    assert previous[-1].type == "done", previous[-1].error
    stop = threading.Event()

    def cancel_on_switch(*args, **kwargs):
        result = switch_unstarted_native(*args, **kwargs)
        stop.set()
        return result

    monkeypatch.setattr("run.cards.switch_unstarted_native", cancel_on_switch)
    image = tmp_path / "users/alice/download/screen.png"
    descriptor = describe_local_asset(tmp_path, "alice", {"path": str(image)})
    with patch("urllib.request.urlopen") as transport:
        events = list(iter_request_events({**request, "prompt": "Inspect", "uploaded_files": [descriptor]},
                                          root=tmp_path, cancel_event=stop))
    assert stop.is_set() and events[-1].type == "done" and events[-1].metadata["status"] == "cancelled"
    transport.assert_not_called()
    assert not any(e.type in {"context_window", "context_compression"} for e in events)
    with sqlite3.connect(tmp_path / "users/alice/history/cards.sqlite3") as db:
        assert db.execute("SELECT count(*) FROM card_native_checkpoints").fetchone()[0] == 1
        assert not db.execute("SELECT 1 FROM context_cards WHERE view_kind='summary'").fetchone()


def test_preview_transport_without_handshake_does_not_run_tools(tmp_path):
    cfg = workspace(tmp_path, "deepseek-flash")
    cfg["provider"]["kemo_context_fidelity"] = True
    for path in (tmp_path / "config/global_config.yaml", tmp_path / "users/alice/user_config.yaml"):
        path.write_text(json.dumps(cfg), encoding="utf-8")
    from provider.adapters.chat_bridge import ChatBridgeProvider
    underlying = ChatBridgeProvider.create

    def old_adapter(self, payload):
        result = underlying(self, payload)
        return result.model_copy(update={"extensions": {}})

    peer = response({"reasoning_content": "SYNTHETIC_R1", "tool_calls": [{
        "index": 0, "id": "call_NATIVE_A", "type": "function",
        "function": {"name": "echo", "arguments": '{"value":"A"}'},
    }]}, stream=False, tool=True)
    with patch("urllib.request.urlopen", return_value=peer) as transport, \
            patch.object(ChatBridgeProvider, "create", old_adapter):
        events = list(iter_request_events({"user": "alice", "source": "web", "session_id": "cf-old",
                                           "prompt": "Echo A"}, root=tmp_path))
    assert transport.call_count == 1
    assert not any(e.type in {"tool_call_start", "tool_call_result"} for e in events)
    assert events[-1].type == "error" and (events[-1].error or {}).get("message") == "native_replay_handshake_missing"


@pytest.mark.parametrize("capacity", ["native_replay_capacity_exceeded", "native_occupancy"])
def test_native_capacity_switches_to_summary_before_another_tool(tmp_path, monkeypatch, capacity):
    cfg = workspace(tmp_path, "deepseek-flash")
    cfg["provider"]["kemo_context_fidelity"] = True
    cfg.setdefault("todo", {})["enabled"] = False
    for path in (tmp_path / "config/global_config.yaml", tmp_path / "users/alice/user_config.yaml"):
        path.write_text(json.dumps(cfg), encoding="utf-8")
    if capacity == "native_occupancy":
        from run.cards import prepare_request

        def limited(*args, **kwargs):
            if observed and not kwargs["allow_compaction"]:
                kwargs["input_limit"] = first_size[0] + 200
            result = prepare_request(*args, **kwargs)
            if not observed:
                first_size.append(max(result.occupancy.total, result.wire_tokens))
            return result

        first_size = []
        monkeypatch.setattr("run.cards.prepare_request", limited)
    else:
        monkeypatch.setattr("run.conversation.native_fidelity.MAX_REPLAY_BYTES", 6000)
    observed = []

    def endpoint(req, **_):
        body = json.loads(req.data)
        observed.append(body)
        if "CardStream context compaction" in json.dumps(body):
            return response({"content": "## Completed & Key Decisions\nEcho A verified. Do not repeat."}, stream=False)
        if len(observed) == 1 or len(observed) == 2 and capacity != "native_occupancy":
            value = "A " * 700 if len(observed) == 1 else "B"
            return response({"reasoning_content": "PRIVATE_A" if len(observed) == 1 else "PRIVATE_B" * 900,
                             "tool_calls": [{"index": 0, "id": f"call_{len(observed)}", "type": "function",
                                             "function": {"name": "echo", "arguments": json.dumps({"value": value})}}]},
                            stream=False, tool=True)
        return response({"content": "Verified A"}, stream=False)

    with patch("urllib.request.urlopen", side_effect=endpoint):
        events = list(iter_request_events({"user": "alice", "source": "web", "session_id": "capacity",
                                           "prompt": "Echo A once, then report"}, root=tmp_path))
    assert events[-1].type == "done", [(event.type, event.error) for event in events[-4:]]
    assert len(observed) == (3 if capacity == "native_occupancy" else 4)
    assert "Echo A verified" in json.dumps(observed[-1])
    assert all("PRIVATE_" not in json.dumps(body) for body in observed[-2:])
    assert [event.metadata["native_transition"]["reason"] for event in events
            if event.type == "context_compression" and event.metadata.get("native_transition")] == [capacity]
    with sqlite3.connect(tmp_path / "users/alice/history/cards.sqlite3") as db:
        assert db.execute("SELECT count(*) FROM context_cards WHERE raw_kind='tool_call'").fetchone()[0] == 1
        assert db.execute("SELECT count(*) FROM card_native_checkpoints").fetchone()[0] == 0
        assert db.execute("SELECT json_extract(record_json,'$.native_transition.mode') FROM card_integrations "
                          "WHERE json_extract(record_json,'$.native_transition.mode') IS NOT NULL").fetchall() == [("summary",)]


def test_first_oversized_native_response_keeps_original_input_without_faking_compaction(tmp_path, monkeypatch):
    cfg = workspace(tmp_path, "deepseek-flash")
    cfg["provider"]["kemo_context_fidelity"] = True
    cfg.setdefault("todo", {})["enabled"] = False
    for path in (tmp_path / "config/global_config.yaml", tmp_path / "users/alice/user_config.yaml"):
        path.write_text(json.dumps(cfg), encoding="utf-8")
    monkeypatch.setattr("run.cards.native_replay._MAX_BYTES", 32)
    requests = []

    def endpoint(req, **_):
        requests.append(json.loads(req.data))
        if len(requests) == 1:
            return response({"reasoning_content": "PRIVATE", "tool_calls": [{
                "index": 0, "id": "call_A", "type": "function",
                "function": {"name": "echo", "arguments": '{"value":"A"}'},
            }]}, stream=False, tool=True)
        return response({"content": "No tool ran"}, stream=False)

    with patch("urllib.request.urlopen", side_effect=endpoint):
        events = list(iter_request_events({"user": "alice", "source": "web", "session_id": "first-capacity",
                                           "prompt": "Check status"}, root=tmp_path))
    assert events[-1].type == "done", [(event.type, event.error) for event in events[-4:]]
    assert len(requests) == 2 and "Check status" in json.dumps(requests[-1])
    assert "PRIVATE" not in json.dumps(requests[-1])
    assert not any(event.type in {"tool_call_start", "tool_call_result", "context_compression"} for event in events)
    assert any(event.metadata.get("native_transition", {}).get("to") == "ordinary" for event in events)
