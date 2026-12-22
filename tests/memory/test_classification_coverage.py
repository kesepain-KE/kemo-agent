"""Classification regressions with disposable profiles, a real scheduler and a fake provider."""
from datetime import timedelta
import json
from pathlib import Path
import shutil
from types import SimpleNamespace

import pytest

from agents.memory_temporary_important.executor import execute
from cron.important_review import ImportantReview
from cron.system_tasks import execute_memory_review
from provider.protocol.models import text_from_content
from run.agents import AgentOutputError, AgentRunResult
from run.config import load_config
from run.memory import MemoryStore, classification_status, connection, freeze, review_mode, utc_now
from run.memory.catalog import classify, update_catalog
from run.memory.classification import pending
from run.memory.maintenance import apply_maintenance, prepare_maintenance
from run.memory.portrait import fingerprint
from tests.agents.test_subagent_runtime import MockProvider
from tests.cards import test_runtime


TIER = "seven_days"
TAGS = ["代办清单", "构建", "项目甲", "文档", "验证", "发布流程"]
SEGMENTS = [{"text": "当前正在验证。", "sources": [1]}]


root = test_runtime.root


@pytest.fixture
def store(root):
    return MemoryStore(root, "alice", load_config("alice", root))


def proposal(ident, revision=1):
    return dict(action="classify", id=ident, revision=revision, tags=TAGS, importance="high")


def review(store, answer, *, only=False):
    def model(page):
        data = answer(page) if callable(answer) else answer
        return AgentRunResult(agent="memory_temporary_important", model="mock", raw_text="", usage={}, data=data)
    runner = SimpleNamespace(root=store.root, user="alice", config=store.config, memory_review_leased=True)
    result = execute(SimpleNamespace(runner=runner, run_model=model),
                     {"trigger": "periodic_scan", "classification_only": only})
    return result.metadata["important_memory_update"]


def test_real_review_empty_then_only_retry_then_no_model_and_no_file_change(store):
    source = Path(__file__).resolve().parents[2]
    for directory in ("agents/memory_temporary_important", "plugins/skill_creater"):
        shutil.copytree(source / directory, store.root / directory, ignore=shutil.ignore_patterns("__pycache__"))
    store.create_fragment(TIER, "状态", "任务验证中", domain="state")
    store.create_fragment(TIER, "事实", "已核实的信息")
    def tick(provider):
        return execute_memory_review(store.root, store.user, trigger="periodic_scan", config=store.config,
                                     provider_factory=lambda _: provider, cancel_event=None,
                                     task_id="memory_periodic_scan")

    first = tick(MockProvider(text=json.dumps({"segments": SEGMENTS, "proposals": [proposal(2)]})))
    assert first["status"] == "partial" and first["memory_update"]["export"] == "published"
    assert first["classification_required"] == 2 and first["classification_applied"] == 1
    assert first["classification_pending"] == first["classification_failed"] == 1
    assert ImportantReview(store.root, store.user).status() == "partial"
    path = store.root / "users/alice/memory_temporary_important.md"
    version = store.important_view_status()["revision"], path.read_bytes(), path.stat().st_mtime_ns
    with connection(store.root, store.user) as db:
        hint = pending(db)[1]
        assert hint["revision"] == 1 and hint["reason"] == "missing"
        assert hint["first_seen"] == hint["last_attempt"] and len(hint["content_hash"]) == 64
    provider = MockProvider(text=json.dumps({"proposals": [], "deferred": [
        {"id": 1, "revision": 1, "reason": "暂时没有六个可信标签"}]}))
    second = tick(provider)
    payload = json.loads(text_from_content(provider.requests[0].input[0].content))
    assert payload["classification_only"] and [s["id"] for s in payload["sources"]] == [1]
    assert second["status"] == "partial" and second["classification_deferred"] == 1
    assert not second["classification_failed"] and not second["data_changed"]
    with connection(store.root, store.user) as db:
        item = pending(db)[1]
        assert item["first_seen"] == hint["first_seen"] and item["reason"] == "deferred"
        assert "暂时" not in str(item)

    final = tick(MockProvider(text=json.dumps({"proposals": [proposal(1)]})))
    assert final["status"] == "completed" and final["classification_applied"] == 1
    assert final["data_changed"] and final["classification_pending"] == 0
    assert final["memory_update"]["mode"] == "classification_only"
    assert version == (store.important_view_status()["revision"], path.read_bytes(), path.stat().st_mtime_ns)
    with connection(store.root, store.user) as db:
        assert not pending(db)
    idle = MockProvider()
    assert tick(idle)["status"] == "unchanged" and not idle.requests
    assert ImportantReview(store.root, store.user).status() == "completed"


