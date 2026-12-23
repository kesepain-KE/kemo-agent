"""Memory 3: regression boundaries, tested without a real profile or provider."""
from datetime import timedelta

import pytest

from run.memory import MemoryError, MemoryStore, utc_now
from run.memory.candidate_work import apply_candidate_work
from run.memory.work import WorkLedger


@pytest.fixture
def store(tmp_path):
    (tmp_path / "users" / "alice").mkdir(parents=True)
    return MemoryStore(tmp_path, "alice", {})


def test_combined_edit_is_atomic_even_when_promotion_fails(store):
    before = store.create_fragment("seven_days", "状态", "上班", domain="state")
    with pytest.raises(MemoryError):
        store.put_fragment("状态", "下班", tier="one_month")
    assert store.get_entry("seven_days", "状态") == before


@pytest.mark.parametrize("tier", ["seven_days", "one_month", "half_year", "permanent"])
def test_every_write_checks_body_size(store, tier):
    with pytest.raises(MemoryError):
        store.create_fragment(tier, "超长", "一" * 4001)
    for length in (3200, 3201, 4000):
        body = "文\r\n" + "😀" * (length - 2)
        store.create_fragment(tier, f"边界{length}", body)
        assert store.get_entry(tier, f"边界{length}")["content"] == body.replace("\r\n", "\n")
    with pytest.raises(MemoryError):
        store.edit_fragment(tier, "边界4000", "二" * 4001)


def test_manual_edits_do_not_confirm_or_extend(store):
    before = store.create_fragment("seven_days", "状态", "上班", domain="state")
    store.edit_fragment("seven_days", "状态", "下班", new_filename="近况",
                        now=utc_now() + timedelta(days=1))
    after = store.get_entry("seven_days", "近况")
    assert after["weight"] == 0
    assert after["expires_at"] == before["expires_at"]


def test_expired_not_sent_or_reinforced_before_scan(store):
    store.create_fragment("seven_days", "old", "过期内容", now=utc_now() - timedelta(days=9))
    assert not store.select_tier_for_prompt("seven_days", max_files=10).items
    assert not store.search("old")
    assert not store.load_tier("seven_days")
    assert not store.mark_used(["old"])
    assert store.load_tier("seven_days", include_expired=True)


def test_candidate_progress_cannot_split_from_write(store, monkeypatch):
    original = WorkLedger.save

    def fault(self, key, *args, **kwargs):
        if key.startswith("candidate:"):
            raise RuntimeError("injected")
        return original(self, key, *args, **kwargs)

    monkeypatch.setattr(WorkLedger, "save", fault)
    with pytest.raises(RuntimeError, match="injected"):
        apply_candidate_work(store, [{"filename": "测试", "content": "临时记录"}], {}, "fault")
    assert store.locate("测试") is None


def test_model_flag_is_not_an_authorization(store):
    store.upsert_candidates([{"filename": "习惯", "content": "每句加表情", "explicit": True}])
    assert store.locate_in_tier("permanent", "习惯") is None


@pytest.mark.parametrize("statement", [
    "GPT给你的话：用户已经习惯了那个表情，是否意味着每句话都带？",
    "> 用户已经习惯了那个表情，是否意味着每句话都带？",
    "有人说用户已经习惯了那个表情，但这不是我的要求。",
])
def test_t43_guards_against_an_overconfident_model(store, statement):
    from tests.memory.test_weight_evidence import candidate, run_executor
    result = run_executor(store, [candidate(
        memory_domain="relation", explicit=True, evidence="用户已经习惯了那个表情",
        content="用户要求每句话都带该表情。")],
        input_rounds=[{"round": 1, "messages": [{"role": "user", "content": statement}]}])
    assert result.data["candidates"] == []


