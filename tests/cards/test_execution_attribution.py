"""P3 execution attribution tests: root execution ID propagation and tool-usage linking."""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from datetime import datetime, timedelta, timezone
import json
import sqlite3
import threading
import time

import pytest

from cron.executor import execute_cron_task
from provider.protocol.models import KemoRequest, Usage
from provider.schema import ProviderError
from run.agents import AgentRunner, AgentScheduler, TaskCoordinator, TaskLedger
from run.cards import (
    CARD_SCHEMA_VERSION,
    CardStore,
    IntegrationStore,
    MeteredProvider,
    optimize,
    root_execution_report,
    schema,
    session_key,
    slowest_tool_executions,
    token_consumption_report,
    tool_execution_attribution,
    usage,
)
from run.engine import iter_request_events
from run.history import cleanup_cron_history, delete_all_sessions, delete_session, session_statistics
from run.infra import LogStore, load_simple
from run.scheduler import CronStore, normalize_task
from run.tools import ToolRegistry
from tests.agents import test_general_worker
from tests.agents.test_general_worker import OUTPUT
from tests.agents.test_subagent_continuation import Provider, call as child_call, write_plugin
from tests.cards import test_runtime
from tests.cards.test_runtime import call, definition, response, run
from tests.type_assertions import require_present

root = test_runtime.root
workspace = test_general_worker.workspace
NOW = datetime(2026, 12, 20, 16, 5, tzinfo=timezone.utc)


def _start_integration(base, *, source="web", session_id="s1", iid="int-1", root_id=""):
    store = CardStore(base, "alice")
    turn = IntegrationStore(store, source, session_id, iid, root_execution_id=root_id)
    turn.start()
    turn.metered = True
    return turn


def _add_req(db, scope, req_id, inp, out, *, at=NOW, state="final", model="fixture"):
    usage.record(
        db,
        scope,
        usage.identity("request", req_id),
        "request",
        usage.counts(dict(input_tokens=inp, output_tokens=out)),
        model=model,
        state=state,
        at=at,
    )


def _close_integration(turn, text="done"):
    turn.request_started()
    turn.request_finished(accepted_seq=turn.store.snapshot(turn.source, turn.session_id).last_seq)
    turn.finish("completed", final_payload={"text": text})


