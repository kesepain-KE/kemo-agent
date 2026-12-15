from contextlib import closing
import sqlite3

import pytest

from provider.protocol.models import KemoResponse
from run.cards import CardStore, IntegrationStore, RequestSnapshot, DynamicTail
from run.cards.errors import CardConflictError
from run.conversation.native_fidelity import NativeFidelity
from run.cards.native_replay import load_native_checkpoint


def setup_native(root):
    (root / "users/alice/history").mkdir(parents=True)
    store = CardStore(root, "alice")
    integration = IntegrationStore(store, "web", "native", "integration_test")
    integration.start()
    store.append("web", "native", integration.id, "user_text", {"text": "Echo A"}, level="initial")
    return store, integration


def test_v8_to_v9_is_additive_preserves_raw_and_does_not_forge_replay(tmp_path):
    store, integration = setup_native(tmp_path)
    raw, snap = store.raw_page("web", "native"), store.snapshot("web", "native")
    with closing(sqlite3.connect(tmp_path / "users/alice/history/cards.sqlite3")) as db:
        db.executescript("""
            DROP TRIGGER card_reasoning_purge;
            DROP TABLE card_reasoning_batches;
            DROP TABLE card_native_checkpoints;
            PRAGMA user_version=8;
        """)
    assert store.raw_page("web", "native") == raw
    assert store.snapshot("web", "native") == snap
    assert load_native_checkpoint(integration) is None
    with store.db() as db:
        assert db.execute("PRAGMA user_version").fetchone()[0] == 9
        assert db.execute("PRAGMA foreign_key_check").fetchall() == []


def response():
    return KemoResponse.model_validate({
        "id": "resp_fixture", "model": "fixture", "request_id": "req_fixture",
        "status": "requires_action", "output": [
            {"type": "reasoning", "id": "rs_fixture", "content": "PRIVATE_SYNTHETIC_THOUGHT"},
            {"type": "tool_call", "id": "call_fixture", "call_id": "callid_fixture",
             "name": "echo", "arguments": {"value": "A"}, "arguments_raw": '{ "value": "A" }'},
        ],
        "extensions": {"kemo_context_fidelity": {
            "version": 1, "scope": "fixture-scope",
            "turns": [{"reasoning_item_id": "rs_fixture", "tool_ids": {"callid_fixture": "upstream_exact_A"}}],
        }},
    })


def test_checkpoint_round_trip_is_private_and_integrity_checked(tmp_path):
    store, integration = setup_native(tmp_path)
    snapshot = RequestSnapshot(store.snapshot("web", "native"), "fixed", DynamicTail('{"runtime":"v1"}'), "[]")
    working = NativeFidelity(integration.id)
    working.request_extensions(snapshot)
    integration.request_started()
    working.accept_and_checkpoint(integration, response(), accepted_seq=1, continuation_required=True)
    restored = NativeFidelity.restore(integration)
    assert restored.batches == working.batches
    assert restored.request_extensions(snapshot) == working.request_extensions(snapshot)
    assert restored.sent_tails == working.sent_tails and restored.fixed == working.fixed
    assert all("PRIVATE_SYNTHETIC_THOUGHT" not in str(card.raw_payload) for card in store.raw_page("web", "native"))
    # Accepted is not executed. Projection must refuse a partially committed group.
    store.append("web", "native", integration.id, "agent_text", {"response_id": "resp_fixture"}, level="interim")
    with pytest.raises(Exception, match="native_tool_result_missing_or_out_of_order"):
        restored.project(RequestSnapshot(store.snapshot("web", "native"), "fixed", DynamicTail(), "[]"))
    with store.db(write=True) as db:
        db.execute("UPDATE card_reasoning_batches SET item_json='{}' WHERE integration_id=?", (integration.id,))
    with pytest.raises(CardConflictError, match="native_replay_checkpoint_integrity"):
        NativeFidelity.restore(integration)


def test_delete_purges_private_checkpoint_without_removing_legacy_raw(tmp_path):
    store, integration = setup_native(tmp_path)
    working = NativeFidelity(integration.id)
    working.request_extensions(RequestSnapshot(store.snapshot("web", "native"), "fixed", DynamicTail(), "[]"))
    integration.request_started()
    working.accept_and_checkpoint(integration, response(), accepted_seq=1, continuation_required=True)
    integration.finish("failed")
    store.close("web", "native", deleted=True)
    with store.db() as db:
        assert db.execute("SELECT count(*) FROM card_reasoning_batches").fetchone()[0] == 0
        assert db.execute("SELECT count(*) FROM card_native_checkpoints").fetchone()[0] == 0
        assert db.execute("SELECT count(*) FROM context_cards").fetchone()[0] == 1


def test_native_transition_commits_with_summary_or_rolls_back_together(tmp_path):
    from run.cards.compaction import select_batch
    from tests.cards.test_store import summary

    store, integration = setup_native(tmp_path)
    working = NativeFidelity(integration.id)
    working.request_extensions(RequestSnapshot(store.snapshot("web", "native"), "fixed", DynamicTail(), "[]"))
    integration.request_started()
    working.accept_and_checkpoint(integration, response(), accepted_seq=1, continuation_required=True)
    store.append("web", "native", integration.id, "agent_text", {"text": "evidence " * 2000}, level="interim")
    before = store.snapshot("web", "native")
    raw = [card.raw_payload for card in store.raw_page("web", "native")]
    checkpoint = load_native_checkpoint(integration)
    assert checkpoint is not None
    batch = select_batch(before, full_history=True)

    def cancel():
        raise RuntimeError("cancelled")

    with pytest.raises(RuntimeError, match="cancelled"):
        store.replace_prefix(batch, summary(), retire_native=integration.id, before_commit=cancel)
    assert store.snapshot("web", "native") == before
    assert load_native_checkpoint(integration) == checkpoint
    store.replace_prefix(batch, summary(), retire_native=integration.id)
    assert load_native_checkpoint(integration) is None
    assert [card.raw_payload for card in store.raw_page("web", "native")] == raw
