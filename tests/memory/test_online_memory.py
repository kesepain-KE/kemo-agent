"""The screenshot's delete call and bulk online changes on disposable profiles."""
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from pathlib import Path
from typing import Any

import pytest
import yaml

from cron.system_tasks import execute_memory_defrag
from plugins.memory_manage.tool import (
    memory_archive, memory_list, memory_maintain, memory_search,
    run as manage,
)
from run.memory import MemoryStore, query_memory, update_catalog, utc_now
from run.memory.control import retired
from run.memory.generated_skills import record_sources, reconcile
from run.memory.online import maintain_online
from run.memory.store import connection
from run.memory.work import WorkLedger
from tests.cards import test_runtime
from tests.cards.test_runtime import call, definition, response, run
from tests.memory.test_memory_controls import batch, context
from tests.type_assertions import require_present


root = test_runtime.root


TIER = "seven_days"
NAME = "MOSS Hoshino Turbo12 随机种子要求.md"
TEXT = "整理一下我的记忆，过时和重复的直接清理"
TAGS = ["文件树", "预览", "项目甲", "默认深度", "界面", "目录"]


@pytest.fixture
def store(root):
    return MemoryStore(root, "alice", {})


def ref(name):
    return TIER + ":" + name + ".md"


def delete(store, name=NAME, text=TEXT, **extra):
    return manage("delete", tier=TIER, filename=name, context=context(store.root, text), **extra)


def maintain(store, *changes):
    return manage("maintain", changes=list(changes), context=context(store.root, TEXT))


def tool_schema(name: str):
    manifest = Path(__file__).resolve().parents[2] / "plugins/memory_manage/plugin.yaml"
    tools = yaml.safe_load(manifest.read_text(encoding="utf8"))["tools"]
    return next(item["input_schema"] for item in tools if item["name"] == name)


def new_tool(store, name: str, function):
    return definition(store.root, function, name=name, schema=tool_schema(name))


def test_question_in_main_conversation_can_classify_all_tiers(store):
    tiers = ["seven_days"] * 16 + ["half_year"] * 2 + ["permanent", "one_month"]
    for n, tier in enumerate(tiers):
        store.create_fragment(tier, f"记录{n}", f"待分类的项目资料{n}")
    tools = [
        new_tool(store, "memory_list", memory_list),
        new_tool(store, "memory_maintain", memory_maintain),
    ]

    class Provider:
        count = 0

        def create(self, request):
            self.count += 1
            if self.count == 1:
                return response(request, "", [call("memory_list", tier="all",
                                                   limit=500, compact=True, include_content=False)])
            if self.count == 2:
                changes = [dict(op="classify", memory_ref=f"{tier}:记录{n}.md",
                                tags=TAGS, importance="high") for n, tier in enumerate(tiers)]
                return response(request, "", [call("memory_maintain", "callid_tags", changes=changes)])
            return response(request)

    events = list(run(store.root, Provider(), text="你确定？永久层也没有，全部补上", tools=tools))
    assert events[-1].type == "done", events[-1].error
    results = [e.result for e in events if e.type == "tool_call_result" and not e.metadata.get("execution_live")]
    assert len(results) == 2 and results[-1]["ok"], results[-1]
    assert results[-1]["result"]["applied"] == 20
    assert len(query_memory(store.root, "alice", tags=["文件树"], limit=30)["matches"]) == 20
    assert require_present(store.get_entry("permanent", "记录18"))["content"] == "待分类的项目资料18"