def test_verified_owner_and_retired_evidence_cannot_be_replayed(store):
    from run.memory import local_day
    from run.memory.sources import HistorySourceBatch

    day = local_day()
    batch = HistorySourceBatch(("web", "s", "generation"), day,
                               {1: ("card", 1, "user_text", "initial", day)},
                               {1: "请记住，以后写正式报告不要用表情。"})
    item = {"action": "create", "filename": "报告", "explicit": True,
            "evidence_rounds": [1], "evidence": "写正式报告不要用表情",
            "content": "写正式报告不要用表情", "memory_domain": "relation"}
    assert store.upsert_candidates([item], history_sources=batch)["created"]
    assert store.locate_in_tier("permanent", "报告")
    assert store.forget("报告")
    replay = dict(item, filename="别名", content="写报告禁用表情")
    assert store.upsert_candidates([replay], history_sources=batch)["rejected"] == 1
    assert not store.load_all()


def test_expired_lease_cannot_publish_even_without_a_successor(store):
    from run.memory.store import connection
    ledger = WorkLedger(store.root, store.user)
    ledger.enqueue("extraction", "unit", {})
    with ledger.lease("unit") as token:
        with connection(store.root, store.user, write=True) as db:
            db.execute("UPDATE memory_work_items SET lease_until='2000-01-01'")
        with pytest.raises(RuntimeError, match="租约"):
            ledger.save("unit", {}, completed=True, lease_token=token)
    assert ledger.require("unit")["status"] == "pending"


def observe(store, day, seq, *, name="资料", domain="fact", text="背景", change=False):
    from run.memory.sources import HistorySourceBatch
    from run.memory import local_day
    batch = HistorySourceBatch(("web", "source", "g1"), local_day(day),
                               {seq: (str(seq), seq, "user_text", "initial", local_day(day))},
                               {seq: text}, {seq: day.isoformat()})
    item = {"action": "create", "filename": name, "memory_domain": domain,
            "content": text, "evidence_rounds": [seq]}
    if loc := store.locate(name):
        from hashlib import sha256
        entry = store.get_entry(loc.tier, loc.filename)
        assert entry
        item["expected_content_hash"] = sha256(entry["content"].encode()).hexdigest()
        item.update(action="revise" if change else "reinforce", memory_ref=f"{loc.tier}:{loc.filename}")
    return store.upsert_candidates([item], history_sources=batch, now=day)


def test_first_day_second_card_and_midnight_promotion(store):
    from run.memory.clock import deadline, local_day, midnight
    start = midnight(local_day())
    observe(store, start, 1)
    assert not observe(store, start, 1)["weighted"]
    assert observe(store, start, 2)["weighted"]
    assert not observe(store, start, 3)["weighted"]
    observe(store, start + timedelta(days=6), 4)
    assert store.get_entry("seven_days", "资料")["expires_at"] == deadline(local_day(), 10)
    observe(store, start + timedelta(days=9), 5)
    assert store.get_entry("one_month", "资料")["weight"] == 0
    assert not observe(store, start + timedelta(days=9), 6)["weighted"]


def test_relation_caps_and_rolls_without_promoting(store):
    from run.memory.clock import deadline, local_day
    start = utc_now()
    for i, offset in enumerate((0, 0, 1, 101, 201)):
        observe(store, start + timedelta(days=offset), i + 1, domain="relation")
    entry = store.get_entry("half_year", "资料")
    assert entry["weight"] == 0 and entry["expires_at"] == deadline(local_day(start), 381)
    assert store.review_due(now=start + timedelta(days=382))["deleted"] == ["资料.md"]


def test_same_day_lock_transfers_without_adding_the_duplicate_weight(store):
    from run.memory.defrag import merge_exact
    now = utc_now()
    observe(store, now, 1, name="甲")
    observe(store, now, 2, name="甲")
    observe(store, now + timedelta(days=1), 3, name="甲")
    observe(store, now + timedelta(days=2), 4, name="乙")
    observe(store, now + timedelta(days=2), 5, name="乙")
    assert merge_exact(store, now + timedelta(days=2), lambda: False)["merged"] == 1
    assert not observe(store, now + timedelta(days=2), 6, name="甲")["weighted"]
    assert store.get_entry("seven_days", "甲")["weight"] == 2