def test_root_execution_spans_main_5_concurrent_children_nested_grandchild_and_retry(workspace):
    """A.1 + A.2 + A.4: main + 5 concurrent children + 1 level-2 grandchild + retries share root."""
    base, config = workspace
    write_plugin(base)
    cfg_path = base / "config" / "global_config.yaml"
    cfg_path.write_text(
        json.dumps({**config, "agents": {"output_reserve": 64}, "provider_runtime": {"max_retries": 2}}),
        encoding="utf-8",
    )
    (base / "agents.md").write_text("MANUAL", encoding="utf-8")
    (base / "config" / "global_soul.md").write_text("GLOBAL", encoding="utf-8")
    (base / "users" / "alice" / "user_soul.md").write_text("PERSONA", encoding="utf-8")

    class RetryingMainProvider:
        def __init__(self):
            self.attempts = 0

        def create(self, request):
            self.attempts += 1
            if self.attempts == 1:
                err = ProviderError("transient", category="network", status_code=503, retryable=True)
                setattr(err, "failed_usage", {"input_tokens": 40, "output_tokens": 5})
                raise err
            if self.attempts == 2:
                return response(request, "", [call("orchestrate", "callid_orch")])
            return response(request, "all done")

    child_ids: list[str] = []
    grandchild_id_holder: list[str] = []

    def orchestrate_tool(context, **kwargs):
        root_id = context["root_execution_id"]
        iid = context["integration_id"]
        store = CardStore(base, "alice")
        gen = require_present(store.session(context["source"], context["session_id"]))["generation"]
        coord = TaskCoordinator(
            base, "alice", context["source"], context["session_id"], context["run_id"],
            {
                "_agent_root_task_id": root_id,
                "_cardstream_integration_id": iid,
                "_cardstream_generation": gen,
                "_cardstream_meter_key": store.meter.key,
            },
        )
        coord.ensure_started()

        def make_child_provider(_runtime):
            return Provider([[child_call()], OUTPUT])

        runner = AgentRunner(base, "alice", config=config, provider_factory=make_child_provider)
        scheduler = AgentScheduler.from_runner(runner)
        try:
            ownership = coord.ownership("callid_orch")
            for idx in range(5):
                cid = scheduler.submit(
                    "general_worker",
                    {"task": f"branch-{idx}"},
                    allow_sync=True,
                    source=context["source"],
                    session_id=context["session_id"],
                    ownership=ownership,
                    config=config,
                    timeout=30,
                )
                child_ids.append(cid)
            # Level-2 nested subagent whose direct parent is child_ids[0], sharing the same root.
            nested_ownership = {**ownership, "parent_task_id": child_ids[0]}
            gc_id = scheduler.submit(
                "general_worker",
                {"task": "grandchild-branch"},
                allow_sync=True,
                source=context["source"],
                session_id=context["session_id"],
                ownership=nested_ownership,
                config=config,
                timeout=30,
            )
            grandchild_id_holder.append(gc_id)
            for tid in [*child_ids, gc_id]:
                scheduler.wait(tid, 30, source=context["source"], session_id=context["session_id"])
            coord.notifications()
            coord.acknowledge()
        finally:
            scheduler.close(wait=True, cancel_pending=True)
        return {"ok": True, "children": len(child_ids), "grandchild": grandchild_id_holder[0]}

    provider = RetryingMainProvider()
    events = list(
        run(
            base,
            provider,
            tools=[definition(base, orchestrate_tool, "orchestrate")],
            text="run full tree",
        )
    )
    assert events[-1].type == "done", events[-1].error
    assert provider.attempts == 3  # 1 failed retryable attempt + 2 successful turns.
    root_id = events[-1].metadata["root_execution_id"]
    assert root_id.startswith("main-task-")
    assert len(child_ids) == 5
    grandchild_id = grandchild_id_holder[0]

    with CardStore(base, "alice").db() as db:
        rows = db.execute(
            "SELECT kind,root_execution_id,task_id,parent_id,agent,purpose,total_tokens,request_count,tool_count "
            "FROM usage_events WHERE root_execution_id=?",
            (root_id,),
        ).fetchall()
    assert rows
    # Every event in the tree shares the same root_execution_id.
    assert {r["root_execution_id"] for r in rows} == {root_id}
    # Transport replay reuses request_id (deduped partial -> final): 2 unique main requests + 1 main tool.
    main_rows = [r for r in rows if r["task_id"] == root_id]
    assert sum(r["request_count"] for r in main_rows) == 2
    assert sum(r["tool_count"] for r in main_rows) == 1
    assert all(r["parent_id"] == "" and r["agent"] == "" for r in main_rows)
    # 5 concurrent level-1 children have parent_id == root_id.
    for cid in child_ids:
        c_rows = [r for r in rows if r["task_id"] == cid]
        assert c_rows
        assert all(r["parent_id"] == root_id and r["agent"] == "general_worker" for r in c_rows)
    # Level-2 grandchild has parent_id == child_ids[0] (distinct from root_execution_id!).
    gc_rows = [r for r in rows if r["task_id"] == grandchild_id]
    assert gc_rows
    assert all(r["parent_id"] == child_ids[0] and r["root_execution_id"] == root_id for r in gc_rows)

    # A.2: Main task is no longer filtered out in dimension="task"!
    task_dim = token_consumption_report(base, "alice", dimension="task", filters={"root": root_id})
    returned_task_ids = {r["id"] for r in task_dim["rows"]}
    assert returned_task_ids == {root_id, *child_ids, grandchild_id}
    assert sum(r["total_tokens"] for r in task_dim["rows"]) == task_dim["tokens"]["total_tokens"]

    # A.4: Single aggregate query gives root total & disjoint branch breakdown summing to exact root total.
    summary = root_execution_report(base, "alice", root_id)
    assert len(summary["branches"]) == 7  # 1 main + 5 children + 1 grandchild
    assert sum(b["total_tokens"] for b in summary["branches"]) == summary["totals"]["total_tokens"]
    assert sum(b["request_count"] for b in summary["branches"]) == summary["totals"]["request_count"]
    assert sum(b["tool_count"] for b in summary["branches"]) == summary["totals"]["tool_count"]
    assert all(b["root_total_tokens"] == summary["totals"]["total_tokens"] for b in summary["branches"])
    assert abs(sum(b["token_share_pct"] for b in summary["branches"]) - 100.0) <= 0.1