def test_permanent_classification_respects_snapshots_and_allows_cross_tier_links(store):
    for n in ("甲", "乙", "丙"):
        store.create_fragment("permanent", n, "名称对应" + n)
    store.create_fragment(TIER, "临时", "临时项目")
    from run.memory.online import memory_snapshots
    ctx = {"root": str(store.root), "user": "alice", "memory_intent_current": True}
    read = manage("list", tier="permanent", compact=True, context=ctx)
    records = [{"name": "memory_manage", "result": {"ok": True, "result": read}}]
    changes = [dict(op="classify", memory_ref=f"permanent:{name}.md",
                    tags=TAGS, importance="low") for name in ("甲", "乙", "丙")]
    ctx["memory_snapshots"] = memory_snapshots(records, {"changes": changes})
    assert len(ctx["memory_snapshots"]) == 3
    store.edit_fragment("permanent", "乙", "人工修订")
    update_catalog(store.root, "alice", action="classify", id="f3", revision=1, tags=TAGS, importance="high")
    changes += [dict(op="archive", memory_ref="permanent:甲.md"),
                dict(op="repair", memory_ref="permanent:甲.md", new_filename="新名"),
                dict(op="merge", memory_ref=ref("临时"), targets=["permanent:乙.md"]),
                dict(op="link", memory_ref=ref("临时"), targets=["permanent:甲.md"], kind="related")]
    report = manage("maintain", changes=changes, context=ctx)
    assert report["applied"] == 2 and report["rejected"] == 5 and not report["exports"]
    assert "已变化" in report["results"][1]["reason"]
    assert maintain(store, changes[2])["rejected"] == 1
    assert [m["memory_ref"] for m in query_memory(store.root, "alice", importance=["low"])["matches"]] == ["permanent:甲.md"]
    assert require_present(store.get_entry("permanent", "乙"))["content"] == "人工修订"
    assert store.locate("甲") and store.locate("临时") and not store.locate("新名")


def test_existing_delete_without_get_archives_and_preserves_new_evidence(store):
    body = "旧任务的随机种子要求。"
    store.create_fragment(TIER, NAME, body)
    record_sources(store.root, "alice", "fixture-skill", [TIER + ":" + NAME])
    old = batch(body)
    result = delete(store)
    assert result["archived"] and result["row_removed"] and not result["forgotten"]
    assert result["archive_export"] == "published"
    assert not store.locate(NAME) and not query_memory(store.root, "alice")["matches"]
    assert reconcile(store.root, "alice")["fixture-skill"]["status"] == "stale"
    job = WorkLedger(store.root, "alice").require(result["archive_id"])
    assert job["payload"]["fragment"]["content"] == body
    with connection(store.root, "alice") as db:
        assert not retired(db, NAME, body)
        assert not db.execute("SELECT * FROM memory_retired").fetchall()
        assert not db.execute("PRAGMA foreign_key_check").fetchall()
    retry = delete(store)
    assert retry["status"] == "already_archived" and not retry["row_removed"]
    assert retry["archive_id"] == result["archive_id"]
    files = list((store.root / "users/alice/improve/expired_memory/maintenance").glob("*/*.md"))
    assert len(files) == 1 and body in files[0].read_text(encoding="utf8")
    candidate = dict(action="create", filename=NAME, content=body, evidence_rounds=[1])
    assert store.upsert_candidates([candidate], history_sources=old)["rejected"] == 1
    assert store.upsert_candidates([candidate])["rejected"] == 1
    assert store.upsert_candidates([candidate], history_sources=batch(body))["created"] == [NAME]


def test_unpublished_archive_retry_then_explicit_forget_follows_merged_lineage(store, monkeypatch):
    now = utc_now()
    store.create_fragment(TIER, "甲", "项目文件树自动展开。", now=now)
    store.create_fragment(TIER, "乙", "项目文件树可以收拢。", now=now)
    with monkeypatch.context() as patch:
        def offline(*args):
            raise OSError("offline")
        patch.setattr("run.memory.defrag.publish_duplicate", offline)
        report = maintain(store, {"op": "merge", "memory_ref": ref("甲"), "targets": [ref("乙")]})
        assert report["applied"] == 1 and report["archive_pending"] == 2 and report["status"] == "partial"
        assert delete(store, "甲")["archive_export"] == "pending"
        assert len(WorkLedger(store.root, "alice").pending("archive")) == 3
        retired_result = manage("forget", tier=TIER, filename="甲", context=context(store.root, "请忘记甲"))
        assert retired_result["retired"] and not retired_result["row_removed"]
    assert execute_memory_defrag(store.root, "alice", cancel_event=None, config={
        "memory": {"fragment_maintenance": "preview"},
    })["archive_pending"] == 0
    assert not (store.root / "users/alice/improve/expired_memory").exists()
    with connection(store.root, "alice") as db:
        assert retired(db, "新名称.md", "项目文件树可以收拢。")
        assert retired(db, "乙.md", "不同正文")