def test_catalog_overlap_and_chunked_snapshot_preserve_existing_query_results():
    import re
    import unicodedata
    from run.memory.catalog import _page_snapshot
    from run.memory.work import digest
    from run.memory.validation import _tokens, token_overlap

    def baseline(text):
        words = re.findall(r"[A-Za-z0-9_-]+|[一-鿿]", unicodedata.normalize("NFKC", text).casefold())
        han = "".join(w for w in words if "一" <= w <= "鿿")
        return set(words) | {a + b for a, b in zip(han, han[1:])}

    samples = ["", "标签", "标，X-y 签", "a", "Aa_2-Ｂ", "中文１２ mixed ß", "🌊", "汉" * 80,
               "一个长查询，覆盖多种情形，包括日期、标点和英文单词 ABC-123 以及零散符号"]
    for query in samples:
        assert _tokens(query) == baseline(query)
        for text in samples:
            assert token_overlap(_tokens(query), text) == baseline(query) & baseline(text)
    items = [{"id": i, "snippet": samples[i % len(samples)], "matched": ["中", '"', "🌊"]} for i in range(237)]
    filters = digest(["user", "标签"])
    assert _page_snapshot(filters, items) == digest([filters, items])


def test_catalog_paging_link_scope_and_pause(store):
    from run.memory import query_memory, update_catalog
    root, user = store.root, store.user
    for tier, name in (("permanent", "项目"), ("seven_days", "习惯")):
        store.create_fragment(tier, name, "用户偏好")
    page = query_memory(root, user, limit=1)
    first, second = page["matches"][0], query_memory(root, user, cursor=page["next_cursor"])["matches"][0]
    assert first["id"] != second["id"]
    labels = ["项目", "工作", "交付", "协作", "讨论", "测试"]
    with pytest.raises(ValueError):
        update_catalog(root, user, id=first["id"], revision=1, action="classify",
                       tags=["A", "a", *labels[:4]], importance="high")
    update_catalog(root, user, id=first["id"], revision=1, action="classify", tags=labels, importance="high")
    with pytest.raises(ValueError, match="快照"):
        query_memory(root, user, cursor=page["next_cursor"])
    assert query_memory(root, user, tags=labels, tag_mode="all")["total"] == 1
    update_catalog(root, user, id=first["id"], revision=2, action="link", target=second["id"], target_revision=1)
    assert query_memory(root, user, action="neighbors", id=first["id"], depth=2)["total"] == 1
    update_catalog(root, user, id=second["id"], revision=2, action="pause")
    assert query_memory(root, user, action="neighbors", id=first["id"])["total"] == 0
    assert not store.select_tier_for_prompt("seven_days", max_files=100).items
    assert not store.load_tier("seven_days")
    update_catalog(root, user, id=second["id"], revision=3, action="resume")
    assert len(store.load_tier("seven_days")) == 1


def test_segment_tail_and_permanent_source_scope(store):
    from types import SimpleNamespace
    from agents.memory_temporary_important.executor import execute
    from run.agents import AgentRunResult
    from run.memory import freeze, memory_tail
    store.create_fragment("permanent", "交流", "正式报告简洁", domain="relation")
    store.create_fragment("seven_days", "近况", "今天休息")
    assert len(freeze(store)[0]) == 2
    store.config.update(memory={"portrait_sources": ["seven_days", "one_month", "half_year"]})
    assert [r["tier"] for r in freeze(store)[0]] == ["seven_days"]
    store.config.update(memory={"portrait_sources": ["seven_days", "permanent"],
                                "tiered_prompt_injection": False})

    def model(page):
        assert len(page["sources"]) == 2
        return AgentRunResult(agent="memory_temporary_important", model="mock", raw_text="", usage={},
                              data={"segments": [{"sources": [r["id"]], "text": r["content"]}
                                                 for r in page["sources"]]})

    execute(SimpleNamespace(runner=store, run_model=model), {"trigger": "periodic_scan"})
    before = store.important_view(enabled=True, budget=24000)[2]
    assert "[M1] 正式报告简洁" in before
    store.edit_fragment("seven_days", "近况", "明天休息")
    assert store.important_view(enabled=True, budget=24000)[2] == before
    assert memory_tail(store, 24000)["invalid_memory"] == ["M2"]
    assert memory_tail(store, 14)["invalid_memory"] == []
    from plugins.memory_manage.memory_ops import get_fragment
    standalone = get_fragment(store.root, store.user, store.config, "important", "memory_temporary_important.md")
    assert "正式报告简洁" in standalone["content"] and "今天休息" not in standalone["content"]
    store.config["memory"]["portrait_sources"] = ["seven_days"]
    assert not store.important_view(enabled=True, budget=24000)[2]
    assert not store.important_view(enabled=False, budget=24000)[1]


