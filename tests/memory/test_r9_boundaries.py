"""Control publication, event ordering and owner authority across real boundaries."""
import json
import threading
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from hashlib import sha256

import pytest

from plugins.memory_manage.tool import run as manage_memory
from run.cards import CardStore, IntegrationStore
from run.cards.assembly import DynamicTail, RequestSnapshot
from run.conversation import GuidanceInput, GuidanceMailbox
from run.conversation.native_fidelity import NativeFidelity
from run.memory import MemoryIntegrityError, MemoryStore, local_day, query_memory, utc_now
from run.memory import protection
from run.memory.sources import HistorySourceBatch
from run.memory.store import connection, database_path, inspect_database
from tests.cards.test_runtime import call as make_tool_call
from tests.cards.test_runtime import definition, response, root, run as run_events
from tests.memory.test_memory_controls import context, pause
from tests.type_assertions import require_present


def test_missing_database_never_recreated_after_control(root):
    path = database_path(root, "alice")
    path.parent.mkdir(exist_ok=True)
    marker = path.with_name("memory.control")
    marker.write_text("a" * 32, encoding="ascii")
    for reader in (connection, inspect_database):
        with pytest.raises(MemoryIntegrityError):
            with reader(root, "alice"):
                pytest.fail("missing database paired with control marker")
        assert not path.exists()


@pytest.mark.parametrize("reader", [connection, inspect_database])
def test_publication_is_atomic_to_readers(root, reader, monkeypatch):
    store = MemoryStore(root, "alice", {})
    store.create_fragment("seven_days", "项目", "A")
    published, reading, commit = threading.Event(), threading.Event(), threading.Event()
    advance = protection.advance

    def between(db, path):
        advance(db, path)
        published.set()
        assert commit.wait(5)

    from run.infra import SystemCronLease
    acquire = SystemCronLease.try_acquire

    def intercept(lease):
        acquired = acquire(lease)
        if not acquired and published.is_set():
            reading.set()
        return acquired

    def read():
        with reader(root, "alice") as db:
            return db.execute("SELECT paused FROM memory_fragments").fetchone()[0]

    monkeypatch.setattr(protection, "advance", between)
    monkeypatch.setattr(SystemCronLease, "try_acquire", intercept)
    with ThreadPoolExecutor(2) as pool:
        writer = pool.submit(pause, root)
        assert published.wait(5)
        future = pool.submit(read)
        try:
            assert reading.wait(5)
            assert not future.done()
        finally:
            commit.set()
        writer.result(5)
        assert future.result(5) == 1


@pytest.mark.parametrize("domain", ["fact", "state"])
@pytest.mark.parametrize("delay", [timedelta(days=1), timedelta(minutes=1)])
def test_older_raw_cannot_overwrite_even_with_current_hash(root, domain, delay):
    store = MemoryStore(root, "alice", {})
    now = utc_now()
    for seq, delta, body in [(1, timedelta(days=3), "甲"), (7, timedelta(), "乙"), (6, delay, "丙")]:
        t = now - delta
        day = local_day(t)
        batch = HistorySourceBatch(("web", "s", "g"), day, {seq: (str(seq), seq, "user_text", "initial", day)},
                                   {seq: body}, {seq: t.isoformat()})
        c = dict(filename="地点", action="create", content=body, evidence_rounds=[seq], memory_domain=domain)
        if seq != 1:
            item, = query_memory(root, "alice")["matches"]
            c.update(action="revise", memory_ref=item["memory_ref"], expected_id=item["id"],
                     expected_revision=item["revision"], expected_content_hash=sha256(item["snippet"].encode()).hexdigest())
        result = store.upsert_candidates([c], history_sources=batch, now=now)
        assert result["rejected"] == int(seq == 6)
    assert require_present(store.get_entry("seven_days", "地点"))["content"] == "乙"


def test_unbound_portrait_not_in_prompt(root):
    store = MemoryStore(root, "alice", {})
    path = root / "users/alice/memory_temporary_important.md"
    path.write_text("旧画像", encoding="utf8")
    status, _, candidate = store.important_view(enabled=True, budget=100)
    assert not status["is_current"] and not candidate and path.read_text(encoding="utf8") == "旧画像"


def test_preparing_native_request_does_not_commit_it(root):
    cards = CardStore(root, "alice")
    cards.ensure_session("web", "s")
    IntegrationStore(cards, "web", "s", "i").start()
    cards.append("web", "s", "i", "user_text", {"text": "hello"}, level="initial")
    history = cards.snapshot("web", "s")
    nf = NativeFidelity("i")
    tail = DynamicTail(json.dumps({"memory_fact_replacements": "SECRET_UNUSED"}))
    nf.request_extensions(RequestSnapshot(history, "fixed", tail, "[]"))
    items, _ = nf.project(RequestSnapshot(history, "fixed", DynamicTail(), "[]"))
    assert "SECRET_UNUSED" not in str(items)
    nf.project(RequestSnapshot(history, "new", DynamicTail(), "[]"))
    assert nf.fixed is None and not nf.sent_tails


