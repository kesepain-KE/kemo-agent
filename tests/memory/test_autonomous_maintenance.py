"""Exercise the scheduled writer with disposable profiles and an in-process provider."""
from datetime import timedelta
import json
from pathlib import Path
import shutil
import threading

import pytest

from cron.executor import _execute_system_task
from cron.system_tasks import execute_memory_defrag
from provider.protocol.models import text_from_content
from run.agents import AgentOutputError, AgentRunner
from run.config import load_config
from run.memory import MemoryStore, MemoryConfigError, utc_now
from run.memory.catalog import update_catalog
from run.memory.control import retired
from run.memory.generated_skills import record_sources, reconcile
from run.memory.maintenance import MaintenanceCancelled, apply_maintenance, prepare_maintenance
from run.memory.store import connection
from run.memory.work import WorkLedger
from tests.agents.test_subagent_runtime import MockProvider
from tests.cards import test_runtime


USER = "alice"
TIER = "seven_days"
FIRST = "项目甲的文件树默认展示三层。"
SECOND = "项目甲的文件树默认展示三层。用户可以按需展开目录。"
TAGS = ["文件树", "预览", "项目甲", "默认深度", "界面", "目录"]


root = test_runtime.root


@pytest.fixture
def store(root):
    return MemoryStore(root, USER, load_config(USER, root))


def add(store, *bodies):
    now = utc_now()
    for index, text in enumerate(bodies, 1):
        store.create_fragment(TIER, f"条目{index}", text, now=now)


def rows(store):
    with connection(store.root, USER) as db:
        return [dict(r) for r in db.execute("SELECT * FROM memory_fragments ORDER BY id")]


def run(store, *proposals):
    batch = prepare_maintenance(store)
    assert batch
    return apply_maintenance(store, batch, {"proposals": list(proposals)})


def schedule(store, mode="auto", provider=None, cancel=None):
    config = {**store.config, "memory": {**store.config.get("memory", {}), "fragment_maintenance": mode}}
    return execute_memory_defrag(store.root, USER, config=config, provider_factory=provider, cancel_event=cancel)


def test_scan_modes_and_multiway_exact_merge_with_export_retry(store, monkeypatch):
    add(store, FIRST, FIRST, FIRST)
    preview = schedule(store, "preview", lambda _: pytest.fail("statistics only"))
    assert preview["requested"] == 2 and not preview["data_changed"] and "pairs" not in preview
    with connection(store.root, USER) as db:
        assert not db.execute("SELECT 1 FROM memory_meta WHERE key='defrag_duplicate_report'").fetchone()
    assert len(rows(store)) == 3
    with monkeypatch.context() as failure:
        def offline(*args):
            raise OSError("offline")
        failure.setattr("run.memory.defrag.publish_duplicate", offline)
        stats = schedule(store, "exact", lambda _: pytest.fail("local only"))
    assert (stats["merged"], stats["archive_pending"], stats["status"]) == (2, 2, "partial")
    assert [r["id"] for r in rows(store)] == [1]
    assert schedule(store, "exact")["archive_pending"] == 0
    assert schedule(store, "exact")["merged"] == 0
    assert schedule(store, "preview")["requested"] == 0
    assert len(list((store.root / "users/alice/improve/expired_memory/duplicates").glob("*/*.md"))) == 2
    with pytest.raises(MemoryConfigError):
        schedule(store, "typo")