def test_consecutive_same_session_and_concurrent_crons_never_cross_attribute(root):
    """A.3: consecutive turns in same session + 2 concurrent Crons + create_root lifecycle guards."""
    class SimpleProvider:
        def __init__(self, inp, out):
            self.inp, self.out = inp, out

        def create(self, request):
            resp = response(request, "ok")
            resp.usage = Usage(input_tokens=self.inp, output_tokens=self.out, total_tokens=self.inp + self.out)
            return resp

    e1 = list(run(root, SimpleProvider(100, 10), text="turn 1", session_id="same"))[-1]
    e2 = list(run(root, SimpleProvider(200, 20), text="turn 2", session_id="same"))[-1]
    r1, r2 = e1.metadata["root_execution_id"], e2.metadata["root_execution_id"]
    assert r1 and r2 and r1 != r2
    rep1 = root_execution_report(root, "alice", r1)
    rep2 = root_execution_report(root, "alice", r2)
    assert rep1["totals"]["total_tokens"] == 110
    assert rep2["totals"]["total_tokens"] == 220

    # create_root guards: closed root or cross-integration reuse must fail; same open integration succeeds.
    open_turn = _start_integration(root, session_id="guard", iid="int-guard-1", root_id="main-task-guard-1")
    ledger = TaskLedger(root, "alice")
    ledger.create_root(
        "main-task-guard-1", "web", "guard", "run-1", "att-1", "first",
        cardstream_integration_id=open_turn.id,
        cardstream_generation=open_turn.generation,
    )
    # Same integration while open (decision resume) succeeds.
    ledger.create_root(
        "main-task-guard-1", "web", "guard", "run-1", "att-2", "resume",
        cardstream_integration_id=open_turn.id,
        cardstream_generation=open_turn.generation,
    )
    _close_integration(open_turn)
    open_turn_2 = _start_integration(root, session_id="guard", iid="int-guard-2", root_id="main-task-guard-2")
    with pytest.raises(ValueError, match="跨整合"):
        ledger.create_root(
            "main-task-guard-1", "web", "guard", "run-2", "att-3", "second",
            cardstream_integration_id=open_turn_2.id,
            cardstream_generation=open_turn_2.generation,
        )
    _close_integration(open_turn_2)
    ledger.update("main-task-guard-1", status="completed", response_closed=True)
    with pytest.raises(ValueError, match="作用域"):
        ledger.create_root(
            "main-task-guard-1", "cli", "guard-closed", "run-3", "att-4", "reopen",
        )
    with pytest.raises(ValueError, match="已收束"):
        ledger.create_root(
            "main-task-guard-1", "web", "guard", "run-3", "att-4", "reopen",
        )

    # Two concurrent Cron executions never cross-attribute.
    cron_store = CronStore(root, "alice")
    t1 = cron_store.create(normalize_task(
        title="早报A", prompt="brief A", user="alice", type="once", next_run_at="2026-12-20T08:00:00+08:00",
    ))
    t2 = cron_store.create(normalize_task(
        title="早报B", prompt="brief B", user="alice", type="once", next_run_at="2026-12-20T08:00:00+08:00",
    ))
    barrier = threading.Barrier(2)

    def make_cron_provider(tokens):
        class CronProvider:
            def create(self, request):
                barrier.wait(timeout=5)
                resp = response(request, f"done-{tokens}")
                resp.usage = Usage(input_tokens=tokens, output_tokens=1, total_tokens=tokens + 1)
                return resp

        return lambda _cfg: CronProvider()

    with ThreadPoolExecutor(max_workers=2) as pool:
        f1 = pool.submit(
            execute_cron_task,
            root=root, user="alice", task_id=t1["task_id"],
            provider_factory=make_cron_provider(300),
            tool_registry_factory=lambda _r, _u: ToolRegistry({}),
        )
        f2 = pool.submit(
            execute_cron_task,
            root=root, user="alice", task_id=t2["task_id"],
            provider_factory=make_cron_provider(500),
            tool_registry_factory=lambda _r, _u: ToolRegistry({}),
        )
        res1, res2 = f1.result(timeout=30), f2.result(timeout=30)
    assert res1["status"] == "completed" and res2["status"] == "completed"
    logs = LogStore(root).list_cron("alice", limit=10)
    by_task = {item["task_id"]: item for item in logs}
    cron_r1 = by_task[t1["task_id"]]["result"]["root_execution_id"]
    cron_r2 = by_task[t2["task_id"]]["result"]["root_execution_id"]
    assert cron_r1 and cron_r2 and cron_r1 != cron_r2
    assert root_execution_report(root, "alice", cron_r1)["totals"]["total_tokens"] == 301
    assert root_execution_report(root, "alice", cron_r2)["totals"]["total_tokens"] == 501


_LINKS = ("session_key", "generation", "integration_id", "task_id", "parent_id",
          "call_key", "root_execution_id", "execution_id")


@pytest.fixture
def closed_cron(root, monkeypatch):
    monkeypatch.setattr("run.cards.execution.utc_now", lambda: NOW.isoformat())
    turn = _start_integration(root, source="background:cron:brief", session_id="brief", root_id="main-task-brief")
    tool, _ = turn.register_tool("call_brief", {"name": "work", "arguments": {}})
    scope = usage.replace(turn.usage_scope, task="child", parent=turn.root_execution_id, agent="worker")
    scope = scope.for_tool("work", "call_brief", execution_id=tool["execution_id"])
    with turn.store.db(write=True) as db:
        _add_req(db, scope, "brief", 100, 20)
    turn.tool_result(scope.execution_id, {"ok": True}, status="completed", duration_ms=1)
    _close_integration(turn)
    turn.store.close(turn.source, turn.session_id)
    return turn, scope


def _hide_cron(root):
    after_retention = NOW + timedelta(days=8)
    assert cleanup_cron_history(root, "alice", now=after_retention)["deleted_sessions"] == 1
    assert cleanup_cron_history(root, "alice", now=after_retention)["deleted_sessions"] == 0


def test_cron_hide_preserves_attribution_and_folds_only_session_ranking(root, closed_cron):
    turn, scope = closed_cron
    visible = _start_integration(root, iid="int-visible", root_id="main-task-visible")
    with visible.store.db(write=True) as db:
        _add_req(db, visible.usage_scope, "visible", 30, 4)
    _close_integration(visible)
    visible.store.close(visible.source, visible.session_id)
    with usage.usage_writer(root, "alice", background=True) as db:
        _add_req(db, usage.Scope(), "job", 7, 1, at=NOW - timedelta(minutes=1))

    def report(dimension, **filters):
        return token_consumption_report(root, "alice", now=NOW, dimension=dimension, filters=filters)

    before = report("session")
    assert {r["id"] for r in before["rows"]} == {turn.key, visible.key, ""}
    axes = ("root", "execution", "task", "turn", "agent", "tool", "call", "model", "purpose", "request")
    attributed = {axis: report(axis, root=scope.root)["rows"] for axis in axes}
    assert all(attributed.values())
    _hide_cron(root)
    assert root_execution_report(root, "alice", scope.root)["totals"]["total_tokens"] == 120
    link = tool_execution_attribution(root, "alice", execution_id=scope.execution_id)
    assert link["link_status"] == "linked"
    receipt = next(row for row in link["usage_events"] if row["kind"] == "request")
    assert tuple(receipt[k] for k in _LINKS) == (
        turn.key, turn.generation, turn.id, scope.task, scope.parent, scope.call, scope.root, scope.execution_id,
    )
    assert session_statistics(root, "alice", turn.source, turn.session_id)["usage"]["total_tokens"] == 120
    for axis in axes:
        assert report(axis, root=scope.root)["rows"] == attributed[axis]

    after = report("session")
    assert after["tokens"] == before["tokens"]
    for result in (after, report("session", model="fixture")):
        rows = result["rows"]
        assert [(r["id"], r["total_tokens"]) for r in rows] == [("", 128), (visible.key, 34)]
        assert "session_id" not in rows[0] and rows[0]["last_seen"] == usage.stamp(NOW)
        for field in usage.COUNTERS:
            assert sum(r[field] for r in rows) == result["tokens"][field]
    assert [r["id"] for r in report("session", session=turn.key)["rows"]] == [""]