@pytest.mark.parametrize("tier", ["seven_days", "one_month", "half_year", "permanent"])
def test_main_call_uses_structured_tier_not_question_punctuation(root, tier):
    ctx = context(root, "你确定？报告也补上")
    if tier in ("one_month", "half_year"):
        with pytest.raises(PermissionError, match="seven_days"):
            manage_memory("add", context=ctx, tier=tier, filename="报告", content="正式报告使用中文", memory_type="A")
    else:
        assert manage_memory("add", context=ctx, tier=tier, filename="报告", content="正式报告使用中文", memory_type="A")["ok"]
    with pytest.raises(PermissionError):
        manage_memory("add", context={"root": str(root), "user": "alice"}, tier=tier, filename="报告", content="正式报告使用中文", memory_type="A")


@pytest.mark.parametrize("plan", [False, True])
def test_plan_step_is_not_a_main_turn_but_consumed_guidance_is(root, plan):
    mailbox = GuidanceMailbox()

    def work():
        assert mailbox.offer(GuidanceInput(id="guide", text="顺便帮我整理一下"))[0]
        return {"ok": True}

    class Fake:
        count = 0

        def create(self, request):
            self.count += 1
            if not plan and self.count == 1:
                return response(request, "", [make_tool_call("work")])
            if self.count == (1 if plan else 2):
                return response(request, "", [make_tool_call("memory_manage", call_id="callid_b", action="add",
                    tier="permanent" if plan else "seven_days", filename="约定",
                    content="每天自动发送日报" if plan else "我住在北京", memory_type="A")])
            return response(request)

    events = list(run_events(root, Fake(), text="请记住，每天自动发送日报" if plan else "本次不记，我住在北京",
                      tools=[definition(root, manage_memory, name="memory_manage"), definition(root, work)],
                      _guidance_queue=mailbox, _task_plan_mode="executor_managed" if plan else ""))
    assert events[-1].type == "done"
    assert plan or any(e.type == "guidance_applied" for e in events)
    assert [m["snippet"] for m in query_memory(root, "alice")["matches"]] == ([] if plan else ["我住在北京"])


def test_native_replans_before_first_send_without_persisting_stale_prefix(tmp_path):
    from unittest.mock import patch
    from run.engine import iter_request_events
    from tests.core.test_automatic_chat_runtime import workspace
    from tests.provider.test_chat_profiles import response as native_response

    cfg = workspace(tmp_path, "deepseek-flash", stream=False)
    cfg["provider"]["kemo_context_fidelity"] = True
    cfg["todo"] = {"enabled": False}
    for path in (tmp_path / "config/global_config.yaml", tmp_path / "users/alice/user_config.yaml"):
        path.write_text(json.dumps(cfg), encoding="utf-8")
    store = MemoryStore(tmp_path, "alice", cfg)
    store.create_fragment("seven_days", "计划", "UNSENT_MARKER")
    sent, windows = [], []

    def endpoint(request, **_):
        sent.append(request.data)
        return native_response({"content": "OK"}, stream=False)

    with patch("urllib.request.urlopen", side_effect=endpoint):
        events = []
        for event in iter_request_events({"user": "alice", "source": "web", "session_id": "replan",
                                          "prompt": "hello"}, root=tmp_path):
            events.append(event)
            if event.type == "context_window":
                windows.append(event.metadata)
                if len(windows) == 1:
                    assert store.forget("计划")
    assert len(windows) == 2 and not any(w.get("native_transition") for w in windows)
    assert len(sent) == 1 and b"UNSENT_MARKER" not in sent[0]
    assert events[-1].type == "done" and not events[-1].error


def test_restore_mismatch_does_not_migrate_or_back_up(root):
    import sqlite3
    from contextlib import closing
    path = database_path(root, "alice")
    path.parent.mkdir(exist_ok=True)
    with closing(sqlite3.connect(path)) as db:
        db.execute("CREATE TABLE memory_meta(key TEXT PRIMARY KEY, value TEXT)")
        db.execute("INSERT INTO memory_meta VALUES('schema_version','5')")
        db.commit()
    path.with_name("memory.control").write_text("a" * 32, encoding="ascii")
    before = path.read_bytes()
    with pytest.raises(MemoryIntegrityError):
        with connection(root, "alice", write=True):
            pytest.fail("old database accepted")
    assert path.read_bytes() == before and not list(path.parent.glob("*.bak.*"))


