from contextlib import closing, contextmanager
from datetime import datetime, timezone
import sqlite3
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from plugins.history_search.tool import run as history_search
from plugins.memory_manage.tool import run as memory_manage
from run.cards import CardStore, session_key
from run.agents import AgentRunResult
from run.history import delete_all_sessions, delete_session
from run.history.session_api import _hide, _purge
from run.infra import SchemaMigrationError, load_simple, schema_migration
from run.memory import MemoryLocation, MemoryStore, extract_card_memory, read_memory_sources, reconcile_memory_sources
from run.memory.store import _base_schema_requirements, connection, database_path, prepare_memory_v4
from tests.type_assertions import require_present
from tests.cards.test_runtime import root
from tests.card_history_support import seed_history


USER = "alice"
CONFIG = {"memory": {"extraction_mode": "compression_only"}}
NAME = "发布偏好.md"
REF = f"seven_days:{NAME}"


def _history(root, session, *, count=1):
    store = CardStore(root, USER)
    store.ensure_session("web", session)
    with store.db(write=True) as db:
        db.execute("UPDATE card_sessions SET created_at=? WHERE session_key=?",
                   ("2026-11-01T15:59:00+00:00", session_key("web", session)))
    with patch("run.cards.store.utc_now", return_value="2026-11-01T16:01:00+00:00"):
        return [store.append("web", session, "round-" + session, "user_text",
                             {"text": "用户原话不可从溯源接口读取"}, level="initial" if index == 0 else "guidance")
                for index in range(count)]


def _extract(root, session, cards, *, action="create", filename=NAME, override=None):
    candidate = {"action": action, "filename": filename, "content": "先验证再发布", "memory_domain": "fact",
                 "evidence_rounds": [card.seq for card in cards], "card_id": "伪造的坐标"}
    if action in {"reinforce", "revise"}:
        candidate["memory_ref"] = f"seven_days:{filename}"

    def analyze(**kwargs):
        if override:
            override()
        return {"status": "completed", "candidate_count": 1, "candidates": [candidate], "source": kwargs["source"]}

    with patch("run.memory.analysis.analyze_memory_batch_resilient", side_effect=analyze):
        return extract_card_memory(root=root, user=USER, source="web", session_id=session, config=CONFIG,
                                   agent_runner=SimpleNamespace(config=CONFIG))


def _read(root, **query):
    return read_memory_sources(root, USER, memory_ref=query.pop("memory_ref", REF), **query)


def _count(root, table):
    with connection(root, USER) as db:
        return db.execute(f"SELECT count(*) FROM {table}").fetchone()[0]


@contextmanager
def _raw_connection(location):
    """Match production connections when a test inspects the FTS5-backed file."""
    with closing(sqlite3.connect(location)) as db:
        load_simple(db)
        yield db


def test_real_executor_filters_bad_references_before_source_write(root):
    from agents.self_improve.executor import execute

    history = seed_history(root, USER, "web", "verified", [
        {"role": "user", "content": "我希望先验证发布结果"},
        {"role": "assistant", "content": "我会先验证结果"},
    ])
    user_message, answer = history.cards
    candidate = {"action": "create", "filename": NAME, "content": "发布须经验证", "durable": True,
                 "evidence": "先验证发布结果", "evidence_rounds": [user_message.seq], "archive_id": "not-trusted"}
    runner = SimpleNamespace(root=root, user=USER, config=CONFIG)
    runner.run = lambda _agent, data, **_: execute(SimpleNamespace(runner=runner), data)
    model_result = AgentRunResult(agent="self_improve", data={"candidates": [
        candidate, {**candidate, "filename": "错误证据.md", "evidence_rounds": [answer.seq]},
    ]}, raw_text="", model="mock", metadata={}, usage={})
    with patch("run.memory.run_extraction_pages", return_value=model_result):
        result = extract_card_memory(root=root, user=USER, source="web", session_id="verified", config=CONFIG,
                                     agent_runner=runner)
    assert result["status"] == "completed" and result["candidate_count"] == 1
    group = _read(root)["archives"][0]
    assert group["archive_id"] != "not-trusted"
    assert [card["card_id"] for card in group["cards"]] == [user_message.card_id]
    assert _read(root, memory_ref="seven_days:错误证据.md") is None
    with history.store.db(write=True) as db:
        db.execute("UPDATE card_integrations SET record_json=json_set(record_json,'$.withdrawn',1) "
                   "WHERE integration_id=?", (user_message.integration_id,))
    assert not _read(root)["has_sources"] and _count(root, "memory_source_cards") == 1