@pytest.mark.parametrize("bulk", [False, True])
def test_hidden_cron_purge_scrubs_links_and_late_receipts(root, closed_cron, bulk):
    turn, scope = closed_cron
    _hide_cron(root)
    with turn.store.db(write=True) as db:
        state = db.execute("SELECT lifecycle,generation,last_seq FROM card_sessions").fetchone()
        assert state["lifecycle"] == "deleted" and state["generation"] == scope.generation and state["last_seq"] > 0
        _add_req(db, scope, "after-hide", 5, 1)
        late = db.execute("SELECT * FROM usage_events WHERE event_id=?",
                          (usage.identity("request", "after-hide"),)).fetchone()
        assert all(late[k] == "" for k in _LINKS)
        assert db.execute("SELECT total_tokens FROM usage_totals WHERE axis='session' AND bucket=?",
                          (scope.key,)).fetchone()[0] == 120
        hours = db.execute("SELECT * FROM usage_totals WHERE axis='hour'").fetchall()
    before = token_consumption_report(root, "alice", now=NOW)
    assert before["total_tokens"] == 126
    if bulk:
        assert delete_all_sessions(root, "alice") == (1, 0)
    else:
        assert delete_session(root, "alice", turn.source, turn.session_id) == 1
    assert token_consumption_report(root, "alice", now=NOW) == before
    with turn.store.db(write=True) as db:
        assert db.execute("SELECT generation FROM card_sessions").fetchone()[0] != scope.generation
        assert db.execute("SELECT * FROM usage_totals WHERE axis='hour'").fetchall() == hours
        _add_req(db, scope, "after-purge", 3, 1)
        rows = db.execute("SELECT * FROM usage_events").fetchall()
        assert len(rows) == 4 and all(row[k] == "" for row in rows for k in _LINKS)
        assert db.execute("SELECT 1 FROM usage_totals WHERE axis='session'").fetchone() is None
    assert not root_execution_report(root, "alice", scope.root)["branches"]
    assert tool_execution_attribution(root, "alice", execution_id=scope.execution_id)["link_status"] == "missing"


def test_v12_copy_and_upgrade_replace_hide_trigger_without_relinking_history(root, closed_cron):
    turn, scope = closed_cron
    path = turn.store.path
    with closing(sqlite3.connect(path)) as db, db:
        load_simple(db)
        db.execute("DROP TRIGGER usage_detach")
        db.execute(
            "CREATE TRIGGER usage_detach AFTER UPDATE OF lifecycle,generation ON card_sessions "
            "WHEN NEW.lifecycle='deleted' OR OLD.generation!=NEW.generation "
            "BEGIN UPDATE usage_events SET session_key='',generation='',integration_id='',task_id='',parent_id='',"
            "call_key='',root_execution_id='',execution_id='' WHERE session_key=OLD.session_key; "
            "DELETE FROM usage_totals WHERE axis='session' AND bucket=OLD.session_key; END"
        )
        assert schema.storage_incomplete(db)
        db.execute("PRAGMA user_version=12")
        db.row_factory = sqlite3.Row
        _add_req(db, usage.Scope(), "anonymous", 1, 2)

    assert root_execution_report(root, "alice", scope.root)["totals"]["total_tokens"] == 120
    copy = optimize.compact_history_copy(path, root / "v13_copy.sqlite3", final=True)
    assert copy["source_version"] == 12 and copy["target_version"] == 13
    assert copy["source_logical_sha256"] == copy["logical_sha256"]
    with turn.store.db(write=True) as db:
        assert db.execute("PRAGMA user_version").fetchone()[0] == CARD_SCHEMA_VERSION == 13
        assert not schema.storage_incomplete(db)
        sql = db.execute("SELECT sql FROM sqlite_schema WHERE name='usage_detach'").fetchone()[0]
        assert "WHEN OLD.generation IS NOT NEW.generation" in sql and "NEW.lifecycle" not in sql
        row = db.execute("SELECT * FROM usage_events WHERE event_id=?",
                         (usage.identity("request", "anonymous"),)).fetchone()
        assert all(row[k] == "" for k in _LINKS)
    backup, = path.parent.glob("cards.sqlite3.bak.v12.*")
    with closing(sqlite3.connect(backup)) as db:
        assert db.execute("PRAGMA user_version").fetchone()[0] == 12
        assert "NEW.lifecycle" in db.execute("SELECT sql FROM sqlite_schema WHERE name='usage_detach'").fetchone()[0]
    turn.store.close(turn.source, turn.session_id, deleted=True)
    assert root_execution_report(root, "alice", scope.root)["totals"]["total_tokens"] == 120