def test_real_scheduler_agent_and_no_second_model_request(store):
    source = Path(__file__).resolve().parents[2]
    for directory in ("agents/memory_temporary_important", "plugins/skill_creater"):
        shutil.copytree(source / directory, store.root / directory, ignore=shutil.ignore_patterns("__pycache__"))
    add(store, FIRST, SECOND)
    store.config["memory"]["portrait_sources"] = [TIER]
    store.create_fragment("permanent", "保密约定", "此处不应发送给模型。")
    store.create_fragment(TIER, "状态", "目前的任务尚未完成。", domain="state")
    provider = MockProvider(text=json.dumps({"proposals": [{"action": "merge", "id": 1, "target": 2}]}))
    def tick():
        return _execute_system_task(
            root=store.root, user=USER, config=store.config, cancel_event=None,
            task={"action": "memory_fragment_defrag", "exec_mode": "system"}, provider_factory=lambda _: provider,
        )
    result = tick()
    assert result["status"] == "completed" and result["merge"] == 1
    assert result["data_changed"] and not result["archive_pending"]
    payload = json.loads(text_from_content(provider.requests[0].input[0].content))
    assert payload["trigger"] == "fragment_maintenance"
    assert [s["id"] for s in payload["sources"]] == [1, 2, 4]
    assert payload["sources"][-1]["domain"] == "state" and payload["sources"][-1]["classification_required"]
    assert payload["merge_pairs"] == [[1, 2]]
    assert len(rows(store)) == 3
    assert not tick()["data_changed"]
    assert len(provider.requests) == 1
    with pytest.raises(AgentOutputError):
        AgentRunner(store.root, USER, config=store.config, provider_factory=lambda _: provider).run(
            "memory_temporary_important", {"trigger": "fragment_maintenance"})
    assert len(provider.requests) == 1


def test_merge_keeps_score_expiry_watermark_and_invalidates_portrait(store):
    add(store, FIRST, SECOND)
    before = rows(store)[0]
    store.set_important_view_sources(["条目2"])
    record_sources(store.root, USER, "fixture-skill", [TIER + ":条目2.md"])
    with connection(store.root, USER, write=True) as db:
        db.execute("UPDATE memory_fragments SET weight=2 WHERE id=1")
        db.execute("INSERT INTO memory_consumed VALUES('evidence',2,'2026-12-18')")
    stats = run(store, {"action": "merge", "id": 2, "target": 1})
    assert stats["merge"] == 1
    primary, = rows(store)
    assert primary["id"] == 1 and primary["weight"] == 2
    assert primary["content"] == FIRST + "\n用户可以按需展开目录。"
    assert primary["expires_at"] == before["expires_at"] and primary["evidence_at"] == before["evidence_at"]
    assert not store.important_view_is_current()
    assert reconcile(store.root, USER)["fixture-skill"]["status"] == "active"
    with connection(store.root, USER) as db:
        assert db.execute("SELECT event FROM memory_consumed WHERE fragment_id=1").fetchone()[0] == "evidence"
        assert not db.execute("PRAGMA foreign_key_check").fetchall()
    assert len(WorkLedger(store.root, USER).pending("archive")) == 2
    store.delete_fragment(TIER, "条目1")
    assert not WorkLedger(store.root, USER).pending("archive")
    with connection(store.root, USER) as db:
        assert retired(db, "新名字.md", SECOND) and retired(db, "条目2.md", "其他")


@pytest.mark.parametrize("other", [
    "项目甲的文件树不再默认展示三层。",
    "项目甲的文件树默认展示四层。",
    "项目甲的文件树默认展示3层。",
    "项目甲的文件树默认展示三层。有人说这是用户的要求。",
])
def test_conflict_or_attribution_never_rewrites(store, other):
    add(store, FIRST, other)
    before = rows(store)
    assert run(store, {"action": "merge", "id": 1, "target": 2})["rejected"] == 1
    assert rows(store) == before


def test_late_proposal_discarded_while_independent_classification_succeeds(store):
    add(store, FIRST, SECOND, "项目甲的预览界面默认支持文件树。")
    batch = prepare_maintenance(store)
    store.edit_fragment(TIER, "条目2", "本人最新修正。")
    stats = apply_maintenance(store, batch, {"proposals": [
        {"action": "merge", "id": 1, "target": 2},
        {"action": "classify", "id": 3, "tags": TAGS, "importance": "high"},
    ]})
    assert stats["rejected"] == stats["stale"] == stats["classify"] == 1
    assert rows(store)[1]["content"] == "本人最新修正。"
    with connection(store.root, USER) as db:
        assert json.loads(db.execute("SELECT tags FROM memory_index WHERE fragment_id=3").fetchone()[0]) == TAGS
        assert not db.execute("SELECT 1 FROM memory_maintenance WHERE fragment_id=2").fetchone()


