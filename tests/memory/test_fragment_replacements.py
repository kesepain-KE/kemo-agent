import asyncio
from datetime import timedelta

import httpx
import pytest

from plugins.memory_manage.tool import run as memory_manage
from run.cards import CardStore, IntegrationStore
from run.config.prompt import build_prompt_bundle
from run.config.prompt_sources import read_dynamic_tail
from run.memory import MemoryStore, local_day, utc_now
from run.memory.replacements import pair_snapshot, recall_replacements
from run.memory.sources import HistorySourceBatch, register_sources
from run.memory.store import connection, database_path
from tests.cards import test_runtime
from tests.cards.test_runtime import response, run
from web.app import create_app
from web.service import WebRunService


root = test_runtime.root


OLD_REF = "permanent:项目旧地址.md"
NEW_REF = "seven_days:项目新地址.md"
OLD = "主仓库位于路径 A"
NEW = "主仓库位于路径 B"
NEW_RAW = "项目甲的主仓库已经从路径 A 整体迁到路径 B，A 不再使用。"
EXTRA = "构建后运行回归测试"
SCOPE = "项目甲 / 主仓库 / 地址"


def seed(root, monkeypatch, ref, text, raw, when, *, domain="fact", role="user_text"):
    tier, name = ref.split(":", 1)
    store = MemoryStore(root, "alice", {})
    store.create_fragment(tier, name, text, now=when, domain=domain)
    cards = CardStore(root, "alice")
    session = cards.ensure_session("web", name)
    level = "initial" if role == "user_text" else "final"
    integration = IntegrationStore(cards, "web", name, name)
    integration.start()
    with monkeypatch.context() as m:
        m.setattr("run.cards.store.utc_now", lambda: when.isoformat())
        card = cards.append("web", name, name, role, {"text": raw}, level=level)
    integration.request_started()
    integration.request_finished(accepted_seq=card.seq)
    integration.finish("completed")
    batch = HistorySourceBatch(("web", name, session["generation"]), local_day(when), {})
    with connection(root, "alice", write=True) as db:
        ident = db.execute("SELECT id FROM memory_fragments WHERE filename=?", (name,)).fetchone()[0]
        register_sources(db, ident, batch, [(card.card_id, card.seq, role, level, local_day(when))])
    return card.card_id


@pytest.fixture
def pair(root, monkeypatch):
    now = utc_now()
    old = seed(root, monkeypatch, OLD_REF, f"{OLD}；{EXTRA}", f"项目甲{OLD}。", now - timedelta(days=30))
    new = seed(root, monkeypatch, NEW_REF, NEW, NEW_RAW, now - timedelta(days=1))
    return dict(older_ref=OLD_REF, newer_ref=NEW_REF, scope=SCOPE, older_text=OLD, newer_text=NEW,
                older_card=old, newer_card=new)


def seed_replacement(root, *, older_ref, newer_ref, older_text, newer_text, older_card, newer_card, scope):
    """Simulate a relation persisted before the manual comparison endpoint was removed."""
    with connection(root, "alice", write=True) as db:
        db.execute("""INSERT INTO memory_fact_replacements(
                          older_id,older_text,older_card,newer_id,newer_text,newer_hash,newer_card,scope,confirmed_at)
                      SELECT o.id,?,?,n.id,?,n.content_hash,?,?,?
                      FROM memory_fragments o, memory_fragments n
                      WHERE o.tier=? AND o.filename=? AND n.tier=? AND n.filename=?""",
                   (older_text, older_card, newer_text, newer_card, scope, utc_now().isoformat(),
                    *older_ref.split(":", 1), *newer_ref.split(":", 1)))
        assert db.total_changes == 1


def test_legacy_replacement_is_read_only_and_keeps_unrelated_facts(root, pair):
    store = MemoryStore(root, "alice", {})
    originals = store.load_all()
    assert not recall_replacements(root, "alice")
    seed_replacement(root, **pair)
    path = database_path(root, "alice")
    before = path.read_bytes()
    assert recall_replacements(root, "alice")["facts"][0]["current"]["text"] == NEW
    assert path.read_bytes() == before
    from run.memory.portrait import freeze
    assert [r["content"] for r in freeze(store)[0]] == [NEW]
    old_only = memory_manage("search_by_content", tier="permanent", query=OLD,
                             context={"root": root, "user": "alice"})
    fact, = old_only["fact_replacements"]["facts"]
    assert fact["current"]["text"] == NEW
    assert fact["historical"]["text"] == OLD
    assert EXTRA in build_prompt_bundle(root, "alice", {}).text
    assert "作为历史" in build_prompt_bundle(root, "alice", {}).text
    assert "memory_fact_replacements" not in read_dynamic_tail(
        root, "alice", {"memory": {"tiered_prompt_injection": False}}, source="web", session_id="s1")
    assert store.load_all() == originals