def test_export_failure_retries_only_markdown(store, monkeypatch):
    store.create_fragment(TIER, NAME, "旧内容")
    with monkeypatch.context() as patch:
        def offline(*args):
            raise OSError("disk full")
        patch.setattr("run.memory.defrag.publish_duplicate", offline)
        result = delete(store)
        assert result["archive_export"] == "pending"
        assert not store.locate(NAME)
    store.create_fragment(TIER, NAME, "新内容")
    assert execute_memory_defrag(store.root, "alice", cancel_event=None, config={
        "memory": {"fragment_maintenance": "preview"},
    })["archive_pending"] == 0
    assert require_present(store.get_entry(TIER, NAME))["content"] == "新内容"
    assert WorkLedger(store.root, "alice").require(result["archive_id"])["status"] == "completed"


@pytest.mark.parametrize("segments", [False, True])
def test_archived_source_is_not_current_in_either_portrait_format(store, segments):
    store.create_fragment(TIER, NAME, "来源甲")
    store.create_fragment(TIER, "另一个", "来源乙")
    body = "[M1] 甲\n\n[M2] 乙"
    groups = [{"id": "M1", "length": 6, "sources": [1]}, {"id": "M2", "length": 6, "sources": [2]}]
    (store.root / "users/alice/memory_temporary_important.md").write_text(body, encoding="utf8")
    kwargs = {"body": body, "segments": groups} if segments else {}
    store.set_important_view_sources([NAME, "另一个"], **kwargs)
    delete(store)
    status, _, candidate = store.important_view(enabled=True, budget=200)
    assert status["reason_codes"] == ["source_withdrawn"] and not status["is_current"]
    if segments:
        assert status["invalid_memory"] == ["M1"]
        listed = manage("list", tier="important", include_content=True, context=context(store.root, TEXT))
        assert listed["entries"][0]["content"] == "[M2] 乙"
    else:
        assert not candidate


def test_bulk_uses_selected_references_not_the_portrait_or_automatic_recall(store):
    now = utc_now()
    for name in ("甲", "乙", "丙", "丁", "戊"):
        store.create_fragment(TIER, name, "项目文件树自动展开。项目文件树可以收拢。" if name == "甲"
                              else "界面主题跟随桌面。界面主题跟随桌面。" if name == "乙" else name, now=now)
    store.config["memory"] = {"portrait_sources": [], "fragment_maintenance": "preview"}
    report = maintain_online(store, [
        {"op": "split", "memory_ref": ref("甲"), "cuts": [1]},
        {"op": "compact", "memory_ref": ref("乙")},
        {"op": "classify", "memory_ref": ref("丙"), "tags": TAGS, "importance": "high"},
        {"op": "link", "memory_ref": ref("丙"), "targets": [ref("丁")], "kind": "related"},
        {"op": "archive", "memory_ref": ref("戊")},
        {"op": "archive", "memory_ref": ref("甲")},
        {"op": "archive", "memory_ref": "permanent:永久.md"},
        {"op": "archive", "memory_ref": ref("丁"), "targets": [ref("丙")]},
        {"op": "delete", "memory_ref": ref("丁")},
        {"op": "archive", "memory_ref": "seven_days:丁*.md"},
    ])
    assert report["status"] == "partial" and report["applied"] == 5 and report["rejected"] == 5
    assert len(report["results"][0]["result_ids"]) == 2
    assert not store.locate("戊") and store.locate("丁")
    assert require_present(store.get_entry(TIER, "乙"))["content"] == "界面主题跟随桌面。"
    hit, = query_memory(store.root, "alice", tags=["文件树"])["matches"]
    assert hit["importance"] == "high"
    assert len(query_memory(store.root, "alice", action="neighbors", id=hit["id"])["matches"]) == 1
    assert maintain(store, {"op": "unlink", "memory_ref": ref("丙"),
                            "targets": [ref("丁")], "kind": "related"})["applied"] == 1
    assert not query_memory(store.root, "alice", action="neighbors", id=hit["id"])["matches"]