def test_compact_split_preserve_sentences_score_and_expiry(store):
    add(store, FIRST + FIRST, "项目乙默认使用本地构建。项目丙每周整理文档。")
    with connection(store.root, USER, write=True) as db:
        db.execute("UPDATE memory_fragments SET weight=2 WHERE id=2")
    before = rows(store)
    stats = run(store, {"action": "compact", "id": 1}, {"action": "split", "id": 2, "cuts": [1]})
    assert stats["compact"] == stats["split"] == 1
    first, left, right = rows(store)
    assert first["content"] == FIRST and left["content"] + right["content"] == before[1]["content"]
    assert (left["weight"], right["weight"]) == (2, 0)
    for field in ("expires_at", "tier_entered_at", "evidence_at"):
        assert left[field] == right[field] == before[1][field]
    assert prepare_maintenance(store) is None


def test_protected_and_unauthorized_changes_do_not_leak(store):
    add(store, FIRST, SECOND, FIRST, SECOND)
    update_catalog(store.root, USER, id=1, revision=1, action="classify", tags=TAGS, importance="high")
    update_catalog(store.root, USER, id=3, revision=1, action="pause")
    store.delete_fragment(TIER, "条目4")
    assert schedule(store, "exact")["merged"] == 0
    # A retired duplicate's body is no longer eligible even under a different name.
    assert prepare_maintenance(store) is None


def test_only_automatic_links_can_be_retracted(store):
    add(store, FIRST, SECOND)
    link = {"action": "link", "id": 1, "target": 2, "kind": "related"}
    assert run(store, link)["link"] == 1
    store.edit_fragment(TIER, "条目1", FIRST + "项目甲支持排序。")
    assert run(store, {**link, "action": "unlink"})["unlink"] == 1
    store.edit_fragment(TIER, "条目1", FIRST)
    assert run(store, link)["link"] == 1
    a, b = rows(store)
    update_catalog(store.root, USER, id=1, revision=a["revision"], action="link", target=2,
                   target_revision=b["revision"])
    assert run(store, {**link, "action": "unlink"})["rejected"] == 1
    with connection(store.root, USER) as db:
        assert db.execute("SELECT count(*) FROM memory_links").fetchone()[0] == 1
        assert not db.execute("SELECT * FROM memory_auto_links").fetchall()


def test_cancel_rollback_and_malformed_output_no_checkpoint(store):
    add(store, FIRST, SECOND)
    before = rows(store)
    batch = prepare_maintenance(store)
    with pytest.raises(ValueError):
        apply_maintenance(store, batch, {"content": "编造正文"})
    sequence = iter([False, True])
    with pytest.raises(MaintenanceCancelled):
        apply_maintenance(store, batch, {"proposals": [{"action": "merge", "id": 1, "target": 2}]},
                          cancelled=lambda: next(sequence))
    assert rows(store) == before and prepare_maintenance(store)
    assert not WorkLedger(store.root, USER).pending("archive")
    event = threading.Event()
    event.set()
    assert schedule(store, cancel=event)["status"] == "cancelled"


def test_six_related_fragments_can_be_consolidated_in_one_review(store):
    details = ["支持展开目录。", "目录按名称排序。", "支持折叠目录。", "保留当前选择。", "支持键盘导航。", "支持预览文档。"]
    add(store, *(FIRST + tail for tail in details))
    stats = run(store, {"action": "merge", "id": 1, "target": [2, 3, 4, 5, 6]})
    assert stats["merge"] == 5
    merged, = rows(store)
    assert merged["content"].count(FIRST) == 1 and all(tail in merged["content"] for tail in details)
    assert len(WorkLedger(store.root, USER).pending("archive")) == 6
    assert prepare_maintenance(store) is None