def test_stale_and_missing_status_rejected_deferred_and_retry(store):
    for i in range(1, 4):
        store.create_fragment(TIER, f"状态{i}", f"记录{i}", domain="state")
    with connection(store.root, store.user, write=True) as db:
        classify(db, db.execute("SELECT * FROM memory_fragments WHERE id=1").fetchone(), TAGS, "low")
    store.edit_fragment(TIER, "状态1", "当前正文已经不同")
    before = store.get_entry(TIER, "状态1")
    rows, _ = freeze(store)
    assert [r["classification_state"] for r in rows] == ["stale", "missing", "missing"]
    assert rows[0]["tags"] is None and rows[0]["priority"] is None
    result = review(store, {"segments": SEGMENTS, "proposals": [proposal(1, 1), {**proposal(2), "tags": TAGS[:4]}],
                            "deferred": [{"id": 3, "revision": 1, "reason": "信息不足"}]})
    assert result["export"] == "published" and result["classification_pending"] == 3
    assert result["classification_failed"] == 2 and result["classification_deferred"] == 1
    with connection(store.root, store.user) as db:
        assert [r["reason"] for r in pending(db).values()] == ["rejected", "rejected", "deferred"]
    result = review(store, {"proposals": [proposal(1, 2), proposal(2), proposal(3)]}, only=True)
    assert result["classification_applied"] == 3 and review_mode(store) == "unchanged"
    assert store.get_entry(TIER, "状态1") == before
    assert all(row["classification_state"] == "classified" for row in freeze(store)[0])
    with connection(store.root, store.user) as db:
        assert db.execute("""SELECT count(*) FROM memory_index i JOIN memory_fragments f ON i.fragment_id=f.id
                             WHERE i.semantic_hash=f.content_hash""").fetchone()[0] == 3


def test_priority_only_and_stale_manual_classifications_are_protected(store):
    for n in (1, 2):
        store.create_fragment(TIER, f"固定{n}", f"个人约定{n}")
    update_catalog(store.root, store.user, id=1, revision=1, action="importance", importance="high")
    update_catalog(store.root, store.user, id=2, revision=1, action="classify", importance="low", tags=TAGS)
    store.edit_fragment(TIER, "固定2", "已修改")
    rows = freeze(store)[0]
    assert all(r["classification_state"] == "protected" and not r["classification_required"] for r in rows)
    assert rows[1]["tags"] is None
    result = review(store, {"segments": SEGMENTS, "proposals": [proposal(1, 2), proposal(2, 3)]})
    assert not result["classification_pending"] and review_mode(store) == "unchanged"
    with connection(store.root, store.user) as db:
        assert [tuple(r) for r in db.execute("SELECT priority,pinned FROM memory_index ORDER BY fragment_id")] == [
            ("high", 1), ("low", 1)]
        assert db.execute("SELECT tags FROM memory_index WHERE fragment_id=1").fetchone()[0] == "[]"


def test_legacy_watermark_and_debt_do_not_hide_pending_or_retry_retired_rows(store):
    store.create_fragment(TIER, "新", "待补标签", domain="state")
    store.create_fragment(TIER, "过期", "已失效", now=utc_now() - timedelta(days=8))
    review(store, {"segments": SEGMENTS, "proposals": []})
    rows, _ = freeze(store)
    legacy = [{k: v for k, v in r.items() if not k.startswith("classification_")} for r in rows]
    with connection(store.root, store.user, write=True) as db:
        db.execute("UPDATE memory_meta SET value=? WHERE key='portrait_watermark'", (fingerprint(db, legacy),))
        db.execute("DELETE FROM memory_meta WHERE key='classification_pending'")
        db.execute("INSERT OR REPLACE INTO memory_meta VALUES('portrait_review_ids','[1,2,99]')")
    assert review_mode(store) == "classification_only"
    assert classification_status(store)["classification_pending"] == 1
    update_catalog(store.root, store.user, action="pause", id=1, revision=1)
    assert classification_status(store)["classification_pending"] == 0
    assert freeze(store)[0] == []


def test_state_has_metadata_only_even_for_short_and_repeated_text(store):
    for i in (1, 2):
        store.create_fragment(TIER, f"状态{i}", "任务验证中。任务验证中。", domain="state")
    store.create_fragment(TIER, "短", "休息", domain="state")
    batch = prepare_maintenance(store)
    assert batch and not batch.pairs and set(batch.signatures) == {1, 2, 3}
    before = store.load_tier(TIER)
    result = apply_maintenance(store, batch, {"proposals": [
        {"action": "merge", "id": 1, "target": 2}, {"action": "archive", "id": 2, "target": 1},
        {"action": "compact", "id": 1}, {"action": "split", "id": 2, "cuts": [1]},
        {"action": "classify", "id": 3, "tags": TAGS, "importance": "low"},
        {"action": "link", "id": 1, "target": 2, "kind": "related"}]})
    assert result["rejected"] == 4 and result["classify"] == result["link"] == 1
    assert before == store.load_tier(TIER)