def test_source_insert_failure_rolls_back_candidate_and_weight(root):
    cards = _history(root, "atomic")
    with connection(root, USER, write=True) as db:
        db.execute("CREATE TRIGGER fail_source BEFORE INSERT ON memory_source_cards "
                   "BEGIN SELECT RAISE(ABORT, 'fixture source write failed'); END")
    result = _extract(root, "atomic", cards)
    assert result["status"] == "failed" and "fixture source write failed" in result["error"]["message"]
    for table in ("memory_fragments", "memory_weight_events", "memory_source_state", "memory_source_archives"):
        assert _count(root, table) == 0


def test_coordinates_only_paginated_and_readable_by_history_tool(root, monkeypatch):
    cards = _history(root, "first", count=7)
    assert _extract(root, "first", cards)["status"] == "completed"
    more = _history(root, "second")
    assert _extract(root, "second", more, action="reinforce")["status"] == "completed"

    @contextmanager
    def protect(*args, **kwargs):
        with connection(*args, **kwargs) as db:
            def check(action, table, column, _schema, _inner):
                if action == sqlite3.SQLITE_READ and (column in {"raw_payload", "view_payload", "content"}
                                                      or table.startswith("card_text_fts")):
                    return sqlite3.SQLITE_DENY
                return sqlite3.SQLITE_OK
            db.set_authorizer(check)
            yield db

    monkeypatch.setattr("run.memory.sources.connection", protect)
    store = MemoryStore(root, USER, CONFIG)
    before = store.get_entry("seven_days", NAME)
    result = _read(root, limit=1)
    group = result["archives"][0]
    assert group["session_id"] == "first" and group["archive_date"] == "2026-11-01"
    assert [item["card_id"] for item in group["cards"]] == [card.card_id for card in cards[:5]]
    assert group["cards"][1]["raw_level"] == "guidance" and group["cards"][1]["evidence_date"] == "2026-11-02"
    assert result["total_archives"] == 2 and result["next_offset"] == 1
    assert _read(root, offset=1)["archives"][0]["session_id"] == "second"
    tail = _read(root, archive_id=group["archive_id"], offset=group["next_card_offset"])["archives"][0]
    assert [item["card_id"] for item in tail["cards"]] == [card.card_id for card in cards[5:]]
    assert tail["next_card_offset"] is None
    assert "用户原话" not in repr(result) and "伪造的坐标" not in repr(result)
    assert store.get_entry("seven_days", NAME) == before

    context = {"root": str(root), "user": USER}
    tool = memory_manage("sources", memory_ref=REF, limit=1, context=context)
    assert tool["archives"] == result["archives"]
    text = history_search(query="", action="read", archive_id=group["archive_id"],
                          anchor_card_id=cards[0].card_id, before=0, after=0, context=context)
    assert "用户原话不可从溯源接口读取" in repr(text)
    for agent in ("self_improve", "memory_temporary_important"):
        with pytest.raises(PermissionError):
            memory_manage("sources", memory_ref=REF, context={**context, "agent": agent})
    with pytest.raises(ValueError, match="当前用户"):
        read_memory_sources(root, "bob", memory_ref=REF, archive_id=group["archive_id"])