def test_independent_denials_and_real_owner_revocation(store):
    store.create_fragment(TIER, "甲", "原文甲")
    store.create_fragment(TIER, "乙", "原文乙")
    store.create_fragment(TIER, "丙", "过期", now=utc_now() - timedelta(days=10))
    store.create_fragment("permanent", "长期", "永久约定")
    update_catalog(store.root, "alice", action="pause", id="f1", revision=1)
    update_catalog(store.root, "alice", action="classify", id="f2", revision=1, tags=TAGS, importance="high")
    denied = maintain(store, *[{"op": "archive", "memory_ref": ref(n)} for n in ("甲", "乙", "丙")])
    assert denied["rejected"] == 3 and not denied["applied"] and not denied["exports"]
    with pytest.raises(ValueError, match="已变化"):
        manage("delete", tier="permanent", filename="长期", id="f4", revision=2, context=context(store.root, TEXT))
    ctx = context(store.root, "这条不用了？")
    with pytest.raises(ValueError, match="读取版本"):
        manage("forget", tier="permanent", filename="长期", context=ctx)
    with pytest.raises(PermissionError, match="已变化"):
        manage("forget", tier="permanent", filename="长期", id="f4", revision=2, context=ctx)
    result = manage("forget", tier="permanent", filename="长期", id="f4", revision=1, context=ctx)
    assert result["action"] == "forget"
    assert result["forgotten"] and not result["archived"]
    with pytest.raises(PermissionError):
        store.create_fragment(TIER, "另一名称", "永久约定")


@pytest.mark.parametrize("extra", [
    {"agent": "self_improve"}, {"agent": "memory_temporary_important"}, {"agent": "other"},
    {"memory_intent_current": False}, {"memory_intent_current": None},
])
def test_archive_cannot_impersonate_owner_or_ignore_restrictions(store, extra):
    store.create_fragment(TIER, NAME, "当前事实")
    attempts: list[dict[str, Any]] = [
        dict(action="delete", filename=NAME, tier=TIER),
        dict(action="forget", filename=NAME, tier=TIER, id="f1", revision=1),
        dict(action="add", filename="新", tier=TIER, content="正文"),
        dict(action="edit", filename=NAME, tier=TIER, content="改写", id="f1", revision=1),
        dict(action="maintain", changes=[{"op": "archive", "memory_ref": TIER + ":" + NAME}]),
    ]
    for args in attempts:
        with pytest.raises(PermissionError):
            manage(context=context(store.root, TEXT) | extra, **args)
    assert store.locate(NAME)


def test_concurrent_screenshot_deletes_are_serialized_without_approvals(store):
    names = [f"条目{i}" for i in range(7)]
    for name in names:
        store.create_fragment(TIER, name, name)
    with ThreadPoolExecutor(max_workers=7) as pool:
        receipts = list(pool.map(lambda name: delete(store, name), names))
    assert len({receipt["archive_id"] for receipt in receipts}) == 7 and not store.load_all()


def test_main_loop_honors_previous_read_revision_including_target(store):
    for name in ("甲", "乙", "丙", "丁"):
        store.create_fragment(TIER, name, "原文" + name)
    tools = [
        new_tool(store, "memory_list", memory_list),
        new_tool(store, "memory_maintain", memory_maintain),
        new_tool(store, "memory_archive", memory_archive),
    ]

    class Provider:
        calls = 0

        def create(self, request):
            self.calls += 1
            if self.calls == 1:
                return response(request, "", [call("memory_list", tier=TIER, compact=True)])
            if self.calls == 2:
                store.edit_fragment(TIER, "乙", "人工修正")
                return response(request, "", [call("memory_maintain", "callid_b", changes=[
                    {"op": "merge", "memory_ref": ref("甲"), "targets": [ref("乙")]},
                    {"op": "archive", "memory_ref": ref("丙")},
                ])])
            if self.calls == 3:
                return response(request, "", [call("memory_archive", "callid_c",
                                                   tier=TIER, filename="乙.md")])
            if self.calls == 4:
                return response(request, "", [call("memory_archive", "callid_d",
                                                   tier=TIER, filename="丁.md")])
            return response(request)

    events = list(run(store.root, Provider(), text=TEXT, tools=tools))
    assert events[-1].type == "done", events[-1].error
    assert not store.locate("丙") and not store.locate("丁")
    assert require_present(store.get_entry(TIER, "甲"))["content"] == "原文甲"
    assert require_present(store.get_entry(TIER, "乙"))["content"] == "人工修正"