def test_v11_upgrade_to_v13_and_background_v1_to_v2_preserves_unknown_history(root):
    """A.5: v11 cards.sqlite3 and v1 token_usage.sqlite3 stay readable pre-upgrade and upgrade safely."""
    turn = _start_integration(root, session_id="legacy", iid="int-legacy", root_id="main-task-old")
    with turn.store.db(write=True) as db:
        _add_req(db, turn.usage_scope, "req-old", 100, 20)
    _close_integration(turn)
    cards_path = turn.store.path

    # Downgrade cards.sqlite3 to exact v11 schema (24 columns, old usage_detach trigger).
    with closing(sqlite3.connect(cards_path)) as db, db:
        load_simple(db)
        db.execute("DROP TRIGGER usage_detach")
        db.execute("DROP INDEX IF EXISTS idx_usage_root")
        db.execute("DROP INDEX IF EXISTS idx_usage_execution")
        db.execute("ALTER TABLE usage_events RENAME TO usage_events_v12")
        cols_v11 = usage.FIELDS + usage.COUNTERS
        nums = ",".join(f"{k} INTEGER NOT NULL CHECK(typeof({k})='integer' AND {k}>=0)" for k in usage.COUNTERS)
        db.execute(
            f"CREATE TABLE usage_events("
            f"event_id TEXT PRIMARY KEY, occurred_at TEXT NOT NULL, kind TEXT NOT NULL,"
            f"session_key TEXT NOT NULL, generation TEXT NOT NULL, integration_id TEXT NOT NULL,"
            f"task_id TEXT NOT NULL, parent_id TEXT NOT NULL, agent TEXT NOT NULL,"
            f"purpose TEXT NOT NULL, model TEXT NOT NULL, tool TEXT NOT NULL, call_key TEXT NOT NULL,"
            f"state TEXT NOT NULL, {nums})"
        )
        col_list = ",".join(cols_v11)
        db.execute(f"INSERT INTO usage_events({col_list}) SELECT {col_list} FROM usage_events_v12")
        db.execute("DROP TABLE usage_events_v12")
        db.execute(
            "CREATE TRIGGER usage_detach AFTER UPDATE OF lifecycle,generation ON card_sessions "
            "WHEN NEW.lifecycle='deleted' OR OLD.generation!=NEW.generation "
            "BEGIN UPDATE usage_events SET session_key='',generation='',integration_id='',"
            "task_id='',parent_id='',call_key='' WHERE session_key=OLD.session_key; "
            "DELETE FROM usage_totals WHERE axis='session' AND bucket=OLD.session_key; END"
        )
        db.execute("PRAGMA user_version=11")

    # Seed a genuine v1 token_usage.sqlite3 (24 columns, user_version=1).
    bg_path = usage.background_path(root, "alice")
    bg_path.parent.mkdir(parents=True, exist_ok=True)
    with closing(sqlite3.connect(bg_path)) as db, db:
        load_simple(db)
        nums = ",".join(f"{k} INTEGER NOT NULL CHECK(typeof({k})='integer' AND {k}>=0)" for k in usage.COUNTERS)
        db.execute(
            f"CREATE TABLE usage_events("
            f"event_id TEXT PRIMARY KEY, occurred_at TEXT NOT NULL, kind TEXT NOT NULL,"
            f"session_key TEXT NOT NULL, generation TEXT NOT NULL, integration_id TEXT NOT NULL,"
            f"task_id TEXT NOT NULL, parent_id TEXT NOT NULL, agent TEXT NOT NULL,"
            f"purpose TEXT NOT NULL, model TEXT NOT NULL, tool TEXT NOT NULL, call_key TEXT NOT NULL,"
            f"state TEXT NOT NULL, {nums})"
        )
        db.execute(f"CREATE TABLE usage_totals(axis TEXT NOT NULL, bucket TEXT NOT NULL, {nums}, PRIMARY KEY(axis,bucket))")
        db.execute(
            "INSERT INTO usage_events VALUES('bg-1',?,'request','','','','bg-task','','bg-agent','background','m','','','final',"
            "50,5,55,0,0,1,0,0,0,0)",
            (usage.stamp(NOW),),
        )
        db.execute(
            "INSERT INTO usage_totals VALUES('hour',?,50,5,55,0,0,1,0,0,0,0)",
            (usage.stamp(NOW)[:13],),
        )
        db.execute("PRAGMA user_version=1")

    cards_before = cards_path.read_bytes()
    bg_before = bg_path.read_bytes()

    # Pre-upgrade read-only report works across v11 cards + v1 background DB without mutating files.
    rep = token_consumption_report(root, "alice", now=NOW, dimension="root")
    assert rep["tokens"]["total_tokens"] == 175
    assert [r["id"] for r in rep["rows"]] == [""]  # Pre-v12 history preserved as unknown ("").
    assert cards_path.read_bytes() == cards_before
    assert bg_path.read_bytes() == bg_before

    # optimize.compact_history_copy verifies v11 -> v13 logical digest equality.
    compacted = optimize.compact_history_copy(cards_path, root / "v13_copy.sqlite3", final=True)
    assert compacted["source_logical_sha256"] == compacted["logical_sha256"]
    assert compacted["target_version"] == CARD_SCHEMA_VERSION == 13

    # Writable open upgrades v11 -> v13 (with backup) and v1 -> v2 (with backup).
    with CardStore(root, "alice").db(write=True) as db:
        assert db.execute("PRAGMA user_version").fetchone()[0] == CARD_SCHEMA_VERSION == 13
        old_row = db.execute("SELECT root_execution_id,execution_id FROM usage_events").fetchone()
        assert old_row["root_execution_id"] == "" and old_row["execution_id"] == ""
    assert list(cards_path.parent.glob("cards.sqlite3.bak.v11.*"))

    with usage.usage_writer(root, "alice", background=True) as bg_db:
        assert bg_db.execute("PRAGMA user_version").fetchone()[0] == usage.BACKGROUND_SCHEMA_VERSION == 2
        bg_row = bg_db.execute("SELECT root_execution_id,execution_id FROM usage_events WHERE event_id='bg-1'").fetchone()
        assert bg_row["root_execution_id"] == "" and bg_row["execution_id"] == ""
    assert list(bg_path.parent.glob("token_usage.sqlite3.bak.v1.*"))

    # Upgraded usage_detach trigger scrubs root_execution_id and execution_id on session delete.
    t2 = _start_integration(root, session_id="purge-me", iid="int-purge", root_id="main-task-purge")
    exec_row, _ = t2.register_tool("call_p", {"name": "work", "arguments": {}})
    with t2.store.db(write=True) as db:
        _add_req(db, t2.usage_scope, "req-purge", 10, 2)
    t2.tool_result(exec_row["execution_id"], {"ok": True}, status="completed", duration_ms=1)
    _close_integration(t2, "ok")
    assert delete_session(root, "alice", "web", "purge-me") == 1
    with CardStore(root, "alice").db() as db:
        dumped = str([tuple(r) for r in db.execute("SELECT * FROM usage_events")])
        assert "main-task-purge" not in dumped
        assert exec_row["execution_id"] not in dumped