def test_actual_conversation_requests_carry_current_and_history(root, pair):
    seed_replacement(root, **pair)

    class FixtureProvider:
        def create(self, request):
            wire = request.model_dump_json()
            assert "memory_fact_replacements" in wire
            assert OLD in wire and NEW in wire and EXTRA in wire
            assert "historical" in wire and "current" in wire
            return response(request, NEW if "现在在哪" in wire else OLD)

    events = list(run(root, FixtureProvider(), text="项目甲的主仓库现在在哪？", session_id="current"))
    assert events[-1].type == "done"
    events = list(run(root, FixtureProvider(), text="项目甲的主仓库以前在哪？", session_id="history"))
    assert events[-1].type == "done"
    assert CardStore(root, "alice").raw_page("web", "current", limit=20)[-1].raw_payload["text"] == NEW
    assert CardStore(root, "alice").raw_page("web", "history", limit=20)[-1].raw_payload["text"] == OLD


@pytest.mark.parametrize("loss", ["expiry", "deleted", "withdrawn", "changed"])
def test_successor_loss_does_not_promote_history(root, pair, loss):
    store = MemoryStore(root, "alice", {})
    seed_replacement(root, **pair)
    now = utc_now()
    if loss == "expiry":
        now += timedelta(days=8)
    elif loss == "deleted":
        store.delete_fragment("seven_days", "项目新地址.md")
    elif loss == "withdrawn":
        assert WebRunService(root).withdraw_integration(
            "alice", "项目新地址.md", 1, NEW_RAW, expected_integration_id="项目新地址.md",
        )["raw_preserved"]
        from run.memory import read_memory_sources
        assert not read_memory_sources(root, "alice", memory_ref=NEW_REF)["has_sources"]
    else:
        store.edit_fragment("seven_days", "项目新地址.md", "本周在测试机使用路径 B")
    result, = recall_replacements(root, "alice", now=now)["facts"]
    assert result["historical"]["text"] == OLD
    assert result["current"] is None and result["status"] == "needs_review"
    assert EXTRA in store.load_tier("permanent")[0]["content"]


def test_scheduled_work_cannot_infer_replacements_from_newer_text(root, pair, monkeypatch):
    from cron.system_tasks import execute_memory_defrag
    text = "本周在另一台机器用路径 B 跑测试"
    seed(root, monkeypatch, "seven_days:临时测试.md", text, text, utc_now())
    seed(root, monkeypatch, "seven_days:测试状态.md", text, text, utc_now(), domain="state")
    seed(root, monkeypatch, "seven_days:助手猜测.md", NEW, NEW, utc_now(), role="agent_text")
    stats = execute_memory_defrag(root, "alice", config={"memory": {"fragment_maintenance": "exact"}}, cancel_event=None)
    assert stats["status"] == "completed"
    assert not recall_replacements(root, "alice")


@pytest.mark.parametrize("card", ["invented", "", "other-fragment"])
def test_legacy_replacement_requires_exact_registered_evidence(root, pair, card):
    seed_replacement(root, **{**pair, "newer_card": pair["older_card"] if card == "other-fragment" else card})
    fact, = recall_replacements(root, "alice")["facts"]
    assert fact["status"] == "needs_review" and fact["current"] is None
    assert fact["historical"]["text"] == OLD


def test_retired_web_replacement_routes_cannot_compare_or_confirm(root, pair):
    with connection(root, "alice") as db:
        snapshot = pair_snapshot(*db.execute("SELECT * FROM memory_fragments ORDER BY id").fetchall())

    async def check():
        app = create_app(service=WebRunService(root))
        path = "/api/users/alice/memory/replacements"
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://localhost") as client:
            preview = await client.get(path + "/preview", params={"older_ref": OLD_REF, "newer_ref": NEW_REF})
            assert preview.status_code == 404 and NEW_RAW not in preview.text
            response = await client.post(path, json={**pair, "snapshot": snapshot, "confirmed": True})
            assert response.status_code in (404, 405)
            link = {"action": "link", "id": "f2", "revision": 1,
                    "target": "f1", "target_revision": 1, "kind": "supersedes"}
            denied = await client.post("/api/users/alice/memory/catalog", json=link)
            assert denied.status_code == 400 and "不能用关联登记事实替代" in denied.text

    asyncio.run(check())
    assert not recall_replacements(root, "alice")