def test_exact_repeats_keep_qualifiers_and_ignore_different_creation_dates(store):
    text = "报告必须保留日期，不写入共享规则。"
    store.create_fragment(TIER, "左", text, now=utc_now() - timedelta(days=1))
    store.create_fragment(TIER, "右", text)
    result = maintain(store, {"op": "merge", "memory_ref": ref("右"), "targets": [ref("左")]})
    assert result["applied"] == 1 and result["entries"][0]["memory_ref"] == ref("左")
    assert require_present(store.get_entry(TIER, "左"))["content"] == text
    assert not store.locate("右")


def test_state_cannot_be_withdrawn_by_online_maintenance(store):
    store.create_fragment(TIER, NAME, "近期状态", domain="state")
    with pytest.raises(ValueError, match="近期状态"):
        delete(store)
    assert store.locate(NAME)


def test_snapshot_rejects_reused_name_after_withdrawal(store):
    store.create_fragment(TIER, NAME, "旧状态")
    old = manage("get", tier=TIER, filename=NAME, context=context(store.root, TEXT))
    assert delete(store, id=old["id"], revision=old["revision"])["archived"]
    store.create_fragment(TIER, NAME, "新状态")
    with pytest.raises(ValueError, match="记忆已变化"):
        delete(store, id=old["id"], revision=old["revision"])
    assert require_present(store.get_entry(TIER, NAME))["content"] == "新状态"


def test_archive_rollback_on_storage_failure_and_bounded_invalid_requests(store, monkeypatch):
    import sqlite3

    store.create_fragment(TIER, NAME, "应保留")
    with pytest.raises(ValueError):
        maintain(store, *[{"op": "archive", "memory_ref": TIER + ":" + NAME}] * 21)

    def broken(*args):
        raise sqlite3.OperationalError("fail after preimage")

    monkeypatch.setattr("run.memory.online.record_withdrawal", broken)
    with pytest.raises(sqlite3.OperationalError):
        delete(store)
    assert store.locate(NAME) and not WorkLedger(store.root, "alice").pending("archive")