@pytest.mark.parametrize("action", ["forged", "stale", "forget"])
def test_deferred_work_respects_current_owner(root, action):
    from run.memory.candidate_work import apply_candidate_work
    store = MemoryStore(root, "alice", {"memory": {"extraction_max_candidates_per_batch": 1}})
    candidate = dict(action="create", filename="目标", content="旧提取")
    if action != "forget":
        store.create_fragment("seven_days", "目标", "原文")
        candidate.update(action="revise", memory_ref="seven_days:目标.md")
        if action == "stale":
            candidate["expected_content_hash"] = sha256("原文".encode()).hexdigest()
    items = [dict(filename="其他", content="第一个"), candidate]
    assert apply_candidate_work(store, items, {}, "queue")["pending_candidates"] == 1
    if action == "forget":
        assert not manage_memory("forget", tier="seven_days", filename="目标", context=context(root, "请忘记目标"))["deleted"]
    else:
        store.edit_fragment("seven_days", "目标", "本人修订")
    result = apply_candidate_work(store, items, {}, "queue")
    assert result["persisted"]["rejected"] == 1
    entry = store.get_entry("seven_days", "目标")
    if action == "forget":
        assert entry is None
    else:
        assert entry and entry["content"] == "本人修订"


def test_explicit_upgrade_needs_the_target_and_body(root):
    from tests.memory.test_memory_controls import batch, proposal
    store = MemoryStore(root, "alice", {})
    store.create_fragment("seven_days", "报告", "用英文")
    item, = query_memory(root, "alice")["matches"]
    c = proposal("用中文", filename="报告", action="revise", memory_ref=item["memory_ref"],
                 expected_content_hash=sha256("用英文".encode()).hexdigest(),
                 expected_id=item["id"], expected_revision=item["revision"])
    assert store.upsert_candidates([c], history_sources=batch("请记住，用中文"))["rejected"] == 1
    source = batch("请把记忆「报告」改为「用中文」并永久记住")
    assert store.upsert_candidates([c], history_sources=source)["updated"] == ["报告.md"]
    assert require_present(store.get_entry("permanent", "报告"))["content"] == "用中文"
    forget = dict(action="forget", content="报告", explicit=True, evidence="报告", evidence_rounds=[1])
    assert store.upsert_candidates([forget], history_sources=batch("请忘记报告"))["forgotten"] == ["报告.md"]


@pytest.mark.parametrize("status", ["pending", "blocked"])
def test_review_requires_export(root, status):
    from cron.important_review import ImportantReview
    review = ImportantReview(root, "alice")
    store = MemoryStore(root, "alice", {})
    store.create_fragment("seven_days", "报告", "用英文")

    def work():
        store.set_important_view_sources(["报告"], body="用英文")
        return {"status": "completed", "memory_update": {"export": status}}

    result = review.run(work)
    assert result["status"] == review.status() == "failed"
    assert result["reason"] == "portrait_export_" + status


def test_pending_export_retry_does_not_repeat_model(root, monkeypatch):
    from plugins.memory_manage import important_view
    from cron.system_tasks import execute_memory_review
    from cron.important_review import ImportantReview
    store = MemoryStore(root, "alice", {})
    store.create_fragment("seven_days", "报告", "用英文")
    store.set_important_view_sources(["报告"], body="用英文")

    def locked(*_):
        raise OSError("locked")

    monkeypatch.setattr(important_view, "_atomic_text", locked)
    result = execute_memory_review(root, "alice", trigger="periodic_scan", config={},
                                   provider_factory=lambda _: pytest.fail("unexpected inference"),
                                   cancel_event=None, task_id="memory_periodic_scan")
    assert result["reason"] == "portrait_export_pending"
    assert ImportantReview(root, "alice").status() == "failed"
    assert store.important_view_status()["export_pending"]


def test_tampered_offset_is_not_a_valid_page(root):
    store = MemoryStore(root, "alice", {})
    for name in ("a", "b", "c"):
        store.create_fragment("seven_days", name, "内容")
    token = query_memory(root, "alice", limit=1)["next_cursor"].split(":")[0]
    for offset in ("0", "01", "１", "2", "3", "10", "-1"):
        with pytest.raises(ValueError):
            query_memory(root, "alice", limit=1, cursor=token + ":" + offset)


@pytest.mark.parametrize("action", ["link", "importance"])
def test_split_never_silently_drops_manual_metadata(root, action):
    from run.memory import MemoryError, MemoryLocation, update_catalog
    store = MemoryStore(root, "alice", {})
    for name in ("a", "b"):
        store.create_fragment("seven_days", name, name)
    a, b = query_memory(root, "alice")["matches"]
    update_catalog(root, "alice", action=action, id=a["id"], revision=a["revision"],
                   importance="high", target=b["id"], target_revision=b["revision"])
    before = query_memory(root, "alice")
    with pytest.raises(MemoryError, match="手动索引"):
        store._split_promote_location(MemoryLocation("seven_days", a["memory_ref"].split(":", 1)[1]), "seven_days", utc_now(),
                                      [{"filename": n, "content": n} for n in ("c", "d")])
    assert query_memory(root, "alice") == before