def test_archive_only_redundant_material_never_arbitrary_delete_or_new_facts(store):
    add(store, SECOND, FIRST, "项目甲的文件树默认展示三层。保留独有信息。")
    stats = run(store, {"action": "archive", "id": 1, "target": 3},
                {"action": "delete", "id": 3}, {"action": "create", "id": 3, "content": "伪造事实"},
                {"action": "merge", "id": 1, "target": 3, "weight": 99},
                {"action": "archive", "id": 2, "target": 1})
    assert stats["rejected"] == 4 and stats["archive"] == 1
    first, other = rows(store)
    assert first["content"] == SECOND and "独有信息" in other["content"]
    assert schedule(store, "exact")["archive_pending"] == 0
    archived, = (store.root / "users/alice/improve/expired_memory/maintenance").glob("*/*.md")
    assert archived.read_text("utf-8").endswith(FIRST + "\n")


def test_independent_permissions_and_cross_tier_or_expired_sources(store):
    add(store, FIRST)
    store.create_fragment("one_month", "月", SECOND)
    store.create_fragment("half_year", "半年", FIRST)
    store.create_fragment(TIER, "关系", FIRST, domain="relation")
    store.create_fragment(TIER, "过期", SECOND, now=utc_now() - timedelta(days=10))
    store.config["memory"].update(profile="work", portrait_sources=[TIER, "one_month"])
    batch = prepare_maintenance(store)
    assert batch and set(batch.signatures) == {1, 2} and not batch.pairs
    stats = apply_maintenance(store, batch, {"proposals": [
        {"action": "merge", "id": 1, "target": 2},
        {"action": "classify", "id": 3, "tags": TAGS, "importance": "high"},
        {"action": "classify", "id": 1, "tags": TAGS, "importance": "medium"},
        {"action": "link", "id": 1, "target": 2, "kind": "supplements"},
    ]})
    assert stats["rejected"] == 2 and stats["classify"] == stats["link"] == 1
    assert len(rows(store)) == 5


@pytest.mark.parametrize("action", ["pause", "forget"])
def test_revoked_during_inference_cannot_be_reintroduced(store, action):
    add(store, FIRST, SECOND)
    batch = prepare_maintenance(store)
    if action == "pause":
        update_catalog(store.root, USER, action="pause", id=2, revision=1)
    else:
        store.delete_fragment(TIER, "条目2")
    before = rows(store)
    stats = apply_maintenance(store, batch, {"proposals": [{"action": "merge", "id": 1, "target": 2}]})
    assert stats["stale"] == stats["rejected"] == 1 and rows(store) == before


def test_manual_labels_survive_both_agent_paths(store):
    from run.memory.portrait import maintain, freeze
    add(store, FIRST, SECOND)
    update_catalog(store.root, USER, action="classify", id=1, revision=1, tags=TAGS, importance="high")
    proposal = {"action": "classify", "id": 1, "tags": TAGS[::-1], "importance": "low"}
    assert run(store, proposal)["rejected"] == 1
    snapshot, _ = freeze(store)
    with connection(store.root, USER, write=True) as db:
        assert maintain(db, [{**proposal, "revision": 2}], snapshot)[0]["status"] == "needs_review"
        idx = db.execute("SELECT * FROM memory_index WHERE fragment_id=1").fetchone()
        assert idx["priority"] == "high" and json.loads(idx["tags"]) == TAGS


def test_split_rebinds_stale_portrait_and_pause_or_forget_blocks_it(store):
    add(store, SECOND)
    store.set_important_view_sources(["条目1"], body="[M1] 测试段",
                                     segments=[{"id": "M1", "length": 8, "sources": [1]}])
    assert run(store, {"action": "split", "id": 1, "cuts": [1]})["split"] == 1
    status = store.important_view_status()
    assert not status["is_current"] and status["invalid_memory"] == ["M1"]
    left, right = rows(store)
    assert status["segments"][0]["sources"] == [left["id"], right["id"]]
    update_catalog(store.root, USER, action="pause", id=right["id"], revision=right["revision"])
    assert not store.important_view(enabled=True, budget=100)[2]
    store.delete_fragment(TIER, right["filename"])
    assert not store.important_view(enabled=True, budget=100)[2]