def test_polite_request_repairs_title_and_merges_without_saving_the_command(store):
    now = utc_now()
    for name, body in (("错名", "项目甲使用蓝色主题。"), ("春", "一项工作。"), ("夏", "一项工作。")):
        store.create_fragment(TIER, name, body, now=now)
    record_sources(store.root, "alice", "fixture-skill", [ref("错名")])
    store.set_important_view_sources(["错名.md"])
    ctx: dict[str, Any] = context(store.root, "能帮我整理一下临时记忆吗？")
    before = manage("get", tier=TIER, filename="错名", context=ctx)
    repair = dict(op="repair", memory_ref=ref("错名"), new_filename="项目甲主题.md")
    result = manage("maintain", changes=[repair], context=ctx)
    assert not result["ok"] and result["error"]["category"] == "precondition_failed"
    assert "读取版本" in result["error"]["message"]
    ctx["memory_snapshots"] = {ref("错名"): [before["id"], before["revision"]]}
    result = manage("maintain", changes=[
        repair, {"op": "merge", "memory_ref": ref("春"), "targets": [ref("夏")]},
        {"op": "archive", "memory_ref": ref("错名")},
    ], context=ctx)
    assert result["applied"] == 2 and result["rejected"] == 1 and not store.locate("错名")
    after = manage("get", tier=TIER, filename="项目甲主题", context=ctx)
    assert after["content"] == "项目甲使用蓝色主题。" and after["revision"] == before["revision"] + 1
    assert after["id"] == before["id"] and after["memory_ref"] == ref("项目甲主题")
    assert result["entries"][0]["memory_ref"] == after["memory_ref"]
    archive, = result["results"][0]["archive_ids"]
    job = WorkLedger(store.root, "alice").require(archive)["payload"]
    assert job["fragment"]["filename"] == "错名.md" and job["keep_ref"] == ref("项目甲主题")
    assert not store.important_view_is_current()
    source = reconcile(store.root, "alice")["fixture-skill"]
    assert source["status"] == "active" and source["sources"][0]["filename"] == "项目甲主题.md"
    with connection(store.root, "alice") as db:
        row = db.execute("SELECT * FROM memory_fragments WHERE filename='项目甲主题.md'").fetchone()
        for key in ("content_hash", "content_updated_at", "weight", "expires_at", "evidence_at", "evidence_order"):
            assert row[key] == job["fragment"][key]
    from run.memory.control import admissible
    for text in (ctx["memory_owner_text"], "有些记忆过期了，你整理一下", "合并重复项"):
        assert not admissible(text)  # Passive extraction is independent of the online edit tool.
    assert not store.locate("新偏好")


def test_repair_storage_fault_rolls_back_the_entire_batch(store, monkeypatch):
    from run.memory import MemoryIntegrityError

    store.create_fragment(TIER, "错名", "待修复")
    store.create_fragment(TIER, "另一条", "待归档")

    def broken(*args):
        raise MemoryIntegrityError("probe", "broken metadata")

    monkeypatch.setattr("run.memory.online.transfer_sources", broken)
    with pytest.raises(MemoryIntegrityError):
        maintain(store, dict(op="archive", memory_ref=ref("另一条")),
                 dict(op="repair", memory_ref=ref("错名"), id="f1", revision=1, new_filename="新名"))
    assert store.locate("错名") and store.locate("另一条") and not store.locate("新名")
    assert not WorkLedger(store.root, "alice").pending("archive")


def test_repair_requires_current_version_and_never_overwrites_or_revives(store):
    store.create_fragment(TIER, "标题甲", "旧正文")
    store.create_fragment("permanent", "标题乙", "永久")
    store.create_fragment(TIER, "已遗忘", "不得复活")
    assert store.forget("已遗忘")
    repair = dict(op="repair", memory_ref=ref("标题甲"), new_filename="标题丙", id="f1", revision=1)
    store.edit_fragment(TIER, "标题甲", "人工新正文")
    result = maintain(store, repair)
    assert not result["ok"] and "已变化" in result["results"][0]["reason"]
    repair["revision"] = 2
    result = maintain(store, *(dict(repair, new_filename=bad) for bad in (
        "标题乙", "已遗忘", "标题*.md", "../标题丙", "密码为abcde",
    )), dict(repair, content="不得重写"))
    assert result["rejected"] == 6 and not result["exports"]
    assert require_present(store.get_entry(TIER, "标题甲"))["content"] == "人工新正文"
    assert maintain(store, repair)["applied"] == 1
    assert require_present(store.get_entry(TIER, "标题丙"))["content"] == "人工新正文"
    assert store.forget("标题丙")
    with connection(store.root, "alice") as db:
        assert retired(db, "标题甲.md", "其他正文")


