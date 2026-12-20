from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from dataclasses import replace
import json
import sqlite3
from unittest.mock import patch

import pytest

from run.cards import (
    CardConflictError, CardMeter, CardSessionClosedError, CardStore,
    CompactionBatch, effective_cards,
)
from run.infra.fulltext import load_simple


@pytest.fixture
def store(tmp_path):
    (tmp_path / "users" / "alice").mkdir(parents=True)
    result = CardStore(tmp_path, "alice")
    result.ensure_session("web", "s1")
    return result


def add(store, text="x" * 2000, **kwargs):
    return store.append("web", "s1", "integration-1", "user_text",
                        {"text": text}, level="initial", **kwargs)


def summary():
    return {"current_work": {"goal": "continue"}, "success_cases": [],
            "failure_cases": [], "background": []}


def batch(store, count=None):
    snapshot = store.snapshot("web", "s1")
    return CompactionBatch(snapshot, snapshot.cards[:count], snapshot.history_tokens // 3)


def test_raw_immutability_is_enforced_by_sqlite_not_just_python(store):
    card = add(store)
    with store.db(write=True) as db:
        with pytest.raises(sqlite3.IntegrityError, match="immutable"):
            db.execute("UPDATE context_cards SET raw_payload='{}' WHERE card_id=?", (card.card_id,))
        with pytest.raises(sqlite3.IntegrityError, match="cannot be deleted"):
            db.execute("DELETE FROM context_cards WHERE card_id=?", (card.card_id,))
    assert store.raw_page("web", "s1")[0].raw_payload == card.raw_payload


def test_append_commits_raw_view_and_token_increment_together(store):
    card = add(store)
    snapshot = store.snapshot("web", "s1")
    assert snapshot.history_tokens == card.raw_tokens == card.view_tokens
    assert snapshot.last_seq == 1 and card.view_revision == 1 and card.token_active
    assert len(snapshot.cards) == 1
    assert store.path == store.root / "users/alice/history/cards.sqlite3"


def test_payload_reads_do_not_mutate_frozen_snapshots(store):
    card = add(store)
    card.raw_payload["text"] = "changed"
    card.view_payload["text"] = "changed"
    assert card.raw_payload["text"] == "x" * 2000
    assert card.view_payload == card.raw_payload


def test_event_replay_is_idempotent_but_conflicting_reuse_is_rejected(store):
    first = add(store, event_key="event-1")
    assert add(store, event_key="event-1") == first
    assert store.snapshot("web", "s1").last_seq == 1
    with pytest.raises(CardConflictError, match="event key"):
        add(store, text="different fact", event_key="event-1")


def test_concurrent_append_has_monotonic_gap_free_session_order(store):
    with ThreadPoolExecutor(max_workers=4) as executor:
        cards = list(executor.map(lambda n: add(store, text=str(n)), range(30)))
    assert sorted(c.seq for c in cards) == list(range(1, 31))
    assert store.snapshot("web", "s1").history_tokens == sum(c.view_tokens for c in cards)


def test_session_source_and_user_isolation(store):
    add(store)
    store.ensure_session("app", "s1")
    other = store.append("app", "s1", "i", "user_text", {"text": "APP"})
    assert store.snapshot("web", "s1").cards[0].raw_payload["text"] != "APP"
    assert store.snapshot("app", "s1").cards == (other,)
    (store.root / "users" / "bob").mkdir()
    bob = CardStore(store.root, "bob")
    bob.ensure_session("web", "s1")
    assert not bob.snapshot("web", "s1").cards


def test_compaction_moves_the_unique_summary_to_the_newest_absorbed_row(store):
    for _ in range(5):
        add(store)
    original = [(c.card_id, c.raw_payload_json, c.raw_tokens) for c in store.raw_page("web", "s1")]
    snapshot = store.replace_prefix(batch(store, 4), summary())
    assert len(snapshot.cards) == 2
    assert snapshot.cards[0].view_kind == "summary"
    assert snapshot.cards[0].card_id == original[3][0]
    assert snapshot.cards[0].raw_kind == "user_text"
    assert snapshot.cards[0].compression_stage == 1
    assert snapshot.history_tokens <= sum(c.raw_tokens for c in store.raw_page("web", "s1")) // 3
    assert [(c.card_id, c.raw_payload_json, c.raw_tokens) for c in store.raw_page("web", "s1")] == original
    added = add(store)
    second = store.replace_prefix(batch(store), summary())
    assert len(second.cards) == 1
    assert second.cards[0].card_id == added.card_id
    assert second.cards[0].compression_stage == 2
    assert len(store.raw_page("web", "s1")) == 6


def test_run_wal_keeps_commits_visible_and_releases_on_failure(store):
    with pytest.raises(RuntimeError, match="interrupted"), store.wal_session():
        add(store, "first")
        with ThreadPoolExecutor(max_workers=1) as executor:
            assert executor.submit(add, store, "second").result(timeout=3).seq == 2
        with closing(sqlite3.connect(store.path, timeout=1)) as reader:
            assert reader.execute("SELECT count(*) FROM context_cards").fetchone()[0] == 2
            assert reader.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()[0] == 0
        with store.db(write=True) as db:
            assert db.execute("PRAGMA synchronous").fetchone()[0] == 2
        add(store, "third")
        raise RuntimeError("interrupted")
    assert not store.path.with_name("cards.sqlite3-wal").exists()
    snapshot = store.snapshot("web", "s1")
    assert snapshot.last_seq == 3
    assert all(c.view_payload_json is c.raw_payload_json for c in snapshot.cards)


def test_context_metrics_keep_summary_and_detect_inconsistent_tokens(store):
    for _ in range(5):
        add(store)
    snapshot = store.replace_prefix(batch(store, 4), summary())
    with patch("run.cards.store.Card.from_row", side_effect=AssertionError("read card body")):
        metrics = store.context_metrics("web", "s1", summary_details=True)
    assert metrics == {"history_tokens": snapshot.history_tokens, "cards_active": 2,
                       "last_seq": snapshot.last_seq, "view_epoch": snapshot.view_epoch,
                       "summary": {"exists": True, "card_id": snapshot.cards[0].card_id, "compression_stage": 1}}
    with store.db(write=True) as db:
        db.execute("UPDATE card_sessions SET active_tokens=active_tokens+1")
    with pytest.raises(CardConflictError, match="token count"):
        store.context_metrics("web", "s1")


def test_unchanged_integration_state_does_not_fire_write_triggers(store):
    from run.cards import IntegrationStore
    job = IntegrationStore(store, "web", "s1", "no-op")
    job.start()
    job.phase("waiting")
    job.update_usage({"input_tokens": 1})
    job.continuation(False)
    with store.db(write=True) as db:
        db.execute("CREATE TRIGGER unexpected_update BEFORE UPDATE ON card_integrations "
                   "BEGIN SELECT RAISE(ABORT,'unexpected write'); END")
    job.phase("waiting")
    job.update_usage({"input_tokens": 1})
    job.continuation(False)
    with pytest.raises(sqlite3.IntegrityError, match="unexpected write"):
        job.update_usage({"input_tokens": 2})


def test_failed_transaction_rolls_back_all_view_and_meter_changes(store):
    for _ in range(4):
        add(store)
    before = store.snapshot("web", "s1")

    def fail():
        raise sqlite3.OperationalError("simulated commit failure")

    with pytest.raises(sqlite3.OperationalError):
        store.replace_prefix(batch(store), summary(), before_commit=fail)
    assert store.snapshot("web", "s1") == before
    assert all(c.token_active for c in store.raw_page("web", "s1"))


def test_stale_compaction_cannot_overwrite_a_newer_view(store):
    for _ in range(4):
        add(store)
    old_batch = batch(store)
    store.replace_prefix(old_batch, summary())
    current = store.snapshot("web", "s1")
    with pytest.raises(CardConflictError, match="view changed"):
        store.replace_prefix(old_batch, summary())
    assert store.snapshot("web", "s1") == current


def test_append_during_summary_generation_is_retained_for_the_next_snapshot(store):
    for _ in range(4):
        add(store)
    old_batch = batch(store)
    latest = add(store, text="arrived after the snapshot")
    result = store.replace_prefix(old_batch, summary())
    assert result.last_seq == 5 and result.cards[-1] == latest
    assert result.history_tokens == sum(c.view_tokens for c in result.cards)


@pytest.mark.parametrize("bad", [{}, {"current_work": []}, {"current_work": {}, "success_cases": [],
                                                            "failure_cases": [], "background": []}, {"checkpoint": "  "}])
def test_invalid_summary_never_changes_effective_history(store, bad):
    for _ in range(3):
        add(store)
    before = store.snapshot("web", "s1")
    with pytest.raises(ValueError):
        store.replace_prefix(batch(store), bad)
    assert store.snapshot("web", "s1") == before


def test_history_search_reads_raw_after_compaction(store):
    add(store, text="original-only-evidence " * 300)
    add(store)
    store.replace_prefix(batch(store), summary())
    assert len(store.raw_page("web", "s1", query="original-only-evidence")) == 1
    assert "original-only-evidence" not in json.dumps(store.snapshot("web", "s1").cards[0].view_payload)


def test_memory_database_and_cache_overlap_does_not_double_count(store):
    original = add(store)
    memory_newer = replace(original, token_active=False, view_revision=original.view_revision + 1)
    assert effective_cards((original,), (original,)) == (original,)
    assert effective_cards((original,), (memory_newer,)) == ()
    assert effective_cards((memory_newer,), (original,)) == ()
    with pytest.raises(CardConflictError):
        effective_cards((original,), (replace(original, view_tokens=1),))


def test_remeter_only_updates_view_not_raw(store):
    original = add(store)
    alternate = CardStore(store.root, "alice", meter=CardMeter(key="alternate", counter=lambda _: 7))
    result = alternate.remeter("web", "s1")
    assert result.history_tokens == 15
    assert result.cards[0].raw_tokens == original.raw_tokens
    assert result.cards[0].raw_payload == original.raw_payload
    assert result.cards[0].view_revision > original.view_revision


def test_closed_or_deleted_sessions_reject_late_append(store):
    add(store)
    store.close("web", "s1")
    with pytest.raises(CardSessionClosedError):
        add(store)
    with pytest.raises(CardSessionClosedError):
        store.ensure_session("web", "s1")


def test_new_engine_never_imports_or_deletes_legacy_history(store):
    legacy = store.root / "users" / "alice" / "history"
    legacy.mkdir(exist_ok=True)
    old = legacy / "history.sqlite3"
    old.write_bytes(b"old-user-data-must-remain-unchanged")
    add(store)
    assert old.read_bytes() == b"old-user-data-must-remain-unchanged"


def test_unknown_future_schema_is_rejected_without_mutation(store):
    with store.db(write=True) as db:
        db.execute("PRAGMA user_version=999")
    before = store.path.read_bytes()
    from run.infra import SchemaMigrationError
    with pytest.raises(SchemaMigrationError):
        store.snapshot("web", "s1")
    assert store.path.read_bytes() == before


def test_schema_upgrade_preserves_raw_tools_and_corrects_response_terminal_status(store):
    from run.cards import IntegrationStore
    from run.cards.schema import SCHEMA, SCHEMA_VERSION
    integration = IntegrationStore(store, "web", "s1", "schema-upgrade")
    integration.start()
    execution, _ = integration.register_tool("call", {"name": "work", "arguments": {"value": "original"}})
    integration.finish("cancelled", metadata={"status": "partial"})
    before = store.raw_page("web", "s1")
    # Reconstruct the old CHECK on this temporary test database only.
    with sqlite3.connect(store.path) as db:
        load_simple(db)
        db.execute("PRAGMA foreign_keys=OFF")
        start = SCHEMA.index("CREATE TABLE IF NOT EXISTS card_integrations")
        end = SCHEMA.index("CREATE INDEX IF NOT EXISTS idx_integrations_session")
        old = SCHEMA[start:end].replace("card_integrations (", "old_integrations (", 1)
        old = old.replace("'completed','limited','partial','failed'", "'completed','failed'")
        db.execute(old)
        db.execute("INSERT INTO old_integrations SELECT * FROM card_integrations")
        db.execute("DROP TABLE card_integrations")
        db.execute("ALTER TABLE old_integrations RENAME TO card_integrations")
        db.execute("PRAGMA user_version=3")
    with store.db() as db:
        assert db.execute("PRAGMA user_version").fetchone()[0] == SCHEMA_VERSION
        assert db.execute("SELECT status FROM card_integrations").fetchone()[0] == "partial"
        assert db.execute("SELECT execution_id FROM card_tool_executions").fetchone()[0] == execution["execution_id"]
        assert db.execute("PRAGMA foreign_key_check").fetchall() == []
    assert store.raw_page("web", "s1") == before
    backups = list(store.path.parent.glob("cards.sqlite3.bak.v3.*"))
    assert len(backups) == 1
    with sqlite3.connect(backups[0]) as db:
        assert db.execute("PRAGMA user_version").fetchone()[0] == 3


def test_schema_five_upgrade_indexes_absorption_and_preserves_compressed_history(store):
    from run.cards.schema import SCHEMA_VERSION

    for index in range(4):
        add(store, f"retained message {index} " + "x" * 2000)
    store.replace_prefix(batch(store), summary())
    before = store.snapshot("web", "s1")
    raw = store.raw_page("web", "s1")
    with closing(sqlite3.connect(store.path)) as db, db:
        db.execute("DROP INDEX IF EXISTS idx_cards_absorbed")
        db.execute("PRAGMA user_version=5")

    with store.db() as db:
        assert db.execute("PRAGMA user_version").fetchone()[0] == SCHEMA_VERSION
        plan = db.execute(
            "EXPLAIN QUERY PLAN SELECT rowid FROM context_cards WHERE absorbed_by=?",
            (raw[0].card_id,),
        ).fetchall()
        assert any("idx_cards_absorbed" in row[3] for row in plan)
        assert db.execute(
            "SELECT count(*) FROM card_text_fts WHERE card_text_fts MATCH 'retained'"
        ).fetchone()[0] == 4
        assert db.execute("PRAGMA foreign_key_check").fetchall() == []
    assert store.snapshot("web", "s1") == before
    assert store.raw_page("web", "s1") == raw
    backups = list(store.path.parent.glob("cards.sqlite3.bak.v5.*"))
    assert len(backups) == 1
    with closing(sqlite3.connect(backups[0])) as db:
        assert db.execute("PRAGMA user_version").fetchone()[0] == 5
        assert db.execute(
            "SELECT count(*) FROM sqlite_master WHERE name='idx_cards_absorbed'"
        ).fetchone()[0] == 0
    with store.db():
        pass
    assert list(store.path.parent.glob("cards.sqlite3.bak.v5.*")) == backups


def test_schema_seven_to_eight_adds_empty_tag_tables_without_rewriting_history(store):
    from run.cards import CARD_SCHEMA_VERSION, IntegrationStore
    from run.history import update_session_marks

    integration = IntegrationStore(store, "web", "s1", "tag-upgrade")
    integration.start()
    integration.finish("cancelled", metadata={"status": "partial"})
    raw = add(store, "原始正文")
    update_session_marks(store.root, "alice", "web", "s1", favorite=True, pinned=True)
    before = store.session("web", "s1")
    with closing(sqlite3.connect(store.path)) as db, db:
        db.execute("DROP TABLE history_tag_archives")
        db.execute("DROP TABLE history_tags")
        db.execute("PRAGMA user_version=7")
    with store.db() as db:
        assert db.execute("PRAGMA user_version").fetchone()[0] == CARD_SCHEMA_VERSION == 10
        assert db.execute("SELECT status FROM card_integrations").fetchone()[0] == "cancelled"
        assert db.execute("SELECT count(*) FROM history_tags").fetchone()[0] == 0
        assert db.execute("SELECT count(*) FROM history_tag_archives").fetchone()[0] == 0
        assert db.execute("PRAGMA foreign_key_check").fetchall() == []
    assert store.raw_page("web", "s1") == (raw,)
    assert store.session("web", "s1") == before
    backup, = store.path.parent.glob("cards.sqlite3.bak.v7.*")
    with closing(sqlite3.connect(backup)) as db:
        assert db.execute("PRAGMA user_version").fetchone()[0] == 7
        assert db.execute("SELECT name FROM sqlite_master WHERE name='history_tags'").fetchone() is None


def test_schema_seven_upgrade_failure_rolls_back_versions_and_new_tables(store):
    from run.infra import SchemaMigrationError

    raw = add(store, "不会丢失")
    with closing(sqlite3.connect(store.path)) as db, db:
        db.execute("DROP TABLE history_tag_archives")
        db.execute("DROP TABLE history_tags")
        db.execute("INSERT INTO card_bindings(binding_key,session_key) VALUES('invalid','missing')")
        db.execute("PRAGMA user_version=7")
    with pytest.raises(SchemaMigrationError, match="外键校验失败"), store.db():
        pytest.fail("invalid temporary v7 database was accepted")
    with closing(sqlite3.connect(store.path)) as db:
        assert db.execute("PRAGMA user_version").fetchone()[0] == 7
        assert db.execute("SELECT name FROM sqlite_master WHERE name='history_tags'").fetchone() is None
        assert db.execute("SELECT raw_payload FROM context_cards WHERE card_id=?", (raw.card_id,)).fetchone()[0] == raw.raw_payload_json


def test_metadata_upgrade_backfills_and_tracks_writers_transactionally(store):
    from run.cards import IntegrationStore
    integration = IntegrationStore(store, "web", "s1", "metadata-upgrade")
    integration.start()
    integration.finish("partial", metadata={
        "usage": {"total_tokens": 123}, "provider_request_diagnostics": ["large-private-detail"],
    })
    raw = store.raw_page("web", "s1")
    with closing(sqlite3.connect(store.path)) as db, db:
        db.execute("DROP TRIGGER integration_metadata_insert")
        db.execute("DROP TRIGGER integration_metadata_update")
        db.execute("DROP TABLE card_integration_metadata")
        db.execute("PRAGMA user_version=6")
    with store.db() as db:
        saved = json.loads(db.execute("SELECT value_json FROM card_integration_metadata").fetchone()[0])
        assert saved["usage"]["total_tokens"] == 123
        assert "provider_request_diagnostics" not in saved
        assert db.execute("PRAGMA foreign_key_check").fetchall() == []
    assert store.raw_page("web", "s1") == raw
    assert len(list(store.path.parent.glob("cards.sqlite3.bak.v6.*"))) == 1
    with pytest.raises(RuntimeError), store.db(write=True) as db:
        db.execute("UPDATE card_integrations SET record_json=json_set(record_json,'$.withdrawn',1)")
        assert json.loads(db.execute("SELECT value_json FROM card_integration_metadata").fetchone()[0])["withdrawn"] == 1
        raise RuntimeError("rollback")
    with store.db(write=True) as db:
        assert not json.loads(db.execute("SELECT value_json FROM card_integration_metadata").fetchone()[0])["withdrawn"]
        db.execute("UPDATE card_integrations SET record_json=json_set(record_json,'$.withdrawn',1)")
    with store.db() as db:
        assert json.loads(db.execute("SELECT value_json FROM card_integration_metadata").fetchone()[0])["withdrawn"] == 1


def test_usage_snapshot_does_not_hold_user_write_lock_between_rows(store):
    from run.cards import IntegrationStore
    from run.history.session_api import integration_usage_rows
    integration = IntegrationStore(store, "web", "s1", "usage")
    integration.start()
    integration.finish("partial", metadata={"usage": {"total_tokens": 123}})
    rows = integration_usage_rows(store.root, store.user)
    assert next(rows)["usage"]["total_tokens"] == 123
    with ThreadPoolExecutor(max_workers=1) as executor:
        future = executor.submit(store.ensure_session, "web", "other-space")
        try:
            assert future.result(timeout=1)["session_id"] == "other-space"
        finally:
            rows.close()