def test_queue_fits_one_bounded_page_per_slot_without_starving_unseen_rows(store):
    add(store, *(f"项目甲的文件树默认展示三层。按部门记录样本 {n}。" for n in range(28)))
    seen = set()
    for _ in range(4):
        batch = prepare_maintenance(store)
        if not batch:
            break
        assert len(batch.sources) <= 20 and set(batch.signatures) - seen
        seen.update(batch.signatures)
        apply_maintenance(store, batch, {"proposals": []})
    assert seen == set(range(1, 29)) and prepare_maintenance(store) is None


def test_older_v6_repair_backed_up_once_and_existing_edges_remain_manual(store):
    from run.memory import store as storage
    add(store, FIRST, SECOND)
    update_catalog(store.root, USER, action="link", id=1, revision=1, target=2, target_revision=1)
    before = rows(store)
    path = store.database_path()
    with connection(store.root, USER, write=True) as db:
        db.execute("DROP TABLE memory_auto_links")
        db.execute("DROP TABLE memory_maintenance")
    for _ in range(2):
        storage._READY_DATABASES.discard(str(path.resolve()).casefold())
        assert rows(store) == before
    assert len(list(path.parent.glob(path.name + ".bak.v6.*"))) == 1
    with connection(store.root, USER) as db:
        assert not db.execute("SELECT * FROM memory_auto_links").fetchall()
        assert db.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
        assert not db.execute("PRAGMA foreign_key_check").fetchall()


def test_partial_failure_keeps_exact_merge_and_retries_only_unreviewed_model_input(store, monkeypatch):
    from cron.system_execution import _system_result_summary
    from run.agents import AgentRunError, AgentRunResult
    add(store, FIRST, FIRST, SECOND)
    calls = []

    def model(self, name, data, **kwargs):
        calls.append(data)
        if len(calls) == 1:
            raise AgentRunError("私有原文不应出现在调度日志")
        return AgentRunResult(name, {"proposals": []}, "", {}, "fixture")

    monkeypatch.setattr(AgentRunner, "run", model)
    result = schedule(store, provider=lambda _: None)
    assert result["status"] == "partial" and result["merged"] == 1 and not result["archive_pending"]
    assert result["data_changed"] and result["reason"] == "AgentRunError"
    summary = _system_result_summary(result)
    assert summary["merged"] == 1 and "私有原文" not in str(summary) and FIRST not in str(summary)
    assert schedule(store, provider=lambda _: None)["reviewed"] == 2
    assert not schedule(store, provider=lambda _: None)["data_changed"] and len(calls) == 2


def test_day_only_evidence_remains_day_only_after_merge(store):
    from run.memory import clock
    add(store, FIRST, FIRST)
    day = clock.local_day()
    with connection(store.root, USER, write=True) as db:
        db.execute("UPDATE memory_fragments SET evidence_at=?,evidence_order='day' WHERE id=2",
                   (clock.iso(clock.midnight(day)),))
    assert schedule(store, "exact")["merged"] == 1
    assert rows(store)[0]["evidence_order"] == "day"


def test_conflicting_attribute_and_different_expiry_are_not_fused(store):
    add(store, "项目甲的文件树默认颜色为蓝色。", "项目甲的文件树默认颜色为红色。", FIRST)
    store.create_fragment(TIER, "另一日", SECOND, now=utc_now() - timedelta(days=1))
    before = rows(store)
    result = run(store, {"action": "merge", "id": 1, "target": 2},
                 {"action": "merge", "id": 3, "target": 4})
    assert result["rejected"] == 2 and rows(store) == before