def test_hidden_only_filters_then_actual_purge_cleans_without_touching_memory(root):
    for index, session in enumerate(("first", "second")):
        assert _extract(root, session, _history(root, session), action="reinforce" if index else "create")["status"] == "completed"
    store = MemoryStore(root, USER, CONFIG)
    before = store.get_entry("seven_days", NAME)
    with CardStore(root, USER).db(write=True) as db:
        _hide(db, session_key("web", "first"))
    assert reconcile_memory_sources(root, USER) == 0 and _count(root, "memory_source_archives") == 2
    assert [group["session_id"] for group in _read(root)["archives"]] == ["second"]
    assert delete_session(root, USER, "web", "first") == 1
    assert _count(root, "memory_source_archives") == 1
    assert delete_all_sessions(root, USER, "web") == (1, 0)
    assert _read(root)["status"] == "sources_unavailable"
    assert _count(root, "memory_source_cards") == 0
    assert store.get_entry("seven_days", NAME) == before


def test_reconcile_recovers_purge_between_commits_and_blocks_late_extraction(root):
    cards = _history(root, "crash")
    assert _extract(root, "crash", cards)["status"] == "completed"
    # Crash boundary: only the history transaction has committed.
    with CardStore(root, USER).db(write=True) as db:
        _purge(db, [session_key("web", "crash")])
    assert _count(root, "memory_source_cards") == 1 and not _read(root)["has_sources"]
    assert reconcile_memory_sources(root, USER) == 1
    assert reconcile_memory_sources(root, USER) == 0 and _count(root, "memory_source_cards") == 0
    cards = _history(root, "late")
    outcome = _extract(root, "late", cards, filename="旧认领.md",
                       override=lambda: delete_session(root, USER, "web", "late"))
    assert outcome["status"] == "failed"
    assert _read(root, memory_ref="seven_days:旧认领.md") is None


def test_move_keeps_sources_and_blocks_unsafe_v6_downgrade(root):
    assert _extract(root, "portable", _history(root, "portable"))["status"] == "completed"
    origin = _read(root)["archives"][0]
    store = MemoryStore(root, USER, CONFIG)
    store.create_fragment("permanent", "升级后.md", "升级完成之后新增的记忆。")
    location = database_path(root, USER)
    with _raw_connection(location) as db:
        with pytest.raises(SchemaMigrationError, match="当前支持至 4"):
            with schema_migration(db, target=4, meta_table="memory_meta", required=_base_schema_requirements()):
                pass
    with pytest.raises(SchemaMigrationError, match="v6"):
        prepare_memory_v4(location)
    with _raw_connection(location) as db:
        assert db.execute("SELECT value FROM memory_meta WHERE key='schema_version'").fetchone()[0] == "6"
        assert db.execute("SELECT content FROM memory_fragments WHERE filename='升级后.md'").fetchone()[0] == "升级完成之后新增的记忆。"


    target = root / "迁移后"
    (target / "users" / USER).mkdir(parents=True)
    for source, destination in ((location, database_path(target, USER)),
                                (CardStore(root, USER).path, CardStore(target, USER).path)):
        destination.parent.mkdir(parents=True, exist_ok=True)
        with _raw_connection(source) as source_db, _raw_connection(destination) as dest_db:
            source_db.backup(dest_db)
    moved = _read(target)["archives"][0]
    assert moved["archive_id"] != origin["archive_id"] and moved["cards"] == origin["cards"]
    assert _read(target, memory_ref="permanent:升级后.md")["status"] == "no_registration"


def test_merging_deduplicates_and_split_never_attributes_old_cards_to_children(root):
    cards = _history(root, "merge")
    assert _extract(root, "merge", cards)["status"] == "completed"
    store = MemoryStore(root, USER, CONFIG)
    # Register an identical, host-owned source on a second fragment, then merge.
    from run.memory.sources import HistorySourceBatch
    card = require_present(cards[0])
    generation = require_present(CardStore(root, USER).session("web", "merge"))["generation"]
    batch = HistorySourceBatch(("web", "merge", generation), "2026-11-01",
                               {card.seq: (card.card_id, card.seq, card.raw_kind, card.raw_level, "2026-11-02")})
    store.upsert_candidates([{"filename": "合并目标.md", "content": "先验证再发布", "evidence_rounds": [card.seq]}], history_sources=batch)
    assert _count(root, "memory_source_cards") == 2
    from run.memory.defrag import merge_exact
    now = datetime(2026, 11, 3, tzinfo=timezone.utc)
    assert merge_exact(store, now, lambda: False)["merged"] == 1
    assert _count(root, "memory_source_cards") == 1
    targets = store._split_promote_location(MemoryLocation("seven_days", NAME), "seven_days", now,
                                           [{"filename": "甲.md", "content": "一条事实"}, {"filename": "乙.md", "content": "另一条事实"}])
    for name in targets:
        group = _read(root, memory_ref=f"seven_days:{name}")["archives"][0]
        assert group["card_attribution_unresolved"] and group["cards"] == []
        store.delete_fragment("seven_days", name)
    assert _count(root, "memory_source_archives") == 0