@pytest.mark.parametrize("bad", [
    {"id": 2, "revision": 1, "reason": "跨页"}, {"id": 1, "revision": 2, "reason": "过期"},
    {"id": 1, "revision": 1, "reason": " "}, {"id": 1, "revision": 1, "reason": "x" * 161},
    {"id": True, "revision": 1, "reason": "无效"}, {"id": 1, "revision": 1, "reason": "冲突"},
])
def test_invalid_deferred_or_write_during_classification_only_cannot_replace_portrait(store, bad):
    store.create_fragment(TIER, "状态", "正在验证", domain="state")
    review(store, {"segments": SEGMENTS})
    version = store.important_view_status()["revision"]
    with pytest.raises(AgentOutputError):
        review(store, {"deferred": [bad], "proposals": [proposal(1)] if bad.get("reason") == "冲突" else []}, only=True)
    with pytest.raises(AgentOutputError):
        review(store, {"segments": SEGMENTS}, only=True)
    assert store.important_view_status()["revision"] == version and review_mode(store) == "classification_only"


def test_multipage_coverage_and_concurrent_edit_rejects_old_classification(store):
    for n in range(41):
        store.create_fragment(TIER, f"状态{n}", f"记录{n}", domain="state")
    def respond(page):
        return {"segments": [{"text": "提炼", "sources": [page["sources"][0]["id"]]}],
                "proposals": [proposal(r["id"]) for r in page["sources"] if r["id"] != 41]}
    report = review(store, respond)
    assert report["pages"] == 2 and report["classification_applied"] == 40
    assert report["classification_pending"] == report["classification_failed"] == 1
    def conflict(page):
        assert [r["id"] for r in page["sources"]] == [41]
        store.edit_fragment(TIER, "状态40", "修订版本")
        return {"proposals": [proposal(41)]}
    with pytest.raises(AgentOutputError, match="巡检期间") as failure:
        review(store, conflict, only=True)
    assert getattr(failure.value, "classification_report")["classification_failed"] == 1
    with connection(store.root, store.user) as db:
        assert pending(db)[41]["reason"] == "conflict"
        assert pending(db)[41]["revision"] == 2
        assert not db.execute("SELECT 1 FROM memory_index WHERE fragment_id=41").fetchone()
    assert review_mode(store) == "rebuild"


def test_hints_are_bounded_but_are_never_the_source_of_coverage(store, monkeypatch):
    monkeypatch.setattr("run.memory.classification._MAX_HINTS", 1)
    for n in range(3):
        store.create_fragment(TIER, f"来源{n}", f"待分类内容{n}")
    stats = review(store, {"segments": SEGMENTS, "proposals": [proposal(1)]})
    assert stats["classification_pending"] == 2
    with connection(store.root, store.user) as db:
        assert set(pending(db)) == {2}
    store.create_fragment(TIER, "来源3", "新记录")
    assert review_mode(store) == "rebuild"
    assert [r["id"] for r in freeze(store, review=True)[0]] == [2, 1, 3, 4]
    report = review(store, {"segments": SEGMENTS, "proposals": []})
    assert report["classification_failed"] == report["classification_pending"] == 3
    report = review(store, {"proposals": [proposal(2), proposal(3), proposal(4)]}, only=True)
    assert report["classification_applied"] == 3 and not report["classification_pending"]


def test_revocation_removes_debt_and_blocks_duplicate_from_both_writers(store):
    for i in (1, 2):
        store.create_fragment(TIER, f"副本{i}", "同一份近况", domain="state")
    assert review(store, {"segments": SEGMENTS})["classification_pending"] == 2
    store.forget("副本1")
    assert not freeze(store)[0] and prepare_maintenance(store) is None
    assert classification_status(store)["classification_pending"] == 0
    with connection(store.root, store.user) as db:
        assert not pending(db)


def test_nonempty_legacy_review_ids_block_skip_until_reviewed(store):
    store.create_fragment(TIER, "来源", "已有分类")
    review(store, {"segments": SEGMENTS, "proposals": [proposal(1)]})
    with connection(store.root, store.user, write=True) as db:
        db.execute("INSERT OR REPLACE INTO memory_meta VALUES('portrait_review_ids','[1]')")
    assert review_mode(store) == "rebuild"
    review(store, {"segments": SEGMENTS})
    assert review_mode(store) == "unchanged"


def test_fragment_writer_clears_pending_and_keeps_the_manual_boundary(store):
    store.create_fragment(TIER, "任务", "正在进行", domain="state")
    store.create_fragment(TIER, "约定", "正在进行第二项", domain="state")
    review(store, {"segments": SEGMENTS})
    update_catalog(store.root, store.user, id=2, revision=1, action="importance", importance="low")
    batch = prepare_maintenance(store)
    assert batch
    stats = apply_maintenance(store, batch, {"proposals": [
        {"action": "classify", "id": n, "tags": TAGS, "importance": "high"} for n in (1, 2)]})
    assert stats["classify"] == stats["rejected"] == 1
    with connection(store.root, store.user) as db:
        assert not pending(db)
    assert classification_status(store)["classification_pending"] == 0
