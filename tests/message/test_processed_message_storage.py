"""Exercise the real CardStream schema and message store in isolated roots."""
import sqlite3
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier

import pytest

from message import state
from message.state import MessageStateError, ProcessedMessageStore
from run.cards import card_connection


@pytest.fixture
def root(tmp_path):
    for user in ("alice", "bob"):
        (tmp_path / "users" / user).mkdir(parents=True)
    return tmp_path


def test_batch_writers_have_one_winner_and_no_partial_insert(root):
    gate = Barrier(2)

    def claim(key):
        store = ProcessedMessageStore(root, "alice")
        gate.wait(timeout=10)
        return store.claim_many(("mock:shared", key))

    with ThreadPoolExecutor(max_workers=2) as pool:
        keys = ["mock:one", "mock:two"]
        winners = list(pool.map(claim, keys))
    assert sum(winners) == 1
    alice = ProcessedMessageStore(root, "alice")
    assert alice.get(keys[winners.index(False)]) is None
    assert alice.get(keys[winners.index(True)]) is not None
    with pytest.raises(MessageStateError, match="消息尚未领取"):
        alice.complete_many(("mock:shared", "mock:missing"), status="completed")
    record = alice.get("mock:shared")
    assert record is not None and record["status"] == "processing"


def test_recovery_and_cleanup_are_per_user_and_never_trim_processing(root):
    alice = ProcessedMessageStore(root, "alice", max_entries=1)
    bob = ProcessedMessageStore(root, "bob")
    assert alice.claim_many(("mock:active", "mock:other"))
    assert bob.claim("mock:active")
    alice.complete("mock:other", status="completed")
    assert alice.get("mock:other") is None
    assert alice.recover_interrupted() == ["mock:active"]
    assert not alice.claim("mock:active")
    assert alice.recover_interrupted() == []
    other = bob.get("mock:active")
    assert other is not None and other["status"] == "processing"
    saved = ProcessedMessageStore(root, "alice").get("mock:active")
    assert saved is not None and saved["error"]["phase"] == "recovery"


def test_insert_and_trim_failures_rollback_the_batch(root):
    store = ProcessedMessageStore(root, "alice", max_entries=1)
    with card_connection(root, "alice", write=True) as db:
        db.execute("""CREATE TRIGGER reject_one BEFORE INSERT ON message_processed_messages
                      WHEN NEW.dedupe_key='mock:bad'
                      BEGIN SELECT RAISE(ABORT, 'fixture'); END""")
        db.execute("""CREATE TRIGGER reject_trim BEFORE DELETE ON message_processed_messages
                      BEGIN SELECT RAISE(ABORT, 'trim fixture'); END""")
    with pytest.raises(MessageStateError) as exc:
        store.claim_many(("mock:first", "mock:bad"))
    assert isinstance(exc.value.__cause__, sqlite3.Error)
    assert store.get("mock:first") is None
    assert store.claim_many(("mock:first", "mock:second"))
    with pytest.raises(MessageStateError, match="trim fixture"):
        store.complete("mock:first", status="completed")
    row = store.get("mock:first")
    assert row is not None and row["status"] == "processing"


def test_normalization_status_clock_and_error_round_trip(root, monkeypatch):
    store = ProcessedMessageStore(root, "alice")
    with pytest.raises(MessageStateError, match="幂等键不能为空"):
        store.claim_many((" ", ""))
    stamps = iter(["2026-12-17T01:00:00+00:00", "2026-12-17T01:01:00+00:00"])
    monkeypatch.setattr(state, "_now", lambda: next(stamps))
    assert store.claim_many((" mock:a ", "mock:a", "mock:b"))
    assert not store.claim("mock:b")
    with pytest.raises(MessageStateError, match="终态无效"):
        store.complete("mock:a", status="processing")
    with pytest.raises(MessageStateError, match="mock:d, mock:c"):
        store.complete_many(("mock:d", "mock:a", "mock:c"), status="failed")
    error = {"message": "测试", "details": {"step": 2}}
    store.complete_many(("mock:a", "mock:b", "mock:b"), status="failed", error=error)
    assert store.get("mock:a") == store.get("mock:b") == {
        "status": "failed", "error": error,
        "claimed_at": "2026-12-17T01:00:00+00:00", "updated_at": "2026-12-17T01:01:00+00:00",
    }


def test_message_state_has_no_general_database_handle():
    assert not hasattr(state, "connection")