def test_config_mode_write_gate_and_automatic_tag_correction(store):
    from web.services.settings_support import validate_settings_patch
    for mode in ("auto", "preview", "exact", "typo"):
        patch = {"memory": {"fragment_maintenance": mode}}
        if mode == "typo":
            with pytest.raises(MemoryConfigError):
                validate_settings_patch(patch, patch, global_scope=True)
        else:
            validate_settings_patch(patch, patch, global_scope=True)
    add(store, FIRST, SECOND)
    proposal = {"action": "classify", "id": 1, "tags": TAGS, "importance": "medium"}
    assert run(store, proposal)["classify"] == 1
    store.edit_fragment(TIER, "条目2", SECOND + "项目甲支持搜索。")
    assert run(store, {**proposal, "tags": TAGS[:-1] + ["视图"]})["classify"] == 1
    with connection(store.root, USER) as db:
        tags = json.loads(db.execute("SELECT tags FROM memory_index WHERE fragment_id=1").fetchone()[0])
        assert "视图" in tags and "目录" not in tags


@pytest.mark.parametrize("action", ["classify", "link", "unlink", "merge", "archive", "compact", "split"])
def test_scheduled_permanent_proposals(store, action):
    from run.memory.catalog import connect
    now = utc_now()
    store.create_fragment("permanent", "主片", SECOND if action != "compact" else FIRST + FIRST, now=now)
    store.create_fragment(TIER if action in ("link", "unlink") else "permanent", "另一片", FIRST, now=now)
    proposal = {"action": action, "id": 1}
    if action == "classify":
        proposal.update(tags=TAGS, importance="high")
    elif action == "split":
        proposal.update(cuts=[1])
    elif action != "compact":
        proposal.update(target=2)
    if action in ("link", "unlink"):
        proposal.update(kind="supplements")
    if action == "unlink":
        with connection(store.root, USER, write=True) as db:
            connect(db, 1, 2, "supplements", automatic=True)
    assert run(store, proposal)[action] == 1
    current = rows(store)
    permanent = [r for r in current if r["tier"] == "permanent"]
    assert all(r["weight"] == 0 and r["expires_at"] is None for r in permanent)
    if action == "split":
        assert [r["id"] for r in permanent] == [2, 3, 4]
    else:
        assert permanent[0]["revision"] == 2
    if action in ("archive", "merge"):
        assert len(current) == 1 and current[0]["content"] in (SECOND, FIRST + "\n用户可以按需展开目录。")
    with connection(store.root, USER) as db:
        assert not db.execute("PRAGMA foreign_key_check").fetchall()


def test_permanent_automatic_guards_and_exact_survivor(store):
    from run.memory.catalog import connect
    now = utc_now()
    for index in range(1, 6):
        store.create_fragment("permanent", f"条目{index}", FIRST, now=now - timedelta(days=index > 1))
    update_catalog(store.root, USER, action="classify", id=4, revision=1, tags=TAGS, importance="high")
    store.create_fragment(TIER, "关联片", FIRST)
    with connection(store.root, USER, write=True) as db:
        connect(db, 5, 6, "related")
    for name in ("受限一", "受限二"):
        store.create_fragment("permanent", name, "仅本次使用简洁模板。")
    assert schedule(store, "exact")["merged"] == 2
    assert [r["id"] for r in rows(store)] == [2, 4, 5, 6, 7, 8]
    assert run(store, {"action": "merge", "id": 2, "target": 5},
               {"action": "classify", "id": 4, "tags": TAGS[::-1], "importance": "low"})["rejected"] == 2


def test_permanent_legacy_credentials_never_reach_model_or_exact_pass(store):
    from run.memory import freeze
    from run.memory.maintenance import maintenance_sources
    for n in (1, 2):
        store.create_fragment("permanent", f"资料{n}", FIRST)
    with connection(store.root, USER, write=True) as db:
        db.execute("UPDATE memory_fragments SET content='password=example'")
    with connection(store.root, USER) as db:
        assert not maintenance_sources(db, store, utc_now())
        assert not maintenance_sources(db, store, utc_now(), [1, 2], online=True)
    assert not freeze(store)[0] and prepare_maintenance(store) is None
    assert not schedule(store, "exact")["merged"] and len(rows(store)) == 2