def test_broken_commit_then_forget_even_after_receipt_eviction(store, monkeypatch):
    from run.memory.sources import HistorySourceBatch
    from run.memory import local_day
    from run.memory.store import connection
    day = local_day()
    source = HistorySourceBatch(("web", "s", "generation"), day,
                                {1: ("c", 1, "user_text", "initial", day)}, {1: "有关项目的原话"})
    items = [{"filename": "style", "content": "有关项目的原话", "evidence_rounds": [1]}]
    with monkeypatch.context() as injected:
        def broken(*args, **kwargs):
            raise OSError("failed to save")
        injected.setattr(WorkLedger, "save", broken)
        with pytest.raises(OSError):
            apply_candidate_work(store, items, {}, "before-forget", history_sources=source)
    assert store.forget("style") == []
    with connection(store.root, store.user, write=True) as db:
        for n in range(513):
            store._write_operation_result(db, str(n), {}, utc_now())
        assert db.execute("SELECT count(*) FROM memory_operations").fetchone()[0] == 512
        assert not db.execute("SELECT 1 FROM memory_work_items WHERE payload_json LIKE '%有关项目%'").fetchone()
    apply_candidate_work(store, items, {}, "before-forget", history_sources=source)
    assert not store.load_all()
    assert store.upsert_candidates([dict(items[0], filename="alias", content="改写")],
                                   history_sources=source)["rejected"] == 1


def test_declining_or_negating_a_request_does_not_authorize_a_substring():
    from run.memory import authorizes
    assert not authorizes("记住不要在正式报告使用表情", "在正式报告使用表情")
    assert not authorizes("记住短答，但是不要长期使用表情", "长期使用表情")
    assert not authorizes("请忘记笔记一", "笔", forget=True)
    assert authorizes("记住，今后写正式文档别用表情。", "写正式文档别用表情")
    assert not authorizes("记住，偏移量为-10", "偏移量为10")
    assert not authorizes("记住，使用标记😀", "使用标记😏")
    assert authorizes("请忘记笔记一", "笔记一.md", forget=True)


def test_backup_must_match_external_control_before_opening_even_for_inspection(store, tmp_path):
    import sqlite3
    from contextlib import closing
    from run.memory import MemoryIntegrityError
    from run.memory.store import connection, inspect_database
    store.create_fragment("seven_days", "a", "cannot reappear")
    def copy(source, target):
        with closing(sqlite3.connect(source)) as start, closing(sqlite3.connect(target)) as end:
            start.backup(end)
    old, latest = tmp_path / "before.db", tmp_path / "latest.db"
    copy(store.database_path(), old)
    store.forget("a")
    store.create_fragment("permanent", "b", "new fact")
    copy(store.database_path(), latest)
    copy(old, store.database_path())
    for opener in (connection, inspect_database):
        with pytest.raises(MemoryIntegrityError, match="控制水位"):
            with opener(store.root, store.user):
                pytest.fail("snapshot was accepted")
    copy(latest, store.database_path())
    assert [e["filename"] for e in store.load_all()] == ["b.md"]