def test_more_than_twelve_real_replacements_survive_projection(root, monkeypatch):
    now = utc_now()
    for index in range(1, 14):
        older = f"seven_days:旧{index}.md"
        newer = f"seven_days:新{index}.md"
        old_text, new_text = f"第{index}组在甲", f"第{index}组在乙"
        old_card = seed(root, monkeypatch, older, old_text, old_text, now - timedelta(days=2))
        new_card = seed(root, monkeypatch, newer, new_text, new_text + "，不再使用甲", now - timedelta(days=1))
        seed_replacement(root, older_ref=older, newer_ref=newer, scope=f"项目{index}",
                         older_text=old_text, newer_text=new_text, older_card=old_card, newer_card=new_card)
    tail = read_dynamic_tail(root, "alice", {}, source="web", session_id="s1")
    facts = tail["memory_fact_replacements"]["facts"]
    assert len(facts) == 13
    assert {v["current"]["text"] for v in facts} == {f"第{i}组在乙" for i in range(1, 14)}
    assert {v["historical"]["text"] for v in facts} == {f"第{i}组在甲" for i in range(1, 14)}


def test_paused_cannot_leak_through_recall_or_dynamic_tail(root, pair):
    from run.memory import query_memory, update_catalog
    seed_replacement(root, **pair)
    item, = query_memory(root, "alice", tiers=["seven_days"])["matches"]
    update_catalog(root, "alice", id=item["id"], revision=item["revision"], action="pause")
    assert NEW not in str(recall_replacements(root, "alice"))
    ctx = {"root": root, "user": "alice"}
    for result in (memory_manage("get", tier="permanent", context=ctx, filename="项目旧地址.md"),
                   memory_manage("search_by_content", tier="permanent", context=ctx, query=OLD)):
        fact, = result["fact_replacements"]["facts"]
        assert fact["historical"]["text"] == OLD and fact["status"] == "needs_review"
        assert fact["current"] is fact["newer_ref"] is fact["unverified_text"] is None
        assert NEW not in str(result) and NEW_REF not in str(result)
    assert EXTRA in build_prompt_bundle(root, "alice", {}).text
    assert NEW not in build_prompt_bundle(root, "alice", {}).text
    assert NEW not in str(query_memory(root, "alice", validity=["active", "historical", "needs_review"]))


def test_dynamic_replacement_tail_respects_each_tier_without_reviving_history(root, pair):
    seed_replacement(root, **pair)
    for temporary, permanent in ((False, True), (True, False), (False, False)):
        config = {"memory": {"temporary_prompt_injection": temporary, "permanent_prompt_injection": permanent}}
        tail = read_dynamic_tail(root, "alice", config, source="web", session_id="s1")
        assert (OLD in str(tail)) == permanent
        assert (NEW in str(tail)) == temporary and SCOPE not in str(tail)
        if permanent:
            fact, = tail["memory_fact_replacements"]["facts"]
            assert fact["status"] == "needs_review" and fact["current"] is None and fact["newer_ref"] is None
        elif temporary:
            fact, = tail["memory_fact_replacements"]["facts"]
            assert fact["historical"] is None and fact["current"]["text"] == NEW and OLD_REF not in str(tail)
        else:
            assert "memory_fact_replacements" not in tail
    assert recall_replacements(root, "alice")["facts"][0]["current"]["text"] == NEW


def test_replacement_endpoints_are_not_permanent_maintenance_candidates(root, pair):
    from run.memory.maintenance import maintenance_sources
    from run.memory.online import maintain_online
    seed_replacement(root, **pair)
    store = MemoryStore(root, "alice", {})
    with connection(root, "alice") as db:
        assert not maintenance_sources(db, store, utc_now())
    report = maintain_online(store, [{"op": "archive", "memory_ref": OLD_REF},
                                     {"op": "merge", "memory_ref": NEW_REF, "targets": [OLD_REF]}])
    assert report["rejected"] == 2 and not report["applied"]
    assert recall_replacements(root, "alice")["facts"][0]["current"]["text"] == NEW
