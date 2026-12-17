import asyncio
from datetime import timedelta

import httpx
import pytest

from plugins.memory_manage.tool import run as memory_manage
from run.cards import CardStore, IntegrationStore
from run.config.prompt import build_prompt_bundle
from run.config.prompt_sources import read_dynamic_tail
from run.memory import MemoryStore, local_day, utc_now
from run.memory.replacements import confirm_replacement, preview_replacement, recall_replacements
from run.memory.sources import HistorySourceBatch, register_sources
from run.memory.store import connection, database_path
from tests.cards.test_runtime import response, root, run
from web.app import create_app
from web.service import WebRunService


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


def test_preview_is_read_only_and_confirmation_only_writes_relation(root, pair):
    path = database_path(root, "alice")
    before = path.read_bytes()
    store = MemoryStore(root, "alice", {})
    originals = store.load_all()
    view = preview_replacement(root, "alice", OLD_REF, NEW_REF)
    assert view["can_confirm"] and view["status"] == "needs_review"
    assert view["newer"]["content"] == NEW
    assert "整体迁到" in view["newer"]["evidence"][0]["content"]
    assert not recall_replacements(root, "alice")
    assert path.read_bytes() == before
    assert confirm_replacement(root, "alice", snapshot=view["snapshot"], **pair)["status"] == "confirmed"
    assert store.load_all() == originals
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
    view = preview_replacement(root, "alice", OLD_REF, NEW_REF)
    confirm_replacement(root, "alice", snapshot=view["snapshot"], **pair)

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
    view = preview_replacement(root, "alice", OLD_REF, NEW_REF)
    confirm_replacement(root, "alice", snapshot=view["snapshot"], **pair)
    now = utc_now()
    if loss == "expiry":
        now += timedelta(days=8)
    elif loss == "deleted":
        store.delete_fragment("seven_days", "项目新地址.md")
    elif loss == "withdrawn":
        assert WebRunService(root).withdraw_integration(
            "alice", "项目新地址.md", 1, NEW_RAW, expected_integration_id="项目新地址.md",
        )["raw_preserved"]
        withdrawn = preview_replacement(root, "alice", OLD_REF, NEW_REF)
        assert not withdrawn["can_confirm"] and withdrawn["newer"]["evidence"] == []
    else:
        store.edit_fragment("seven_days", "项目新地址.md", "本周在测试机使用路径 B")
    result, = recall_replacements(root, "alice", now=now)["facts"]
    assert result["historical"]["text"] == OLD
    assert result["current"] is None and result["status"] == "needs_review"
    assert EXTRA in store.load_tier("permanent")[0]["content"]


def test_preview_does_not_infer_replacement_from_newer_temporary_text(root, pair, monkeypatch):
    ref = "seven_days:临时测试.md"
    tmp = "本周在另一台机器用路径 B 跑测试"
    seed(root, monkeypatch, ref, tmp, tmp, utc_now())
    view = preview_replacement(root, "alice", OLD_REF, ref)
    assert view["status"] == "needs_review"
    assert view["newer"]["evidence"][0]["content"] == tmp
    assert not recall_replacements(root, "alice")
    state = "seven_days:测试状态.md"
    seed(root, monkeypatch, state, tmp, tmp, utc_now(), domain="state")
    assert not preview_replacement(root, "alice", OLD_REF, state)["can_confirm"]
    assistant = "seven_days:助手猜测.md"
    seed(root, monkeypatch, assistant, NEW, NEW, utc_now(), role="agent_text")
    assert not preview_replacement(root, "alice", OLD_REF, assistant)["can_confirm"]


def test_confirmation_rechecks_exact_evidence_and_snapshot(root, pair):
    view = preview_replacement(root, "alice", OLD_REF, NEW_REF)
    with pytest.raises(ValueError, match="仍可读取"):
        confirm_replacement(root, "alice", snapshot=view["snapshot"], **{**pair, "newer_card": "invented"})
    MemoryStore(root, "alice", {}).edit_fragment("seven_days", "项目新地址.md", NEW + "。")
    with pytest.raises(ValueError, match="已变化"):
        confirm_replacement(root, "alice", snapshot=view["snapshot"], **pair)
    assert recall_replacements(root, "alice") == {}


def test_web_preview_and_confirmation_require_explicit_confirmation(root, pair):
    asyncio.run(_check_web_preview_and_confirmation(root, pair))


async def _check_web_preview_and_confirmation(root, pair):
    backend = WebRunService(root)
    path = "/api/users/alice/memory/replacements"
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=create_app(service=backend)),
                                 base_url="http://localhost") as client:
        preview = await client.get(path + "/preview", params={"older_ref": OLD_REF, "newer_ref": NEW_REF})
        assert preview.status_code == 200, preview.text
        assert preview.headers["Cache-Control"] == "private, no-store"
        fields = {**pair, "snapshot": preview.json()["snapshot"]}
        for body in (fields, {**fields, "confirmed": False}, {**fields, "confirmed": 1}):
            assert (await client.post(path, json=body)).status_code == 400
        assert not recall_replacements(root, "alice")
        confirmed = await client.post(path, json={**fields, "confirmed": True})
        assert confirmed.status_code == 200, confirmed.text
        assert confirmed.json()["status"] == "confirmed"