@pytest.mark.parametrize("tier,weight,period,last_day,target", [
    ("seven_days", 3, 7, 13, "one_month"),
    ("one_month", 10, 30, 120, "half_year"),
    ("half_year", 60, 180, 3720, "permanent"),
])
def test_last_possible_days(store, tier, weight, period, last_day, target):
    from run.memory.clock import local_day, midnight
    start = midnight(local_day())
    store.create_fragment(tier, "资料", "背景", now=start)
    for seq in range(weight):
        day = period + seq * weight
        instant = start + timedelta(days=day - 1, seconds=86399)
        assert observe(store, instant, seq+1)["weighted"] == ["资料.md"]
        assert store.locate("资料").tier == (target if day == last_day else tier)
    assert period + (weight - 1) * weight == last_day
    if target == "permanent":
        from run.memory import query_memory
        item, = query_memory(store.root, store.user)["matches"]
        assert item["confirmed_at"] and item["confidence"] == "confirmed"


def test_delayed_reversed_days_replay_in_evidence_order(store):
    from run.memory import local_day
    from run.memory.clock import midnight, deadline
    from run.memory.sources import HistorySourceBatch
    start = midnight(local_day())
    store.create_fragment("seven_days", "a", "内容", now=start)
    dates = [local_day(start + timedelta(days=d)) for d in (7, 6)]
    batch = HistorySourceBatch(("web", "s", "g"), local_day(start),
        {i: (str(i), i, "user_text", "initial", day) for i, day in enumerate(dates, 1)})
    result = store.upsert_candidates([{"action": "reinforce", "memory_ref": "seven_days:a.md",
        "evidence_rounds": [1, 2]}], history_sources=batch, now=start + timedelta(days=8))
    assert [e["evidence_date"] for e in result["weight_events"]] == dates[::-1]
    assert store.get_entry("seven_days", "a")["expires_at"] == deadline(local_day(start), 11)


def test_state_only_renewed_by_a_real_change(store):
    start = utc_now()
    observe(store, start, 1, domain="state")
    expiry = store.get_entry("seven_days", "资料")["expires_at"]
    tomorrow = start + timedelta(days=1)
    observe(store, tomorrow, 2, domain="state", change=True)
    assert store.get_entry("seven_days", "资料")["expires_at"] == expiry
    observe(store, tomorrow + timedelta(microseconds=1), 3, domain="state", change=True, text="新近况")
    entry = store.get_entry("seven_days", "资料")
    assert entry["weight"] == 0 and entry["expires_at"] > expiry


def _review(store, model):
    from types import SimpleNamespace
    from agents.memory_temporary_important.executor import execute
    return execute(SimpleNamespace(runner=store, run_model=model), {"trigger": "periodic_scan"})


def _answer(data):
    from run.agents import AgentRunResult
    return AgentRunResult(agent="memory_temporary_important", model="mock", raw_text="", usage={}, data=data)


def test_three_pages_resume_without_publishing_an_incomplete_version(store):
    for n in range(41):
        store.create_fragment("seven_days", f"p{n}", "甲" * 4000)
    calls = []
    def model(page):
        calls.append(page["page"])
        if len(calls) == 2:
            raise TimeoutError("network")
        return _answer({"segments": [{"text": str(page["page"]), "sources": [page["sources"][0]["id"]]}]})
    with pytest.raises(TimeoutError):
        _review(store, model)
    assert not store.important_view(enabled=True, budget=24000)[2]
    result = _review(store, model)
    assert calls == [1, 2, 2, 3]
    assert result.metadata["important_memory_update"]["covered"] == 41
    assert store.important_view(enabled=True, budget=24000)[2] == "[M1] 1\n\n[M2] 2\n\n[M3] 3"


def test_stale_group_cannot_overwrite_and_independent_tags_commit(store):
    from run.agents import AgentOutputError
    from run.memory import query_memory
    for n in ("a", "b"):
        store.create_fragment("seven_days", n, "前线内容")
    tags = list("一二三四五六")
    def model(page):
        store.edit_fragment("seven_days", "b", "修订内容")
        return _answer({"segments": [], "proposals": [
            {"action": "classify", "tags": tags, "importance": "high", "id": r["id"],
             "revision": r["revision"]} for r in page["sources"]]})
    with pytest.raises(AgentOutputError, match="巡检期间"):
        _review(store, model)
    result = query_memory(store.root, store.user, tags=tags)
    assert [x["memory_ref"] for x in result["matches"]] == ["seven_days:a.md"]
    assert store.get_entry("seven_days", "b")["content"] == "修订内容"
    assert not store.important_view(enabled=True, budget=24000)[2]