def test_tool_bidirectional_attribution_normal_fail_cancel_retry_concurrent(root):
    """B.1 + B.2 + B.5: normal, fail, cancel, retry, concurrent parallel tools + synthetic one-sided."""
    started_slow = threading.Event()
    calls_made = []

    class ToolScenarioProvider:
        turn = 0

        def create(self, request):
            self.turn += 1
            if self.turn == 1:
                return response(
                    request,
                    "",
                    [
                        call("fast", "callid_fast"),
                        call("slow", "callid_slow"),
                        call("flaky", "callid_flaky_1"),
                        call("fast", "callid_dup_same_batch"),  # duplicate_blocked synthetic!
                    ],
                )
            if self.turn == 2:
                # Retry flaky tool with a new call_id.
                return response(request, "", [call("flaky", "callid_flaky_2")])
            return response(request, "finished")

    def fast_tool(**kwargs):
        calls_made.append("fast")
        return {"ok": True}

    def slow_tool(**kwargs):
        started_slow.set()
        time.sleep(0.06)
        calls_made.append("slow")
        return {"ok": True}

    flaky_attempts = 0

    def flaky_tool(**kwargs):
        nonlocal flaky_attempts
        flaky_attempts += 1
        if flaky_attempts == 1:
            raise RuntimeError("boom once")
        return {"ok": True}

    events = list(
        run(
            root,
            ToolScenarioProvider(),
            tools=[
                definition(root, fast_tool, "fast"),
                definition(root, slow_tool, "slow"),
                definition(root, flaky_tool, "flaky"),
            ],
        )
    )
    assert events[-1].type == "done", events[-1].error
    root_id = events[-1].metadata["root_execution_id"]

    # Also run a cancelled tool in a separate execution.
    cancel_ev = threading.Event()
    entered_cancel = threading.Event()

    class CancelProvider:
        def create(self, request):
            return response(request, "", [call("cancellable", "callid_cancel")])

    def cancellable_tool(context, **kwargs):
        entered_cancel.set()
        ev = context.get("cancel_event")
        deadline = time.monotonic() + 3.0
        while time.monotonic() < deadline:
            if ev is not None and ev.is_set():
                break
            time.sleep(0.01)
        from run.tools import ToolCancelledError
        raise ToolCancelledError("cancelled by test")

    def trigger_cancel():
        if entered_cancel.wait(5):
            cancel_ev.set()

    canceller = threading.Thread(target=trigger_cancel, daemon=True)
    canceller.start()
    cancel_events = list(
        iter_request_events(
            {"user": "alice", "source": "web", "session_id": "s-cancel", "prompt": "cancel me"},
            root=root,
            provider_factory=lambda _: CancelProvider(),
            tool_registry_factory=lambda *_: ToolRegistry({
                "cancellable": definition(root, cancellable_tool, "cancellable"),
            }),
            cancel_event=cancel_ev,
        )
    )
    canceller.join(timeout=5)
    assert cancel_events[-1].type in {"done", "error"}

    # Check 100% linkage for every launched tool execution and explicit classification for synthetic.
    with CardStore(root, "alice").db() as db:
        exec_rows = db.execute("SELECT * FROM card_tool_executions ORDER BY rowid").fetchall()
    assert len(exec_rows) == 6  # fast, slow, flaky_1(failed), dup(synthetic), flaky_2(completed), cancellable(cancelled)

    launched_count = 0
    synthetic_count = 0
    for row in exec_rows:
        forward = tool_execution_attribution(root, "alice", execution_id=row["execution_id"])
        if row["status"] == "duplicate_blocked":
            synthetic_count += 1
            assert forward["link_status"] == "synthetic_unlaunched"
            assert forward["usage_events"] == []
            continue
        launched_count += 1
        assert forward["link_status"] == "linked", row["status"]
        assert len(forward["usage_events"]) == 1
        u_ev = forward["usage_events"][0]
        assert u_ev["execution_id"] == row["execution_id"]
        assert u_ev["root_execution_id"] != ""
        # Reverse lookup by call_key returns exact same execution_id.
        reverse = tool_execution_attribution(root, "alice", call_key=u_ev["call_key"])
        assert reverse["link_status"] == "linked"
        assert reverse["execution"]["execution_id"] == row["execution_id"]
        assert reverse["execution"]["status"] == row["status"]
    assert launched_count == 5 and synthetic_count == 1

    # B.5: slowest_tool_executions shows tool_name, duration_ms, status, root_execution_id, branch, direct usage.
    slowest = slowest_tool_executions(root, "alice", root_execution_id=root_id, limit=10)
    assert len(slowest) == 4  # fast, slow, flaky_1, flaky_2 (synthetic has empty started_at)
    assert slowest[0]["tool_name"] == "slow"
    assert slowest[0]["duration_ms"] >= 40.0
    assert slowest[0]["root_execution_id"] == root_id
    assert slowest[0]["branch_agent"] == "main"
    assert slowest[0]["tool_count"] == 1
    assert {item["status"] for item in slowest} == {"completed", "failed"}