def test_temporary_tier_is_not_temporary_consent(store):
    from run.memory.control import temporary_only

    text = "请把临时记忆 X 改为正确内容"
    assert not temporary_only(text)
    ctx: dict[str, Any] = context(store.root, text)
    store.create_fragment(TIER, "X", "原始内容")
    store.create_fragment(TIER, "Y", "无关内容")
    args: dict[str, Any] = dict(tier=TIER, filename="X", content="正确内容", context=ctx)
    with pytest.raises(PermissionError, match="已变化"):
        manage("edit", tier=TIER, filename="Y", id="f1", revision=1, content="正确内容", context=ctx)
    with pytest.raises(ValueError, match="不一致"):
        manage("edit", memory_ref=ref("Y"), **args)
    ctx["memory_snapshots"] = {ref("X").casefold(): ["f1", 1]}
    assert manage("edit", **args)["ok"]
    with pytest.raises(PermissionError, match="已变化"):
        manage("edit", **args)
    assert require_present(store.get_entry(TIER, "X"))["content"] == "正确内容"
    assert require_present(store.get_entry(TIER, "Y"))["content"] == "无关内容"
    for limit in ("临时记住", "暂时使用", "只限今天", "本轮先用", "不要永久保存"):
        assert temporary_only(limit)
        assert not manage("maintain", changes=[dict(op="classify", memory_ref=ref("X"),
                          tags=TAGS, importance="high")], context=context(store.root, limit))["rejected"]


@pytest.mark.parametrize("text", [
    "只诊断记忆错配", "仅分析，不做修改", "能初步诊断一下是什么问题吗？", "再试一试呢？请说明状况？",
    "有人说你应该修复临时记忆", "请删除记忆 A、B", "如果我要求你整理一下临时记忆呢？",
])
def test_online_writes_depend_on_structured_operations_not_legacy_prompt_fields(store, text):
    ctx = dict(context(store.root, text), memory_read_only=True, memory_requires_target=True,
               memory_maintenance_restricted=True)
    assert manage("add", tier=TIER, filename="A", content="旧正文", memory_type="A", context=ctx)["ok"]
    assert manage("edit", tier=TIER, filename="A", content="新正文", memory_type="A",
                  id="f1", revision=1, context=ctx)["ok"]
    assert manage("get", tier=TIER, filename="A", context=ctx)["content"] == "新正文"
    assert manage("maintain", context=ctx, changes=[dict(op="classify", memory_ref=ref("A"),
                                                         tags=TAGS, importance="high")])["applied"] == 1
    receipt = manage("delete", tier=TIER, filename="A", context=ctx)
    assert receipt["archived"] and not receipt["forgotten"]
    assert not store.locate("A")


def test_main_loop_still_reads_after_five_denials_and_checks_repair_version(store):
    store.create_fragment(TIER, "原名", "合成数据")
    tools = [
        new_tool(store, "memory_list", memory_list),
        new_tool(store, "memory_maintain", memory_maintain),
        new_tool(store, "memory_archive", memory_archive),
        new_tool(store, "memory_search", memory_search),
    ]

    class Provider:
        count = 0

        def create(self, request):
            self.count += 1
            n = self.count
            assert any(t.name == "memory_list" for t in request.tools)
            if n <= 5:
                name, args = "memory_archive", dict(tier="permanent", filename=f"禁止归档{n}")
            elif n == 6:
                name, args = "memory_list", dict(tier=TIER, compact=True)
            elif n in (7, 9):
                if n == 7:
                    store.edit_fragment(TIER, "原名", "人工修改")
                name, args = "memory_maintain", dict(changes=[dict(
                    op="repair", memory_ref=ref("原名"), new_filename="新标题",
                    **({"id": "f1", "revision": 2} if n == 9 else {}),
                )])
            elif n == 8:
                name, args = "memory_search", dict(query="原名")
            else:
                return response(request)
            return response(request, "", [call(name, f"callid_{n}", **args)])

    events = list(run(store.root, Provider(), text="有些记忆过期了，你整理一下", tools=tools))
    assert events[-1].type == "done", events[-1].error
    results = [e for e in events if e.type == "tool_call_result" and not e.metadata.get("execution_live")]
    assert [e.result["ok"] for e in results] == [False] * 5 + [True, False, True, True]
    assert all(e.metadata["status"] == "failed" for e in results[:5])
    assert results[6].result["error"]["category"] == "precondition_failed"
    assert "已变化" in results[6].result["error"]["message"]
    assert require_present(store.get_entry(TIER, "新标题"))["content"] == "人工修改"