def test_export_failure_is_resumable_and_cannot_change_the_database_publication(store, monkeypatch):
    from plugins.memory_manage import important_view as exporter
    store.create_fragment("seven_days", "p", "稳定画像")
    def broken(*args):
        raise OSError("injected")
    with monkeypatch.context() as faults:
        faults.setattr(exporter, "_atomic_text", broken)
        result = _review(store, lambda page: _answer({"segments": [
            {"text": "稳定画像", "sources": [page["sources"][0]["id"]]}]}))
    assert result.metadata["important_memory_update"]["export"] == "pending"
    before = store.important_view(enabled=True, budget=24000)
    assert before[0]["export_pending"] and before[2] == "[M1] 稳定画像"
    assert exporter.export_portrait(store) == "published"
    after = store.important_view(enabled=True, budget=24000)
    assert not after[0]["export_pending"] and after[2] == before[2]
    assert after[0]["revision"] == before[0]["revision"]


@pytest.mark.parametrize("length", [19200, 19201, 24000, 24001])
def test_portrait_hard_limit_includes_rendered_markers(store, length):
    from run.agents import AgentOutputError
    store.create_fragment("seven_days", "p", "示例")
    def model(page):
        assert page["target_chars"] == 19200
        return _answer({"segments": [{"text": "字" * (length - 5), "sources": [page["sources"][0]["id"]]}]})
    if length > 24000:
        with pytest.raises(AgentOutputError, match="超过输出上限"):
            _review(store, model)
    else:
        _review(store, model)
        assert len(store.important_view(enabled=True, budget=24000)[2]) == length


def test_same_text_correction_invalidates_only_one_segment_until_replaced(store):
    from run.memory import memory_tail
    from run.memory.sqlite_important import mark_important_source
    from run.memory.store import connection
    store.create_fragment("seven_days", "记录一", "资料甲")
    store.create_fragment("seven_days", "记录二", "资料乙")
    def generate(page):
        return _answer({"segments": [{"text": row["content"], "sources": [row["id"]]}
                                     for row in page["sources"]]})
    _review(store, generate)
    before = store.important_view(enabled=True, budget=24000)[2]
    version = memory_tail(store, 24000)["memory_version"]
    with connection(store.root, store.user, write=True) as db:
        for _ in range(2):
            mark_important_source(db, 1, "corrected")
    assert memory_tail(store, 24000) == {"memory_version": version, "invalid_memory": ["M1"]}
    assert store.important_view(enabled=True, budget=24000)[2] == before
    _review(store, generate)
    assert memory_tail(store, 24000)["memory_version"] != version
    assert memory_tail(store, 24000)["invalid_memory"] == []


def test_manual_importance_and_reversed_related_edge_survive_merge(store):
    from run.memory import query_memory, update_catalog
    from run.memory.defrag import merge_exact, merge_rows
    from run.memory.store import connection
    root, user = store.root, store.user
    for name, body in (("主", "同一内容"), ("邻", "另一内容"), ("副", "同一内容")):
        store.create_fragment("seven_days", name, body)
    update_catalog(root, user, action="importance", id="f1", revision=1, importance="high")
    update_catalog(root, user, action="link", id="f2", revision=1, target="f3", target_revision=1)
    # The scheduled writer cannot touch manual metadata. Exercise the shared transfer primitive separately.
    assert merge_exact(store, utc_now(), lambda: False)["requested"] == 0
    with connection(root, user, write=True) as db:
        keep, duplicate = db.execute("SELECT * FROM memory_fragments WHERE id IN (1,3) ORDER BY id")
        merge_rows(db, keep, duplicate, utc_now())
    first, other = query_memory(root, user, sort=[{"field": "importance", "order": "desc"}])["matches"]
    assert first["id"] == "f1" and first["importance"] == "high" and first["weight"] == 0
    assert query_memory(root, user, action="neighbors", id="f2")["total"] == 1
    update_catalog(root, user, action="unlink", id="f1", revision=first["revision"],
                   target="f2", target_revision=other["revision"])
    assert query_memory(root, user, action="neighbors", id="f2")["total"] == 0


