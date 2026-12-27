"""Request-level accounting against disposable real SQLite archives; no external inference."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from datetime import datetime, timedelta, timezone
import json
import sqlite3

import pytest

from provider.protocol.models import KemoRequest, Usage
from run.cards import CardStore, IntegrationStore, session_key
from run.cards import optimize, schema, usage
from run.cards import MeteredProvider
from run.config import ConfigError, token_retention_days
from run.history import delete_all_sessions, delete_session, session_statistics
from run.cards import token_consumption_report as report
from run.infra import SchemaMigrationError
from tests.cards import test_runtime
from tests.cards.test_runtime import call, definition, response, run
from tests.agents import test_general_worker
from tests.agents.test_general_worker import OUTPUT
from tests.agents.test_subagent_continuation import Provider, call as child_call, write_plugin

root = test_runtime.root
workspace = test_general_worker.workspace
NOW = datetime(2026, 12, 20, 16, 5, tzinfo=timezone.utc)


def start(root, name="a", source="web"):
    store = CardStore(root, "alice")
    turn = IntegrationStore(store, source, name, source + "-" + name)
    turn.start()
    turn.metered = True
    return turn


def add(db, scope, event, inputs, outputs, *, at=NOW, state="final", cache=None):
    usage.record(db, scope, usage.identity("request", event), "request",
                 usage.counts(dict(input_tokens=inputs, output_tokens=outputs, cached_input_tokens=cache)),
                 model="fixture", state=state, at=at)


def read(root, **options):
    return report(root, "alice", now=NOW, **options)


def test_turn_cache_parent_and_calendar_buckets(root):
    turn = start(root)
    with turn.store.db(write=True) as db:
        add(db, turn.usage_scope, "A", 5, 1, at=NOW - timedelta(minutes=15), state="partial")
        add(db, turn.usage_scope, "A", 10, 2, cache=0)
        add(db, turn.usage_scope, "A", 99, 99, state="partial")
        add(db, turn.usage_scope, "B", 100, 8, cache=65)
        add(db, turn.usage_scope, "C", 50, 2)
    today = read(root)
    assert today["total_tokens"] == today["trend"][0] == 160
    assert today["cache_rate"] == 65 and today["cache_base"] == 100
    assert today["request_count"] == 2 and not today["estimated"]
    last_week = read(root, period="7d")
    assert last_week["trend"] == [0] * 5 + [12, 160]
    assert last_week["cache_base"] == 110 and last_week["request_count"] == 3
    for period in ("30d", "year", "all"):
        stats = read(root, period=period)
        assert sum(stats["trend"]) == stats["total_tokens"] == 172
    saved = session_statistics(root, "alice", "web", "a")
    assert saved["usage"]["total_tokens"] == 172
    assert saved["usage"]["cache_hit_rate"] == round(65 / 110, 6)
    (root / "users/bob").mkdir(exist_ok=True)
    assert report(root, "bob", now=NOW)["total_tokens"] == 0


def test_replay_concurrent_and_transaction_rollback(root):
    turn = start(root)
    def emit(n):
        with turn.store.db(write=True) as db:
            add(db, turn.usage_scope, f"id-{n % 13}", 12, 1)
    with ThreadPoolExecutor(max_workers=6) as pool:
        list(pool.map(emit, range(52)))
    with pytest.raises(RuntimeError), turn.store.db(write=True) as db:
        add(db, turn.usage_scope, "rollback", 999, 1)
        raise RuntimeError("before commit")
    with pytest.raises(RuntimeError):
        emit(1)
        raise RuntimeError("after commit")
    emit(1)
    assert read(root)["total_tokens"] == 13 * 13
    assert read(root)["request_count"] == 13
    pages = [read(root, dimension="request", page=page, page_size=5) for page in (1, 2, 3)]
    assert [p["more"] for p in pages] == [True, True, False]
    assert len({entry["id"] for page in pages for entry in page["rows"]}) == 13


def test_purge_detaches_receipts_without_reanimating_parent(root):
    a, b = start(root), start(root, source="app")
    scope = usage.replace(a.usage_scope, task="private-task", agent="worker", parent="private-root")
    with a.store.db(write=True) as db:
        add(db, scope, "old", 100, 12)
        usage.record_tool(db, scope, "file", "private-call", at=NOW)
        add(db, b.usage_scope, "other", 200, 14)
    a.finish("cancelled")
    b.finish("cancelled")
    before = read(root)
    assert len(read(root, dimension="session")["rows"]) == 2
    assert delete_session(root, "alice", "web", "a") == 1
    assert before == read(root)
    with a.store.db(write=True) as db:
        add(db, scope, "late", 50, 2)
        add(db, scope, "old", 100, 12)
        data = str([tuple(r) for r in db.execute("SELECT * FROM usage_events")])
        for part in ("private-task", "private-call", "private-root", scope.turn, scope.generation):
            assert part not in data
    assert not read(root, dimension="request", filters={"session": scope.key})["rows"]
    assert session_statistics(root, "alice", "app", "a")["usage"]["total_tokens"] == 214
    delete_all_sessions(root, "alice")
    assert read(root)["total_tokens"] == 378
    assert read(root)["tool_count"] == 1
    assert not read(root, dimension="task")["rows"]


def _run_tools(root, calls, launches):
    class Main:
        def create(self, request):
            return response(request, "", calls) if not launches else response(request)

    def worker(**kwargs):
        launches.append("work")
        return {"ok": True}

    return list(run(root, Main(), tools=[definition(root, worker)]))


@pytest.mark.parametrize("failure", ["ABORT", "ROLLBACK"])
def test_tool_receipt_isolated_without_masking_lost_transaction(root, failure, caplog):
    store = CardStore(root, "alice")
    store.ensure_session("web", "s1")
    with store.db(write=True) as db:
        # Fail after event and hour updates, not just at the first INSERT.
        db.execute(f"""CREATE TRIGGER break_tool_meter BEFORE UPDATE ON usage_totals
                       WHEN new.axis='session' AND new.tool_count>0
                       BEGIN SELECT RAISE({failure},'tool meter unavailable'); END""")
    launches = []
    events = _run_tools(root, [call()], launches)
    with store.db() as db:
        registered = db.execute("SELECT status FROM card_tool_executions").fetchall()
        assert not db.execute("SELECT 1 FROM usage_events WHERE kind='tool'").fetchone()
        assert not db.execute("SELECT 1 FROM usage_totals WHERE tool_count>0").fetchone()
    if failure == "ROLLBACK":
        assert events[-1].type == "error" and not registered and not launches
    else:
        assert events[-1].type == "done" and launches == ["work"]
        assert [row[0] for row in registered] == ["completed"]
        assert [c.raw_kind for c in test_runtime.history(root) if c.raw_kind.startswith("tool_")] == [
            "tool_call", "tool_result"]
        assert "tool meter unavailable" in caplog.text


def test_synthetic_receipts_never_count_as_launches_even_in_old_archives(root):
    launches = []
    events = _run_tools(root, [call(), call("work", "callid_b")], launches)
    assert events[-1].type == "done" and launches == ["work"]
    assert report(root, "alice", dimension="tool")["tokens"]["tool_count"] == 1
    store = CardStore(root, "alice")
    with store.db(write=True) as db:
        assert db.execute("SELECT started_at FROM card_tool_executions WHERE status='duplicate_blocked'").fetchone()[0] == ""
        # Old writers stamped a synthetic result too. A real failed dispatch still counts.
        db.execute("UPDATE card_tool_executions SET started_at=? WHERE status='duplicate_blocked'", (usage.stamp(NOW),))
        db.execute("UPDATE card_tool_executions SET status='failed' WHERE status='completed'")
        db.execute("DROP TRIGGER usage_detach")
        db.execute("DROP TABLE usage_events")
        db.execute("DROP TABLE usage_totals")
        db.execute("PRAGMA user_version=10")
    assert session_statistics(root, "alice", "web", "s1")["tool_calls"] == 1
    assert report(root, "alice", period="all")["tool_count"] == 1
    with store.db() as db:
        assert db.execute("SELECT sum(tool_count) FROM usage_events").fetchone()[0] == 1


def _closed_plan_turn(root, iid, *, child_before_close=False):
    store = CardStore(root, "alice")
    turn = IntegrationStore(store, "web", "a", iid)
    turn.start()
    turn.metered = True
    store.append("web", "a", iid, "user_text", {"text": "run", "metadata": {"task_plan_id": "plan_12345678"}},
                 level="initial", event_key=iid + ":initial")
    turn.request_started()
    turn.request_finished(accepted_seq=store.snapshot("web", "a").last_seq)
    child = usage.replace(turn.usage_scope, agent="worker", task="child")
    with store.db(write=True) as db:
        add(db, turn.usage_scope, iid + "-main", 100, 10, at=NOW - timedelta(minutes=15))
        if child_before_close:
            add(db, child, iid + "-child", 20, 2)
    turn.finish("completed", final_payload={"text": "done"}, metadata={"usage": {
        "prompt_tokens": 120 if child_before_close else 100, "completion_tokens": 12 if child_before_close else 10,
        "total_tokens": 132 if child_before_close else 110, "provider_request_count": 2 if child_before_close else 1,
    }})
    return turn, child


def test_retention_does_not_shrink_history_or_restore_expired_report(root):
    from web.service import WebRunService
    turn, child = _closed_plan_turn(root, "step", child_before_close=True)
    service = WebRunService(root)

    def check(history, retained):
        item = service.history("alice", "a", view="turns")["integrations"][0]
        assert item["usage"]["total_tokens"] == item["task_plan_total"]["usage"]["total_tokens"] == history
        assert read(root, period="all")["total_tokens"] == retained
        assert session_statistics(root, "alice", "web", "a")["usage"]["total_tokens"] == retained

    check(132, 132)
    assert usage.expire(root, "alice", days=1, now=NOW) == 1
    check(132, 22)
    with turn.store.db(write=True) as db:
        add(db, child, "late", 5, 1, state="partial")
        add(db, child, "late", 7, 2)
    check(141, 31)
    assert usage.expire(root, "alice", days=1, now=NOW + timedelta(days=1)) == 2
    check(141, 0)
    assert delete_session(root, "alice", "web", "a")
    with turn.store.db() as db:
        assert not db.execute("SELECT 1 FROM usage_totals").fetchone()


def test_expired_inflight_stream_replaces_history_without_reopening_report(root):
    from web.service import WebRunService
    turn, child = _closed_plan_turn(root, "step")
    meter = MeteredProvider(None, root, "alice", child)
    first, other = (KemoRequest.create(model="worker", input=[]) for _ in range(2))
    meter.write(first, Usage(input_tokens=20, output_tokens=1), "partial")
    meter.write(other, None, "unknown")
    future = max(NOW, datetime.now(timezone.utc)) + timedelta(days=2)
    assert usage.expire(root, "alice", days=1, now=future) == 3
    meter.write(first, Usage(input_tokens=20, output_tokens=2), "final")
    meter.write(first, Usage(input_tokens=90), "partial")
    meter.write(other, Usage(input_tokens=5), "final")
    item, = WebRunService(root).history("alice", "a", view="turns")["integrations"]
    assert item["usage"]["total_tokens"] == 137
    assert item["usage"]["provider_request_count"] == 3 and item["usage"]["unknown_count"] == 0
    with turn.store.db() as db:
        assert not db.execute("SELECT 1 FROM usage_events").fetchone()
    assert session_statistics(root, "alice", "web", "a")["usage"]["total_tokens"] == 0


def test_late_child_counted_in_plan_across_pages(root):
    from web.service import WebRunService
    first, child = _closed_plan_turn(root, "first")
    last, _ = _closed_plan_turn(root, "last")
    with first.store.db(write=True) as db:
        add(db, child, "late", 20, 2)
        add(db, last.usage_scope.for_tool("media", "call"), "media", 3, 1)
    service = WebRunService(root)
    for view in ("turns", "raw"):
        item, = service.history("alice", "a", view=view, limit=1)["integrations"]
        assert item["usage"]["total_tokens"] == 114
        assert item["task_plan_total"]["usage"]["total_tokens"] == 246
        assert item["task_plan_total"]["usage"]["provider_request_count"] == 4


def test_real_main_parallel_tools_and_direct_multimodal_accounting(root):
    class Main:
        calls = 0

        def create(self, request):
            self.calls += 1
            if self.calls == 1:
                return response(request, "", [call("work"), call("multimodal", "callid_b")])
            return response(request)

    def media(context, **kwargs):
        meter = MeteredProvider(Provider([OUTPUT]), root, "alice", context["usage_scope"])
        req = KemoRequest.create(model="media-test", input=[])
        meter.create(req)
        return {"ok": True}

    events = list(run(root, Main(), tools=[definition(root, lambda **_: {"ok": True}),
                                            definition(root, media, "multimodal")]))
    assert events[-1].type == "done", events[-1].error
    assert events[-1].usage is not None
    assert events[-1].usage["total_tokens"] == 13
    totals = report(root, "alice", dimension="tool")
    assert totals["tokens"]["total_tokens"] == 13
    assert totals["tokens"]["request_count"] == 3
    assert totals["tokens"]["tool_count"] == 2
    assert {r["id"]: (r["tool_count"], r["total_tokens"]) for r in totals["rows"]} == {
        "work": (1, 0), "multimodal": (1, 3)}
    calls = report(root, "alice", dimension="call", filters={"tool": "multimodal"})
    assert len(calls["rows"]) == 1
    payload = report(root, "alice", dimension="request", filters={"call": calls["rows"][0]["id"]})
    assert [item["model"] for item in payload["rows"]] == ["media-test"]


def test_owned_child_and_independent_usage_share_report_not_history(workspace):
    from run.agents import TaskCoordinator, AgentRunner, AgentScheduler

    root, config = workspace
    write_plugin(root)
    provider = Provider([OUTPUT, [child_call()], OUTPUT])
    runner = AgentRunner(root, "alice", config=config, provider_factory=lambda _: provider)
    runner.run("general_worker", {"task": "independent"})
    assert not CardStore(root, "alice").path.exists()
    assert report(root, "alice")["total_tokens"] == 3
    jobs = report(root, "alice", dimension="session")["rows"]
    assert [(row["id"], row["total_tokens"]) for row in jobs] == [("", 3)]
    assert not CardStore(root, "alice").path.exists()
    turn = start(root)
    parent = TaskCoordinator(root, "alice", "web", "a", "owner", {
        "_cardstream_integration_id": turn.id, "_cardstream_generation": turn.generation,
        "_cardstream_meter_key": turn.store.meter.key,
    })
    scheduler = AgentScheduler.from_runner(runner)
    try:
        ownership = parent.ownership("dispatch")
        task = scheduler.submit("general_worker", {"task": "secret-task-body"}, allow_sync=True,
                                source="web", session_id="a", ownership=ownership, config=config, timeout=20)
        scheduler.wait(task, 30, source="web", session_id="a")
        assert parent.ledger.get(task, "web", "a")["status"] == "completed"
        assert session_statistics(root, "alice", "web", "a")["usage"]["total_tokens"] == 6
        assert report(root, "alice")["total_tokens"] == 9
        details = report(root, "alice", dimension="task", filters={"session": session_key("web", "a")})
        assert [row["id"] for row in details["rows"]] == [task]
        assert details["rows"][0]["tool_count"] == 1
        assert details["rows"][0]["total_tokens"] == details["tokens"]["total_tokens"] == 6
        assert "secret-task-body" not in json.dumps(details)
        assert report(root, "alice", dimension="agent")["rows"][0]["total_tokens"] == 9
        assert report(root, "alice", dimension="tool", filters={"task": task})["rows"][0]["id"] == "write"
    finally:
        scheduler.close(wait=True, cancel_pending=True)


def test_retention_is_global_bounded_and_independent_of_history(root):
    turn = start(root)
    turn.store.append("web", "a", turn.id, "user_text", {"text": "preserve"})
    for scope in (turn.usage_scope, usage.Scope(agent="task")):
        with usage.usage_writer(root, "alice", background=not scope.key) as db:
            for n in range(501):
                add(db, scope, scope.agent + str(n), 1, 1, at=NOW - timedelta(hours=1))
            add(db, scope, scope.agent + "today", 2, 1)
    assert usage.expire(root, "alice", days=0, now=NOW) == 0
    assert usage.expire(root, "alice", days=1, now=NOW) == 1002
    assert usage.expire(root, "alice", days=1, now=NOW) == 0
    assert read(root, period="all")["total_tokens"] == 6
    assert session_statistics(root, "alice", "web", "a")["usage"]["total_tokens"] == 3
    assert turn.store.raw_page("web", "a")[0].raw_payload["text"] == "preserve"
    assert token_retention_days({}) == 0
    for bad in (True, -1, "0", 1.5, 3651):
        with pytest.raises(ConfigError):
            token_retention_days({"cron": {"token_retention_days": bad}})


def test_readonly_v10_backfill_rollback_and_final_copy(root, monkeypatch):
    turn = start(root)
    turn.finish("cancelled", metadata={"usage": {"input_tokens": 70, "output_tokens": 20,
        "cached_input_tokens": 30, "provider_request_count": 2}})
    path = turn.store.path
    with closing(sqlite3.connect(path)) as db, db:
        db.execute("DROP TRIGGER usage_detach")
        db.execute("DROP TABLE usage_events")
        db.execute("DROP TABLE usage_totals")
        db.execute("PRAGMA user_version=10")
    before = path.read_bytes()
    from run.memory.sources import _attach_history
    with closing(sqlite3.connect(":memory:", uri=True)) as memory:
        assert _attach_history(memory, root, "alice")
        assert memory.execute("SELECT count(*) FROM history.card_integrations").fetchone()[0] == 1
    totals = report(root, "alice")
    assert totals["estimated"] and totals["total_tokens"] == 90 and totals["request_count"] == 2
    for filters in ({}, {"session": turn.key}):
        rows = report(root, "alice", period="all", dimension="session", filters=filters)["rows"]
        assert [(row["id"], row["total_tokens"]) for row in rows] == [(turn.key, 90)]
    assert before == path.read_bytes()
    clone = optimize.compact_history_copy(path, root / "v11.sqlite3", final=True)
    assert clone["source_logical_sha256"] == clone["logical_sha256"]
    with monkeypatch.context() as m:
        m.setattr(usage, "backfill", lambda *args: (_ for _ in ()).throw(RuntimeError("after schema")))
        with pytest.raises(SchemaMigrationError):
            with turn.store.db():
                pass
    with closing(sqlite3.connect(path)) as db:
        assert db.execute("PRAGMA user_version").fetchone()[0] == 10
        assert db.execute("SELECT name FROM sqlite_schema WHERE name='usage_events'").fetchone() is None
    for _ in range(2):
        with turn.store.db() as db:
            assert db.execute("PRAGMA user_version").fetchone()[0] == schema.SCHEMA_VERSION
            assert db.execute("SELECT count(*) FROM usage_events").fetchone()[0] == 1
    assert totals == report(root, "alice")
    assert delete_session(root, "alice", "web", "a")
    assert totals == report(root, "alice")


def test_unknown_receipt_then_actual_and_stream_snapshot_replay(root):
    turn = start(root)
    req = KemoRequest.create(model="fixture", input=[])
    meter = MeteredProvider(None, root, "alice", turn.usage_scope)
    meter.write(req, None, "unknown")
    assert report(root, "alice")["unknown_count"] == 1
    meter.write(req, Usage(input_tokens=9), "partial")
    meter.write(req, Usage(input_tokens=9), "partial")
    meter.write(req, Usage(input_tokens=9, output_tokens=3), "final")
    meter.write(req, Usage(input_tokens=4), "partial")
    totals = report(root, "alice")
    assert totals["total_tokens"] == 12 and totals["request_count"] == 1 and totals["unknown_count"] == 0


def test_purge_during_a_partial_request_accepts_last_usage_anonymously(root):
    turn = start(root)
    with turn.store.db(write=True) as db:
        add(db, turn.usage_scope, "late", 10, 1, state="partial")
    turn.finish("cancelled")
    delete_session(root, "alice", "web", "a")
    with turn.store.db(write=True) as db:
        add(db, turn.usage_scope, "late", 10, 7)
        add(db, turn.usage_scope, "late", 10, 10)
    stats = read(root, dimension="request")
    assert stats["tokens"]["total_tokens"] == 17 and stats["tokens"]["request_count"] == 1
    assert not stats["rows"][0]["integration_id"] and "session_id" not in stats["rows"][0]
    assert read(root, dimension="session")["rows"][0]["id"] == ""


def test_failed_usage_and_no_replay_on_journal_failure(root, monkeypatch):
    from run.cards import usage_meter

    class Provider:
        attempts = 0

        def create(self, request):
            self.attempts += 1
            if self.attempts == 1:
                error = RuntimeError("transport")
                setattr(error, "failed_usage", {"input_tokens": 30, "output_tokens": 4})
                raise error
            return response(request)

    turn = start(root)
    engine = Provider()
    meter = MeteredProvider(engine, root, "alice", turn.usage_scope)
    request = KemoRequest.create(model="test", input=[])
    with pytest.raises(RuntimeError, match="transport"):
        meter.create(request)
    assert report(root, "alice")["total_tokens"] == 34
    meter.create(request)
    totals = report(root, "alice")
    assert totals["total_tokens"] == 5 and totals["request_count"] == 1

    def blocked(*args, **kwargs):
        raise sqlite3.OperationalError("full")

    monkeypatch.setattr(usage_meter, "usage_writer", blocked)
    assert meter.create(KemoRequest.create(model="test", input=[])).usage.total_tokens == 5
    meter.tool_started(call())
    assert engine.attempts == 3


def test_resumed_child_reusing_tool_id_and_request_drilldown(root):
    turn = start(root)
    scope = usage.replace(turn.usage_scope, task="task-1", agent="worker")
    with turn.store.db(write=True) as db:
        for index in (1, 2):
            run_scope = usage.replace(scope, run_count=index)
            usage.record_tool(db, run_scope, "multimodal", "callid_a", at=NOW)
            add(db, run_scope.for_tool("multimodal", "callid_a"), str(index), 100, 10)
    data = read(root, dimension="call")
    assert len(data["rows"]) == data["tokens"]["tool_count"] == 2
    for item in data["rows"]:
        assert item["tool_count"] == 1 and item["total_tokens"] == 110
        receipt = read(root, dimension="request", filters={"call": item["id"]})["rows"][0]
        assert receipt["session_id"] == "a" and receipt["integration_id"] == turn.id
        assert receipt["task_id"] == scope.task and receipt["call_key"] == item["id"]


def test_filtered_report_and_ranking_keep_time_boundaries(root):
    turn = start(root)
    with turn.store.db(write=True) as db:
        for offset in (-365, -364, -30, -29, -7, -6, -1, 0, 1):
            add(db, turn.usage_scope, str(offset), 1, 0, at=NOW + timedelta(days=offset))
    for period, count in (("today", 1), ("7d", 3), ("30d", 5), ("year", 7), ("all", 8)):
        stats = read(root, dimension="session", period=period)
        assert stats["tokens"]["total_tokens"] == stats["rows"][0]["total_tokens"] == count
        selected = read(root, period=period, filters={"session": turn.key})
        assert selected == stats["tokens"]
    with turn.store.db(write=True) as db:
        db.execute("DROP TRIGGER usage_detach")
    with pytest.raises(SchemaMigrationError):
        with turn.store.db(write=True):
            pass


def test_meter_maintenance_failure_does_not_block_memory_recovery(root, monkeypatch):
    from run.scheduler.maintenance import MaintenanceScheduler

    def fail(*args, **kwargs):
        raise sqlite3.OperationalError("full")

    errors = []
    scheduler = MaintenanceScheduler(root, history_summary_enabled=False,
                                     on_error=lambda key, exc: errors.append(key))
    monkeypatch.setattr(usage, "expire", fail)
    monkeypatch.setattr(scheduler, "_recover_pending_memory", lambda user: "checked")
    monkeypatch.setattr(scheduler, "_review_contexts", lambda user: {})
    summary = scheduler.scan_once(now=NOW, force=True)["alice"]
    assert summary["memory_recovery"] == "checked"
    assert summary["token_cleanup"] == {"error": "OperationalError"}
    assert "token_cleanup:alice" in errors


@pytest.mark.parametrize("misses", [1, 2])
def test_missing_main_receipt_cannot_be_replaced_by_equal_count_child(root, monkeypatch, misses):
    from run.cards import usage_meter
    from web.service import WebRunService

    attempts = []

    def unavailable(db, scope, *args, **kwargs):
        if not scope.tool and len(attempts) < misses:
            attempts.append(args[0])
            raise sqlite3.OperationalError("temporary journal outage")
        return usage.record(db, scope, *args, **kwargs)

    monkeypatch.setattr(usage_meter, "record", unavailable)
    calls = []

    class Main:
        def create(self, request):
            calls.append(request.request_id)
            return response(request, "", [call("multimodal")]) if len(calls) == 1 else response(request)

    def media(context, **kwargs):
        provider = MeteredProvider(Provider([OUTPUT]), root, "alice", context["usage_scope"])
        provider.create(KemoRequest.create(model="media-test", input=[]))
        return {"ok": True}

    terminal = list(run(root, Main(), tools=[definition(root, media, "multimodal")]))[-1]
    assert terminal.type == "done" and terminal.usage is not None and len(calls) == 2 and len(set(attempts)) == 1
    assert terminal.usage["total_tokens"] == 13 and terminal.usage["provider_request_count"] == 3
    item, = WebRunService(root).history("alice", "s1", view="turns")["integrations"]
    assert item["usage"]["total_tokens"] == 13
    assert bool(item["usage"].get("accounting_incomplete")) == (misses == 2)
    assert report(root, "alice")["total_tokens"] == (8 if misses == 2 else 13)


def test_direct_final_adjusts_closed_turn_even_without_child(root):
    from web.service import WebRunService

    turn = start(root)
    s = turn.store
    s.append("web", "a", turn.id, "user_text", {"text": "q"}, level="initial", event_key=turn.id + ":initial")
    turn.request_started()
    turn.request_finished(accepted_seq=s.snapshot("web", "a").last_seq)
    with s.db(write=True) as db:
        add(db, turn.usage_scope, "direct", 100, 1, state="partial")
    turn.finish("completed", final_payload={"text": "done"}, metadata={"usage": {
        "total_tokens": 101, "prompt_tokens": 100, "completion_tokens": 1, "provider_request_count": 1}})
    with s.db(write=True) as db:
        add(db, turn.usage_scope, "direct", 100, 10)
    item, = WebRunService(root).history("alice", "a", view="turns")["integrations"]
    assert item["usage"]["total_tokens"] == read(root)["total_tokens"] == 110


def test_closed_turn_without_initial_receipts_keeps_main_when_child_arrives_first(root):
    turn = start(root)
    direct = dict(total_tokens=9, input_tokens=7, output_tokens=2, provider_request_count=1)
    saved = usage.inclusive(direct, None, live=True)
    assert saved["accounting_incomplete"] and saved["total_tokens"] == 9
    with turn.store.db(write=True) as db:
        add(db, turn.usage_scope.for_tool("image", "call"), "child", 3, 2)
        child_only = usage.turn_totals(db, turn.key, [turn.id])[turn.id]
        corrected = usage.inclusive(saved, child_only)
        assert corrected["total_tokens"] == 14 and corrected["provider_request_count"] == 2
        assert corrected["accounting_incomplete"]
        assert usage.inclusive(direct, child_only) == direct  # Old unmarked snapshots are ambiguous.
        add(db, turn.usage_scope, "main", 7, 5)
        full = usage.turn_totals(db, turn.key, [turn.id])[turn.id]
        updated = usage.inclusive(corrected, full)
        assert updated["total_tokens"] == 17 and updated["provider_request_count"] == 2
        assert "accounting_incomplete" not in updated and "direct_fallback" not in updated


def test_unknown_receipt_is_not_replaced_by_empty_live_counters():
    unknown = dict(zip(usage.COUNTERS, usage.counts({})))
    direct = dict(total_tokens=0, input_tokens=0, output_tokens=0, provider_request_count=1)
    result = usage.inclusive(direct, {False: unknown}, live=True)
    assert result["unknown_count"] == 1 and "direct_fallback" not in result