def test_permanent_rename_and_withdraw_keep_revision_and_portrait_boundaries(store):
    body = "正式文档按中文撰写。"
    store.create_fragment("permanent", "旧名", body)
    ctx = context(store.root, TEXT)
    groups = [{"id": "M1", "length": 7, "sources": [1]}]
    store.set_important_view_sources(["旧名"], body="[M1] 中文", segments=groups)
    args: dict[str, Any] = dict(tier="permanent", filename="旧名", new_filename="新名",
                                content=body, memory_type="A", context=ctx)
    with pytest.raises(PermissionError):
        manage("edit", **args)
    with pytest.raises(PermissionError):
        manage("edit", **args, id="f1", revision=2)
    from run.memory import MemoryError
    with pytest.raises(MemoryError, match="敏感"):
        manage("edit", **{**args, "new_filename": "password=example"}, id="f1", revision=1)
    assert store.important_view_is_current()
    assert manage("edit", **args, id="f1", revision=1)["memory_ref"] == "permanent:新名.md"
    status = store.important_view_status()
    assert status["invalid_memory"] == ["M1"] and "source_corrected" in status["reason_codes"]
    store.set_important_view_sources(["新名"], body="[M1] 中文", segments=groups)
    result = manage("delete", tier="permanent", filename="新名", id="f1", revision=2, context=ctx)
    assert result["archived"] and not result["forgotten"] and result["archive_export"] == "published"
    assert not store.locate("新名")
    status = store.important_view_status()
    assert status["invalid_memory"] == ["M1"] and "source_withdrawn" in status["reason_codes"]
    receipt = WorkLedger(store.root, "alice").require(result["archive_id"])["payload"]
    assert receipt["fragment"]["content"] == body and receipt["fragment"]["tier"] == "permanent"
    exported, = (store.root / "users/alice/improve/expired_memory/maintenance").glob("*/*.md")
    assert body in exported.read_text("utf8")
    assert manage("delete", tier="permanent", filename="新名", context=ctx)["status"] == "already_archived"


def test_permanent_online_restructure_rebinds_only_automatic_links(store):
    a, b, c = "permanent:甲.md", "permanent:乙.md", ref("丙")
    body = "报告目录按日期排序。报告目录可以展开。"
    now = utc_now()
    for name in ("甲", "乙"):
        store.create_fragment("permanent", name, body, now=now)
    store.create_fragment(TIER, "丙", body)
    store.set_important_view_sources(["乙"], body="[M1] 目录", segments=[{"id": "M1", "length": 7, "sources": [2]}])
    def change(op, source, *targets, **fields):
        item = dict(op=op, memory_ref=source, **fields)
        if targets:
            item["targets"] = list(targets)
        return maintain(store, item)
    assert change("merge", a, c)["rejected"] == 1
    assert change("link", b, c, kind="supersedes")["rejected"] == 1
    assert change("repair", a, id="f1", revision=1, new_filename="新名")["rejected"] == 1
    assert change("link", c, b, kind="related")["applied"] == 1
    assert change("link", b, c, kind="supplements")["applied"] == 1
    assert change("merge", b, a)["applied"] == 1
    assert store.important_view_status()["segments"][0]["sources"] == [1]
    assert store.important_view_is_current()
    assert change("split", a, cuts=[1])["applied"] == 1
    status = store.important_view_status()
    assert status["segments"][0]["sources"] == [4, 5] and status["invalid_memory"] == ["M1"]
    with connection(store.root, "alice") as db:
        assert set(map(tuple, db.execute("SELECT * FROM memory_auto_links"))) == {
            (3, 4, "related"), (4, 3, "supplements")}
        assert not db.execute("PRAGMA foreign_key_check").fetchall()
    assert change("unlink", a, c, kind="related")["applied"] == 1
    assert change("unlink", c, a, kind="supplements")["rejected"] == 1
    assert change("unlink", a, c, kind="supplements")["applied"] == 1
    store.create_fragment("permanent", "丁", body + body)
    assert change("compact", "permanent:丁.md")["applied"] == 1
    assert change("archive", "permanent:丁.md")["applied"] == 1
    assert all(r["expires_at"] is None for r in store.load_tier("permanent"))
