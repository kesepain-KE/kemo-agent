"""SQLite ACK precedes native publication, never tool execution."""
import json
from unittest.mock import patch

import pytest

from provider.request_pool import RequestCancelled
from provider.retry import RetryCancelled
from run.cards import CardConflictError, CardStore, DynamicTail, RequestSnapshot, append_native_batch
from run.conversation.native_fidelity import NativeFidelity
from run.engine import iter_request_events
from tests.cards.test_native_replay_migration import response, setup_native
from tests.core.test_automatic_chat_runtime import workspace
from tests.provider.test_chat_profiles import response as native_response

APPEND = "run.conversation.native_fidelity.append_native_batch"


def after_commit(*args, **kwargs):
    append_native_batch(*args, **kwargs)
    raise RuntimeError("lost commit acknowledgement")


@pytest.fixture
def pending(tmp_path):
    store, integration = setup_native(tmp_path)
    snapshot = RequestSnapshot(store.snapshot("web", "native"), "fixed", DynamicTail('{"v":1}'), "[]")
    integration.request_started()
    return integration, snapshot, NativeFidelity(integration.id)


@pytest.mark.parametrize("fault", ["commit", "publish"])
def test_committed_ack_recovers_same_instance(pending, fault):
    integration, snapshot, native = pending

    class BrokenCalls(dict):
        def update(self, *args, **kwargs):
            raise RuntimeError("partial publication")

    if fault == "publish":
        native.calls = BrokenCalls()
    with patch(APPEND, side_effect=after_commit if fault == "commit" else append_native_batch) as append:
        native.accept_and_checkpoint(integration, response(), snapshot=snapshot, continuation_required=True)
    assert append.call_count == 1
    assert vars(native) == vars(NativeFidelity.restore(integration))
    assert len(native.calls) == len(native.batches) == 1
    assert native.last_tail == snapshot.dynamic_tail
    # A second worker must not claim an already acknowledged response.
    with pytest.raises(CardConflictError, match="not_inflight"):
        NativeFidelity(integration.id).accept_and_checkpoint(
            integration, response(), snapshot=snapshot, continuation_required=True,
        )


@pytest.mark.parametrize("mismatch", ["body", "tails", "continuation", "seq", "closed", "corrupt", "inflight"])
def test_unverified_ack_never_publishes(pending, mismatch):
    integration, snapshot, native = pending

    def fault(*args, **kwargs):
        if mismatch == "body":
            kwargs["response"] = dict(kwargs["response"], request_id="other_request")
        if mismatch == "tails":
            kwargs["state"] = dict(kwargs["state"], tails=[])
        if mismatch == "seq":
            kwargs["accepted_seq"] = 0
        if mismatch == "continuation":
            kwargs["continuation_required"] = False
        append_native_batch(*args, **kwargs)
        if mismatch == "closed":
            integration.finish("failed")
        if mismatch == "inflight":
            integration.request_started()
        if mismatch == "corrupt":
            with integration.store.db(write=True) as db:
                db.execute("UPDATE card_reasoning_batches SET item_json='{}'")
        raise RuntimeError("lost commit acknowledgement")

    with patch(APPEND, side_effect=fault), pytest.raises(RuntimeError, match="lost commit|checkpoint_integrity"):
        native.accept_and_checkpoint(integration, response(), snapshot=snapshot,
                                     continuation_required=mismatch != "closed")
    assert vars(native) == vars(NativeFidelity(integration.id))


@pytest.mark.parametrize("signal", [RetryCancelled, RequestCancelled, MemoryError, KeyboardInterrupt])
def test_host_control_is_not_a_successful_return(pending, signal):
    integration, snapshot, native = pending

    def fault(*args, **kwargs):
        append_native_batch(*args, **kwargs)
        raise signal("stop")

    with patch(APPEND, side_effect=fault), pytest.raises(signal, match="stop"):
        native.accept_and_checkpoint(integration, response(), snapshot=snapshot, continuation_required=True)


def test_real_loop_recovers_tool_and_final_ack_without_repeating_either(tmp_path):
    cfg = workspace(tmp_path, "deepseek-flash", stream=False)
    cfg["provider"]["kemo_context_fidelity"] = True
    cfg["todo"] = {"enabled": False}
    for path in (tmp_path / "config/global_config.yaml", tmp_path / "users/alice/user_config.yaml"):
        path.write_text(json.dumps(cfg), encoding="utf-8")
    replies = [
        native_response({"reasoning_content": "PRIVATE_A", "tool_calls": [{
            "index": 0, "id": "call_A", "type": "function",
            "function": {"name": "echo", "arguments": json.dumps({"value": "A"})},
        }]}, stream=False, tool=True),
        native_response({"content": "OK"}, stream=False),
    ]
    with patch("urllib.request.urlopen", side_effect=replies) as send, patch(APPEND, side_effect=after_commit) as ack:
        events = list(iter_request_events({"user": "alice", "source": "web", "session_id": "ack",
                                           "prompt": "echo once"}, root=tmp_path))
    assert events[-1].type == "done", events[-1].error
    assert send.call_count == ack.call_count == 2
    assert "PRIVATE_A" in send.call_args_list[1].args[0].data.decode()
    store = CardStore(tmp_path, "alice")
    raw = store.raw_page("web", "ack")
    call, = [c for c in raw if c.raw_kind == "tool_call"]
    result, = [c for c in raw if c.raw_kind == "tool_result" and not c.raw_payload["execution"]["execution_live"]]
    assert call.tool_call_id == result.tool_call_id and result.raw_payload["execution"]["status"] == "completed"
    assert [(c.raw_level, c.raw_payload["text"]) for c in raw if c.raw_kind == "agent_text"] == [
        ("interim", ""), ("final", "OK"),
    ]
    with store.db() as db:
        assert db.execute("SELECT count(*) FROM card_reasoning_batches").fetchone()[0] == 2