def test_reused_tool_call_id_across_sessions_turns_and_retries_never_mislinks(root):
    """B.3: identical tool_call_id reused across sessions, turns, and subagent runs never mislinks."""
    t_a1 = _start_integration(root, session_id="sA", iid="int-a1", root_id="main-task-a1")
    e_a1, _ = t_a1.register_tool("callid_same", {"name": "shell", "arguments": {"cmd": "1"}})
    t_a1.tool_result(e_a1["execution_id"], {"ok": True}, status="completed", duration_ms=10)
    _close_integration(t_a1, "a1")

    t_a2 = _start_integration(root, session_id="sA", iid="int-a2", root_id="main-task-a2")
    e_a2, _ = t_a2.register_tool("callid_same", {"name": "shell", "arguments": {"cmd": "2"}})
    t_a2.tool_result(e_a2["execution_id"], {"ok": True}, status="completed", duration_ms=20)
    _close_integration(t_a2, "a2")

    t_b1 = _start_integration(root, session_id="sB", iid="int-b1", root_id="main-task-b1")
    e_b1, _ = t_b1.register_tool("callid_same", {"name": "shell", "arguments": {"cmd": "3"}})
    t_b1.tool_result(e_b1["execution_id"], {"ok": True}, status="failed", duration_ms=30)
    _close_integration(t_b1, "b1")

    eids = [e_a1["execution_id"], e_a2["execution_id"], e_b1["execution_id"]]
    assert len(set(eids)) == 3
    call_keys = set()
    for eid, expected_root, expected_status in (
        (e_a1["execution_id"], "main-task-a1", "completed"),
        (e_a2["execution_id"], "main-task-a2", "completed"),
        (e_b1["execution_id"], "main-task-b1", "failed"),
    ):
        info = tool_execution_attribution(root, "alice", execution_id=eid)
        assert info["link_status"] == "linked"
        assert len(info["usage_events"]) == 1
        ev = info["usage_events"][0]
        assert ev["root_execution_id"] == expected_root
        assert info["execution"]["status"] == expected_status
        call_keys.add(ev["call_key"])
    assert len(call_keys) == 3