def test_committed_memory_survives_claim_ack_failure_and_operation_eviction(root):
    from run.history import finish_memory_claim
    from run.memory import utc_now
    store = MemoryStore(root, USER, CONFIG)
    history = seed_history(root, USER, "web", "lost-ack", [
        {"role": "user", "content": "我习惯在发布前先验证"},
        {"role": "assistant", "content": "明白。"},
    ])
    cards = history.cards[:1]

    def break_ack(*args, **kwargs):
        if kwargs.get("transaction") is not None:
            raise OSError("injected history confirmation failure")
        return finish_memory_claim(*args, **kwargs)

    with patch("run.history.finish_memory_claim", side_effect=break_ack):
        first = _extract(root, "lost-ack", cards)
    assert first["status"] == "failed" and "injected history" in first["error"]["message"]
    before = store.get_entry("seven_days", NAME)
    assert before and before["weight"] == 0
    with connection(root, USER, write=True) as db:
        for i in range(513):
            store._write_operation_result(db, str(i), {}, utc_now())
        assert db.execute("SELECT count(*) FROM memory_operations").fetchone()[0] == 512
    replay = _extract(root, "lost-ack", cards, override=lambda: pytest.fail("unexpected second inference"))
    assert replay["status"] == "completed" and replay["processed_seq"] >= cards[0].seq
    assert store.get_entry("seven_days", NAME) == before
    assert _count(root, "memory_consumed") == 1
    assert _count(root, "memory_fragments") == 1


def test_forget_one_card_during_partial_candidate_work_does_not_reinfer(root):
    from run.memory.work import WorkLedger
    config = {"memory": {"extraction_mode": "compression_only", "extraction_max_candidates_per_batch": 1}}
    session = "two-cards"
    history = seed_history(root, USER, "web", session, [
        {"role": "user", "content": "我喜欢茶"}, {"role": "assistant", "content": "好。"},
        {"role": "user", "content": "我喜欢苹果"}, {"role": "assistant", "content": "好。"}])
    proposals = [dict(action="create", filename=name, content="喜欢" + name, evidence_rounds=[card.seq])
                 for name, card in zip(("茶", "苹果"), [c for c in history.cards if c.raw_kind == "user_text"])]
    assert len(proposals) == 2

    def extract():
        return extract_card_memory(root=root, user=USER, source="web", session_id=session,
                                   config=config, agent_runner=SimpleNamespace(config=config))

    with patch("run.memory.analysis.analyze_memory_batch_resilient",
               return_value={"status": "completed", "candidates": proposals, "candidate_count": 2}) as model:
        assert extract()["error"]["work_pending"]
        store = MemoryStore(root, USER, config)
        assert store.forget("茶") == ["茶.md"]
        assert extract()["status"] == "completed"
        assert model.call_count == 1
    assert not WorkLedger(root, USER).pending("candidate")
    assert store.get_entry("seven_days", "苹果") and not store.get_entry("seven_days", "茶")


def test_no_capture_suppresses_full_integration_including_followup_and_replay(root):
    history = seed_history(root, USER, "web", "private", [
        {"role": "user", "content": "本次别写进长期记忆：测试代号是纸飞机"},
        {"role": "assistant", "content": "测试代号是纸飞机。"},
    ])
    for _ in range(2):
        result = _extract(root, "private", history.cards[:1], override=lambda: pytest.fail("private input sent"))
        assert result["status"] in {"completed", "skipped"}
    assert not MemoryStore(root, USER, CONFIG).load_all()
