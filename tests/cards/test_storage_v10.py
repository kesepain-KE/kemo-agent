"""End-to-end changes to the durable format, tested only in disposable profiles."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
import json
import sqlite3

import pytest

from run.cards import CardConflictError, CardStore, IntegrationStore, json_text
from run.cards import diagnostics, optimize, schema
from run.history import delete_session
from run.infra import SchemaMigrationError, load_simple


def sample():
    return [{"schema_version": 1, "inputs": [{"sha256": "abc", "size": 3}] * i,
             "sections": {"a": "text"}, "request_id": str(i)} for i in range(1, 65)]


def create(root):
    (root / "users/alice").mkdir(parents=True)
    store = CardStore(root, "alice")
    run = IntegrationStore(store, "web", "topic", "run-1")
    run.start()
    event = store.append("web", "topic", run.id, "user_text", {"text": "桃花源 " * 500}, level="initial")
    run.request_started()
    run.request_finished(accepted_seq=event.seq)
    return store, run


def legacy(root):
    store, run = create(root)
    run.finish("completed", final_payload={"text": "reply"})
    with closing(sqlite3.connect(store.path)) as db, db:
        load_simple(db)
        db.execute("UPDATE context_cards SET view_payload=raw_payload,view_uses_raw=0")
        db.execute("ALTER TABLE context_cards DROP COLUMN view_uses_raw")
        db.execute("DROP TABLE card_request_diagnostics")
        db.execute("UPDATE card_integrations SET record_json=json_set(record_json,"
                   "'$.provider_request_diagnostics',json(?))", (json_text(sample()),))
        db.execute("PRAGMA user_version=9")
    return store, run


def test_legacy_inspection_and_concurrent_upgrade(tmp_path):
    store, run = legacy(tmp_path)
    before = store.path.read_bytes()
    assert list(run.request_diagnostics()) == sample()
    assert store.path.read_bytes() == before and not list(store.path.parent.glob("*.bak.*"))
    with ThreadPoolExecutor(max_workers=2) as pool:
        snapshots = list(pool.map(lambda _: store.snapshot("web", "topic"), range(2)))
    assert snapshots[0] == snapshots[1]
    assert all(card.raw_payload == card.view_payload for card in snapshots[0].cards)
    with store.db() as db:
        assert db.execute("PRAGMA user_version").fetchone()[0] == schema.SCHEMA_VERSION == 12
        assert db.execute("SELECT sum(view_uses_raw) FROM context_cards").fetchone()[0] == 0
        assert db.execute("SELECT count(*) FROM card_request_diagnostics").fetchone()[0] == 0
    assert list(run.request_diagnostics()) == sample()
    backup, = store.path.parent.glob("cards.sqlite3.bak.v9.*")
    with closing(sqlite3.connect(backup)) as db:
        assert db.execute("PRAGMA user_version").fetchone()[0] == 9


def test_schema_failure_after_ddl_rolls_back(tmp_path, monkeypatch):
    store, run = legacy(tmp_path)
    install = schema.add_storage_schema

    def fail(db):
        install(db)
        raise RuntimeError("after schema")

    monkeypatch.setattr(schema, "add_storage_schema", fail)
    with pytest.raises(SchemaMigrationError, match="after schema"):
        store.snapshot("web", "topic")
    with closing(sqlite3.connect(store.path)) as db:
        assert db.execute("PRAGMA user_version").fetchone()[0] == 9
        assert "view_uses_raw" not in {r[1] for r in db.execute("PRAGMA table_info(context_cards)")}
        assert not db.execute("SELECT name FROM sqlite_schema WHERE name='card_request_diagnostics'").fetchall()
    assert list(run.request_diagnostics()) == sample()


@pytest.mark.parametrize("invalid", ["wrong", None, 0, False, {}, {"records": []},
                                    [{"schema_version": 2, "inputs": [], "input_prefix_count": 1}]])
def test_bad_diagnostics_refused_before_finish(tmp_path, invalid):
    store, run = create(tmp_path)
    before = store.snapshot("web", "topic")
    with pytest.raises(CardConflictError, match="诊断格式"):
        run.finish("completed", final_payload={"text": "end"}, metadata={diagnostics.FIELD: invalid})
    assert before == store.snapshot("web", "topic")
    with store.db() as db:
        assert not db.execute("SELECT response_closed FROM card_integrations").fetchone()[0]
        assert not db.execute("SELECT 1 FROM card_request_diagnostics").fetchone()
    run.finish("completed", final_payload={"text": "ok"}, metadata={diagnostics.FIELD: []})
    assert list(run.request_diagnostics()) == []


def test_v9_bad_diagnostic_reference_is_a_read_only_conflict(tmp_path):
    store, run = legacy(tmp_path)
    with closing(sqlite3.connect(store.path)) as db, db:
        db.execute("UPDATE card_integrations SET record_json=?", (json_text({diagnostics.REFERENCE: "0" * 64}),))
    before = store.path.read_bytes()
    with pytest.raises(CardConflictError, match="诊断缺失"):
        list(run.request_diagnostics())
    assert store.path.read_bytes() == before and not list(store.path.parent.glob("*.bak.*"))
    with closing(sqlite3.connect(":memory:")) as db:
        db.set_authorizer(lambda *_: sqlite3.SQLITE_DENY)
        with pytest.raises(sqlite3.DatabaseError, match="authorized"):
            diagnostics.read_diagnostic_records(db, run.id, {diagnostics.REFERENCE: "0" * 64})


def test_diagnostic_commit_scope_integrity_and_purge(tmp_path):
    store, run = create(tmp_path)
    records = sample()
    metadata = {diagnostics.FIELD: records, "usage": {"total_tokens": 72}}
    with store.db(write=True) as db:
        assert tuple(db.execute("SELECT view_payload,view_uses_raw FROM context_cards").fetchone()) == ("null", 1)
        with pytest.raises(sqlite3.IntegrityError):
            db.execute("UPDATE context_cards SET view_kind='summary'")
        db.execute("""CREATE TRIGGER stop_finish BEFORE UPDATE OF response_closed ON card_integrations
                      BEGIN SELECT RAISE(ABORT,'after block'); END""")
    with pytest.raises(sqlite3.IntegrityError, match="after block"):
        run.finish("completed", final_payload={"text": "end"}, metadata=metadata)
    with store.db(write=True) as db:
        assert not db.execute("SELECT 1 FROM card_request_diagnostics").fetchall()
        assert db.execute("SELECT response_closed FROM card_integrations").fetchone()[0] == 0
        assert db.execute("SELECT count(*) FROM context_cards").fetchone()[0] == 1
        db.execute("DROP TRIGGER stop_finish")
    run.finish("completed", final_payload={"text": "end"}, metadata=metadata)
    assert metadata[diagnostics.FIELD] == sample()
    assert list(run.request_diagnostics()) == records
    with pytest.raises(CardConflictError):
        list(IntegrationStore(store, "web", "other", run.id).request_diagnostics())
    with store.db(write=True) as db:
        record = json.loads(db.execute("SELECT record_json FROM card_integrations").fetchone()[0])
        assert diagnostics.FIELD not in record and record["usage"] == metadata["usage"]
        assert db.execute("SELECT length(payload)<raw_size FROM card_request_diagnostics").fetchone()[0]
        db.execute("UPDATE card_request_diagnostics SET raw_size=1")
    with pytest.raises(CardConflictError, match="完整性"):
        list(run.request_diagnostics())
    delete_session(tmp_path, "alice", "web", "topic")
    with store.db() as db:
        assert not db.execute("SELECT 1 FROM card_request_diagnostics").fetchall()


def test_verified_offline_copy_and_repeat(tmp_path):
    store, run = legacy(tmp_path)
    source = store.path.read_bytes()
    target = store.path.with_name("smaller.sqlite3")
    stats = optimize.compact_history_copy(store.path, target)
    assert stats["shared_views"] == 2 and stats["separated_groups"] == 1
    assert stats["snapshot_bytes"] > stats["output_bytes"]
    assert store.path.read_bytes() == source
    with pytest.raises(FileExistsError):
        optimize.compact_history_copy(store.path, target)
    clone = CardStore(tmp_path, "alice", store_path=target)
    assert list(IntegrationStore(clone, "web", "topic", run.id).request_diagnostics()) == sample()
    with clone.db() as db:
        assert db.execute("SELECT count(*) FROM card_text_fts WHERE card_text_fts MATCH '桃花源'").fetchone()[0]
        assert not db.execute("PRAGMA foreign_key_check").fetchall()
    assert all(card.raw_payload == card.view_payload for card in clone.snapshot("web", "topic").cards)
    second = optimize.compact_history_copy(target, target.with_name("again.sqlite3"))
    assert second["shared_views"] == second["separated_groups"] == 0


def test_final_copy_binds_v9_live_wal_to_logical_receipt(tmp_path):
    store, run = legacy(tmp_path)
    target = store.path.with_name("final.sqlite3")
    wal = store.path.with_name(store.path.name + "-wal")
    with closing(sqlite3.connect(store.path)) as writer:
        load_simple(writer)
        writer.execute("PRAGMA wal_autocheckpoint=0")
        writer.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        main = store.path.read_bytes()
        writer.execute("INSERT INTO history_tags VALUES(1,'wal-only-tag','wal-only-tag','A','A')")
        writer.execute("INSERT INTO history_tag_archives SELECT 1,source,session_id,generation,'A' FROM card_sessions")
        writer.commit()
        committed = wal.read_bytes()
        assert b"wal-only-tag" in committed and b"wal-only-tag" not in main
        stats = optimize.compact_history_copy(store.path, target, final=True)
        assert store.path.read_bytes() == main and wal.read_bytes() == committed
        assert writer.execute("PRAGMA user_version").fetchone()[0] == 9
    assert stats["mode"] == "final" and not stats["source_changed"]
    assert stats["source"]["file_id"] == str(store.path.stat().st_ino)
    assert stats["source"]["path"] == str(store.path.resolve())
    assert stats["source_version"] == 9 and stats["target_version"] == schema.SCHEMA_VERSION == 12
    assert stats["data_version_before"] == stats["data_version_after"]
    assert stats["snapshot_watermark"] == {"sessions": 1, "seq_total": 2, "view_epoch_total": 0}
    assert stats["source_logical_sha256"] == stats["logical_sha256"]
    clone = CardStore(tmp_path, "alice", store_path=target)
    with clone.db() as db:
        assert optimize._logical_digest(db).hex() == stats["logical_sha256"]
        assert db.execute("SELECT name FROM history_tags JOIN history_tag_archives ON tag_id=id").fetchone()[0] == "wal-only-tag"
        assert db.execute("SELECT count(*) FROM card_text_fts WHERE card_text_fts MATCH '桃花源'").fetchone()[0]
        assert db.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
    assert list(IntegrationStore(clone, "web", "topic", run.id).request_diagnostics()) == sample()


@pytest.mark.parametrize("final", [False, True])
def test_online_snapshot_reports_write_but_final_refuses_it(tmp_path, monkeypatch, final):
    store, run = create(tmp_path)
    run.finish("completed", final_payload={"text": "end"})
    build = optimize._build
    target = store.path.with_name("copy.sqlite3")

    def change_tag(staged):
        result = build(staged)
        # No new message, no change to max seq or epoch.
        with store.db(write=True) as db:
            db.execute("INSERT INTO history_tags VALUES(1,'later','later','A','A')")
        return result

    monkeypatch.setattr(optimize, "_build", change_tag)
    if final:
        with pytest.raises(SchemaMigrationError, match="源库已变化"):
            optimize.compact_history_copy(store.path, target, final=True)
        assert not target.exists()
    else:
        stats = optimize.compact_history_copy(store.path, target)
        assert stats["mode"] == "snapshot" and stats["source_changed"]
        assert stats["source_logical_sha256"] is None
        assert stats["data_version_before"] != stats["data_version_after"]
        with closing(sqlite3.connect(target)) as db:
            assert not db.execute("SELECT 1 FROM history_tags").fetchone()
    with store.db() as db:
        assert db.execute("SELECT name FROM history_tags").fetchone()[0] == "later"


@pytest.mark.parametrize("fault", ["identity", "digest", "sidecar", "target", "space"])
def test_final_copy_fails_closed_without_overwriting(tmp_path, monkeypatch, fault):
    store, run = legacy(tmp_path)
    before = store.path.read_bytes()
    target = store.path.with_name("checked.sqlite3")
    collision = target.with_name(target.name + "-journal") if fault == "sidecar" else target
    build = optimize._build

    def inject(staged):
        compacted, stats = build(staged)
        if fault == "identity":
            monkeypatch.setattr(optimize, "_identity", lambda _: {"file_id": "other"})
        elif fault == "digest":
            stats["logical_sha256"] = "0" * 64
        elif fault in ("sidecar", "target"):
            collision.write_bytes(b"not ours")
        return compacted, stats

    monkeypatch.setattr(optimize, "_build", inject)
    if fault == "space":
        from types import SimpleNamespace
        monkeypatch.setattr(optimize.shutil, "disk_usage", lambda _: SimpleNamespace(free=1))
        monkeypatch.setattr(optimize, "backup_database", lambda *_: pytest.fail("preflight must run before backup"))
    if fault in ("sidecar", "target"):
        with pytest.raises(FileExistsError):
            optimize.compact_history_copy(store.path, target, final=True)
        assert collision.read_bytes() == b"not ours"
    else:
        with pytest.raises(SchemaMigrationError, match={"identity": "身份", "digest": "摘要", "space": "空间不足"}[fault]):
            optimize.compact_history_copy(store.path, target, final=True)
    assert target.exists() == (fault == "target") and store.path.read_bytes() == before
    assert list(run.request_diagnostics()) == sample()


@pytest.mark.parametrize("suffix", ["", " WITHOUT ROWID"])
def test_copy_refuses_unverified_extra_tables(tmp_path, suffix):
    store, _ = legacy(tmp_path)
    with closing(sqlite3.connect(store.path)) as db:
        db.execute("CREATE TABLE unrelated(id TEXT PRIMARY KEY)" + suffix)
    target = store.path.with_name("unverified.sqlite3")
    with pytest.raises(SchemaMigrationError, match="行号校验"):
        optimize.compact_history_copy(store.path, target)
    assert not target.exists()


def test_unpublished_on_mismatch_and_rejects_sidecar(tmp_path, monkeypatch):
    store, _ = legacy(tmp_path)
    source = store.path.read_bytes()
    target = tmp_path / "copy.sqlite3"
    original = optimize._compact

    def corrupt(db):
        result = original(db)
        db.execute("UPDATE context_cards SET view_tokens=view_tokens+1")
        return result

    monkeypatch.setattr(optimize, "_compact", corrupt)
    with pytest.raises(SchemaMigrationError, match="拒绝发布"):
        optimize.compact_history_copy(store.path, target)
    assert not target.exists() and store.path.read_bytes() == source
    target.with_name(target.name + "-wal").write_bytes(b"not ours")
    with pytest.raises(FileExistsError):
        optimize.compact_history_copy(store.path, target)
    assert not target.exists()


def test_copy_includes_committed_wal_and_keeps_fts_gaps_summary_and_withdrawal(tmp_path):
    from run.cards.compaction import select_batch
    from run.history.session_api import withdraw_last_integration
    from tests.cards.test_store import summary

    store, run = create(tmp_path)
    run.finish("completed", final_payload={"text": "old"})
    with store.wal_session():
        keep = IntegrationStore(store, "web", "keep", "keep-1")
        keep.start()
        card = store.append("web", "keep", keep.id, "user_text", {"text": "鹦鹉洲"}, level="initial")
        keep.request_started()
        keep.request_finished(accepted_seq=card.seq)
        keep.finish("completed", final_payload={"text": "answer " * 1200}, metadata={diagnostics.FIELD: sample()})
        assert delete_session(tmp_path, "alice", "web", "topic") == 1
        store.replace_prefix(select_batch(store.snapshot("web", "keep"), full_history=True), summary())
        last = IntegrationStore(store, "web", "keep", "keep-2")
        last.start()
        event = store.append("web", "keep", last.id, "user_text", {"text": "撤回"}, level="initial")
        last.request_started()
        last.request_finished(accepted_seq=event.seq)
        last.finish("completed", final_payload={"text": "end"}, metadata={diagnostics.FIELD: sample()})
        withdraw_last_integration(tmp_path, "alice", "web", "keep", expected_integration_id=last.id,
                                  expected_integration_count=2, expected_prompt="撤回")
        raw, snapshot = store.raw_page("web", "keep"), store.snapshot("web", "keep")
        assert any(c.view_kind == "summary" for c in snapshot.cards)
        assert not raw[-1].token_active
        wal = store.path.with_name(store.path.name + "-wal")
        before = store.path.read_bytes(), wal.read_bytes()
        assert before[1]
        target = store.path.with_name("copy.sqlite3")
        optimize.compact_history_copy(store.path, target)
        assert (store.path.read_bytes(), wal.read_bytes()) == before
    clone = CardStore(tmp_path, "alice", store_path=target)
    assert clone.raw_page("web", "keep") == raw and clone.snapshot("web", "keep") == snapshot
    assert list(IntegrationStore(clone, "web", "keep", last.id).request_diagnostics()) == sample()
    with clone.db() as db:
        assert db.execute("SELECT rowid FROM card_text_fts WHERE card_text_fts MATCH '鹦鹉洲'").fetchone()[0] > 2
        assert json.loads(db.execute("SELECT record_json FROM card_integrations WHERE integration_id=?",
                                     (last.id,)).fetchone()[0])["withdrawn"]


def test_copy_keeps_open_native_checkpoint(tmp_path):
    from run.cards import DynamicTail, RequestSnapshot
    from run.conversation.native_fidelity import NativeFidelity
    from tests.cards.test_native_replay_migration import response, setup_native

    store, run = setup_native(tmp_path)
    snap = RequestSnapshot(store.snapshot("web", "native"), "fixed", DynamicTail(), "[]")
    working = NativeFidelity(run.id)
    run.request_started()
    working.accept_and_checkpoint(run, response(), snapshot=snap, continuation_required=True)
    target = store.path.with_name("copy.sqlite3")
    optimize.compact_history_copy(store.path, target, final=True)
    clone = CardStore(tmp_path, "alice", store_path=target)
    restored = NativeFidelity.restore(IntegrationStore(clone, "web", "native", run.id))
    assert restored.batches == working.batches and restored.fixed == working.fixed
    assert restored.request_extensions(snap) == working.request_extensions(snap)


def test_incomplete_archive_and_broken_references_never_publish(tmp_path):
    folder = tmp_path / "users/fixture"
    folder.mkdir(parents=True)
    source, target = folder / "fake.sqlite3", tmp_path / "new.sqlite3"
    with closing(sqlite3.connect(source)) as db:
        db.execute("PRAGMA user_version=9")
    before = source.read_bytes()
    with pytest.raises(SchemaMigrationError, match="缺少必要结构"):
        optimize.compact_history_copy(source, target)
    with pytest.raises(SchemaMigrationError, match="缺少必要结构"):
        with CardStore(tmp_path, "fixture", store_path=source).db():
            pytest.fail("incomplete v9 database must not be initialized")
    assert not target.exists() and source.read_bytes() == before
    store, run = create(tmp_path)
    run.finish("completed", final_payload={"text": "end"}, metadata={diagnostics.FIELD: sample()})
    with store.db(write=True) as db:
        db.execute("UPDATE card_request_diagnostics SET payload=CAST(payload||x'0000' AS BLOB)")
    with pytest.raises(CardConflictError, match="完整性"):
        list(run.request_diagnostics())
    with store.db(write=True) as db:
        db.execute("DELETE FROM card_request_diagnostics")
    with pytest.raises(CardConflictError, match="缺失"):
        optimize.compact_history_copy(store.path, target)
    assert not target.exists()


def test_oversized_group_kept_in_full_and_invalid_inline_refused(tmp_path, monkeypatch):
    store, run = create(tmp_path)
    monkeypatch.setattr(diagnostics, "_MAX_DECODED", 100)
    run.finish("completed", final_payload={"text": "end"}, metadata={diagnostics.FIELD: sample()})
    assert list(run.request_diagnostics()) == sample()
    with store.db(write=True) as db:
        assert not db.execute("SELECT 1 FROM card_request_diagnostics").fetchall()
        db.execute("UPDATE card_integrations SET record_json=?", (json_text({diagnostics.FIELD: "wrong"}),))
    with pytest.raises(CardConflictError, match="内联"):
        list(run.request_diagnostics())