def test_one_to_many_multimodal_tool_aggregation_no_double_counting(root):
    """B.4 + B.5: 1 physical execution -> 1 tool event + 3 multimodal request events, zero fan-out."""
    class MainProvider:
        calls = 0

        def create(self, request):
            self.calls += 1
            if self.calls == 1:
                return response(request, "", [call("multimodal", "callid_mm_1")])
            return response(request, "done")

    def multimodal_tool(context, **kwargs):
        meter = MeteredProvider(Provider([OUTPUT, OUTPUT]), root, "alice", context["usage_scope"])
        # 1 failed partial request + 2 succeeded requests under the same physical execution_id.
        req_fail = KemoRequest.create(model="mm-model", input=[])
        meter.write(req_fail, Usage(input_tokens=100, output_tokens=10), "partial")
        meter.create(KemoRequest.create(model="mm-model", input=[]))
        meter.create(KemoRequest.create(model="mm-model", input=[]))
        time.sleep(0.02)
        return {"ok": True}

    events = list(
        run(
            root,
            MainProvider(),
            tools=[definition(root, multimodal_tool, "multimodal")],
        )
    )
    assert events[-1].type == "done", events[-1].error
    root_id = events[-1].metadata["root_execution_id"]

    slowest = slowest_tool_executions(root, "alice", root_execution_id=root_id)
    assert len(slowest) == 1  # Zero 1:N row fan-out!
    row = slowest[0]
    assert row["tool_name"] == "multimodal"
    assert row["root_execution_id"] == root_id
    assert row["tool_count"] == 1
    assert row["direct_request_count"] == 3
    assert row["direct_total_tokens"] == 110 + 3 + 3  # 116 tokens, exact!

    # Bidirectional check returns all 4 usage_events (1 tool + 3 requests) for this execution_id.
    attr = tool_execution_attribution(root, "alice", execution_id=row["execution_id"])
    assert attr["link_status"] == "linked"
    assert len(attr["usage_events"]) == 4
    assert attr["direct_usage"]["tool_count"] == 1
    assert attr["direct_usage"]["request_count"] == 3
    assert attr["direct_usage"]["total_tokens"] == 116

    # Root total equals main requests (2 * 5 = 10) + multimodal requests (116) = 126, no double counting.
    summary = root_execution_report(root, "alice", root_id)
    assert summary["totals"]["total_tokens"] == 126
    assert summary["totals"]["request_count"] == 5
    assert summary["totals"]["tool_count"] == 1

    # Legal one-sided direct untracked multimodal call (no CardStream integration).
    orphan_scope = usage.Scope(tool="multimodal", purpose="tool")
    MeteredProvider(Provider([OUTPUT]), root, "alice", orphan_scope).create(
        KemoRequest.create(model="mm-orphan", input=[])
    )
    with usage.usage_writer(root, "alice", background=True) as bg:
        assert bg.execute("SELECT count(*) FROM usage_events WHERE tool='multimodal' AND execution_id=''").fetchone()[0] == 1


def test_subagent_tool_bidirectional_link_across_private_store(workspace):
    """B.1 + B.2: subagent tool links main usage_events <-> private subagent card_tool_executions."""
    base, config = workspace
    write_plugin(base)
    turn = _start_integration(base, session_id="sub-link", iid="int-sub-link", root_id="main-task-sub-link")
    coord = TaskCoordinator(
        base, "alice", "web", "sub-link", "run-sub",
        {
            "_agent_root_task_id": "main-task-sub-link",
            "_cardstream_integration_id": turn.id,
            "_cardstream_generation": turn.generation,
            "_cardstream_meter_key": turn.store.meter.key,
        },
    )
    runner = AgentRunner(base, "alice", config=config, provider_factory=lambda _: Provider([[child_call()], OUTPUT]))
    scheduler = AgentScheduler.from_runner(runner)
    try:
        task_id = scheduler.submit(
            "general_worker", {"task": "sub-tool"},
            allow_sync=True, source="web", session_id="sub-link",
            ownership=coord.ownership("call-disp"), config=config, timeout=20,
        )
        scheduler.wait(task_id, 20, source="web", session_id="sub-link")
    finally:
        scheduler.close(wait=True, cancel_pending=True)

    with CardStore(base, "alice").db() as db:
        u_tool = db.execute(
            "SELECT * FROM usage_events WHERE root_execution_id='main-task-sub-link' AND kind='tool'"
        ).fetchone()
    assert u_tool is not None
    assert u_tool["execution_id"].startswith("exec_")
    assert u_tool["task_id"] == task_id
    assert u_tool["parent_id"] == "main-task-sub-link"

    # Bidirectional lookup finds the row in subagent private cards.sqlite3!
    attr = tool_execution_attribution(base, "alice", execution_id=u_tool["execution_id"])
    assert attr["link_status"] == "linked"
    assert attr["execution"]["execution_id"] == u_tool["execution_id"]
    assert attr["execution"]["tool_name"] == "write"
    assert attr["execution"]["status"] == "completed"


def test_index_query_plans_and_write_overhead(root):
    """A.6: verify SQLite query plans use idx_usage_root, idx_usage_execution, and PK."""
    turn = _start_integration(root, session_id="plan", iid="int-plan", root_id="main-task-plan")
    exec_row, _ = turn.register_tool("call_1", {"name": "shell", "arguments": {}})
    with turn.store.db(write=True) as db:
        for i in range(50):
            _add_req(db, turn.usage_scope, f"req-{i}", 10, 2)
        plan_root = " ".join(
            row[3] for row in db.execute(
                "EXPLAIN QUERY PLAN SELECT * FROM usage_events WHERE root_execution_id=?",
                ("main-task-plan",),
            )
        )
        plan_exec = " ".join(
            row[3] for row in db.execute(
                "EXPLAIN QUERY PLAN SELECT * FROM usage_events WHERE execution_id=?",
                (exec_row["execution_id"],),
            )
        )
        plan_cte = " ".join(
            row[3] for row in db.execute(
                "EXPLAIN QUERY PLAN SELECT t.execution_id FROM card_tool_executions t WHERE t.execution_id=?",
                (exec_row["execution_id"],),
            )
        )
    assert "idx_usage_root" in plan_root
    assert "idx_usage_execution" in plan_exec
    assert "SEARCH" in plan_cte and "SCAN" not in plan_cte