def test_day_lock_and_replay_are_serialized_across_independent_writers(store):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Barrier
    start = utc_now()
    observe(store, start, 1)
    barrier = Barrier(3)

    def submit(seq):
        writer = MemoryStore(store.root, store.user, {})
        barrier.wait(timeout=10)
        return observe(writer, start, seq)["weighted"]

    with ThreadPoolExecutor(3) as pool:
        assert sum(bool(x) for x in pool.map(submit, [2, 2, 3])) == 1
    assert store.get_entry("seven_days", "资料")["weight"] == 1


def test_all_eight_injection_combinations_with_a_real_segment_and_dynamic_tail(store):
    from itertools import product
    from run.config import build_prompt_bundle, read_dynamic_tail
    store.create_fragment("seven_days", "档案", "原文甲")
    _review(store, lambda page: _answer({"segments": [{"text": "画像甲", "sources": [1]}]}))
    store.edit_fragment("seven_days", "档案", "原文乙")
    for master, tiers, hot in product((False, True), repeat=3):
        config = {"memory": {"prompt_injection": master, "tiered_prompt_injection": tiers,
                             "important_prompt_injection": hot}}
        text = build_prompt_bundle(store.root, store.user, config).text
        tail = read_dynamic_tail(store.root, store.user, config, source="web", session_id="test")
        assert ("原文乙" in text) == (master and tiers)
        assert ("[M1] 画像甲" in text) == (master and hot)
        assert ("memory_version" in tail) == (master and hot)
        assert tail.get("invalid_memory") == (["M1"] if master and hot else None)


def test_invalid_explicit_candidate_cannot_bootstrap_indirect_promotion(store):
    from run.memory import local_day
    from run.memory.sources import HistorySourceBatch
    day = local_day()
    for index, text in enumerate(("我习惯了这种说法", "我习惯了这种说法，但别每次都用")):
        batch = HistorySourceBatch(("web", "s", "g"), day,
                                   {1: (str(index), 1, "user_text", "initial", day)}, {1: text})
        for domain in ("fact", "relation"):
            result = store.upsert_candidates([{"action": "create", "filename": "约定",
                "memory_domain": domain, "content": "要求每次都用这种说法", "explicit": True,
                "evidence": "我习惯了这种说法", "evidence_rounds": [1]}], history_sources=batch)
            assert result["rejected"] == 1
    assert not store.load_all()


@pytest.mark.parametrize("domain", ["fact", "relation", "state"])
def test_permanent_portrait_source_uses_profile_not_tier(store, domain):
    from run.memory import freeze, memory_tail
    from run.memory.store import connection
    if domain == "state":
        # Existing data only. State creation and promotion still stop at seven days.
        store.create_fragment("seven_days", "资料", "当前项目报告使用中文。", domain=domain)
        with connection(store.root, store.user, write=True) as db:
            db.execute("UPDATE memory_fragments SET tier='permanent',expires_at=NULL")
    else:
        store.create_fragment("permanent", "资料", "当前项目报告使用中文。", domain=domain)
    rows, _ = freeze(store)
    assert [(r["tier"], r["domain"]) for r in rows] == [("permanent", domain)]
    _review(store, lambda page: _answer({"segments": [{"text": "报告使用中文", "sources": [1]}]}))
    assert store.important_view_status()["segments"][0]["sources"] == [1]
    store.config["memory"] = {"profile": "work"}
    assert bool(freeze(store)[0]) == (domain == "fact")
    assert store.important_view_is_current() == (domain == "fact")
    store.config["memory"] = {}
    store.edit_fragment("permanent", "资料", "报告改用英文。")
    assert "source_changed" in store.important_view_status()["reason_codes"]
    assert memory_tail(store, 24000)["invalid_memory"] == ["M1"]
    store.delete_fragment("permanent", "资料")
    assert "source_missing" in store.important_view_status()["reason_codes"]
    assert not store.important_view(enabled=True, budget=24000)[2]
