"""Plan ownership and admission regressions. No real providers or user stores."""
import json
import sqlite3
import threading
from concurrent.futures import Future, ThreadPoolExecutor
from typing import Any
from unittest.mock import Mock

import pytest

from events import RunEvent, error_event
from plugins.task_plan.tool import run
from run.agents import SessionExecutionBusyError
from run.cards import CardStore, IntegrationStore
from run.conversation import session_lock
from run.retry.tool_dedup import AttemptToolDedup
from run.tasks import (PlanStore, TaskPlanScheduler, execute_plan, normalize_plan,
                       pause_plan, resume_plan, select_prompt_plans)
from web.errors import ConflictError
from web.service import WebRunService


WRITE = {"action": "write", "path": "contract.md", "content": "契约"}


@pytest.fixture
def store(tmp_path):
    (tmp_path / "config").mkdir()
    (tmp_path / "config/global_config.yaml").write_text('{"tools":{"enabled":false}}')
    (tmp_path / "users/alice").mkdir(parents=True)
    (tmp_path / "users/alice/user_config.yaml").write_text("{}")
    return PlanStore(tmp_path, "alice")


def make(store, session="same", status="approved", tool=False):
    return store.create(normalize_plan(
        user=store.user, source="web", session_id=session, status=status,
        title="计划", description="测试", steps=[
            {"step_id": f"step_{i}", "title": str(i), "description": "写入",
             "depends_on": [] if i == 1 else ["step_1"],
             "tool_name": "file" if tool else None, "tool_arguments": WRITE if tool else {}}
            for i in (1, 2)]
    ))["plan_id"]


def context(store):
    return dict(root=str(store.root), user="alice", source="web", session_id="same",
                integration_id="integration_a", run_id="run_test_a")


def lease(store, pid) -> Any:
    with store._connection() as db:
        row = db.execute("SELECT value FROM task_plan_meta WHERE key=?", ("execution:" + pid,)).fetchone()
        return json.loads(row[0]) if row else None


def done(request, **kwargs):
    yield RunEvent(type="done", metadata={"status": "completed"})


def execute(store, pid, source=done):
    return execute_plan(root=store.root, user=store.user, plan_id=pid, config={"tools": {"enabled": False}},
                        agent_event_source=source)


def test_writer_deferred_then_released(store):
    pid = make(store)
    before = store.read(pid)
    source = Mock(side_effect=done)
    scheduler = TaskPlanScheduler(store.root, event_source=source)
    with ThreadPoolExecutor(1) as pool, session_lock(store.root, "alice", "web", "same"):
        result = pool.submit(scheduler.scan_once).result(3)
        assert result is not None
        assert result["terminal"]["reason"] == "session_busy"
        assert result["terminal"]["status"] == "deferred"
        assert store.read(pid) == before and not lease(store, pid)
        source.assert_not_called()
    assert (scheduler.scan_once() or {})["status"] == "completed"
    assert source.call_count == 2


def test_fence_and_unexpected_error(store, monkeypatch):
    pid = make(store)
    before = store.read(pid)
    fence = Mock(side_effect=SessionExecutionBusyError("children"))
    monkeypatch.setattr("run.agents.ensure_session_execution_available", fence)
    assert list(execute(store, pid))[-1].metadata["status"] == "deferred"
    assert store.read(pid) == before
    fence.side_effect = sqlite3.OperationalError("ledger unavailable")
    with pytest.raises(sqlite3.OperationalError):
        list(execute(store, pid))
    assert store.read(pid) == before


def test_writer_checked_again_between_steps(store, monkeypatch):
    pid = make(store)
    fence = Mock(side_effect=[None, SessionExecutionBusyError("required shell")])
    monkeypatch.setattr("run.agents.ensure_session_execution_available", fence)
    assert list(execute(store, pid))[-1].metadata["status"] == "deferred"
    assert store.read(pid)["status"] == "approved"
    assert [s["status"] for s in store.read(pid)["steps"]] == ["completed", "pending"]
    assert not lease(store, pid)


@pytest.mark.parametrize("user", ["alice", "bob"])
def test_busy_queue_head_does_not_starve_other_plans(store, user):
    first = make(store)
    second = make(PlanStore(store.root, user), session="other")
    scheduler = TaskPlanScheduler(store.root, event_source=done)
    with ThreadPoolExecutor(1) as pool, session_lock(store.root, "alice", "web", "same"):
        assert (pool.submit(scheduler.scan_once).result(3) or {})["plan_id"] == second
    assert store.read(first)["status"] == "approved"


def test_deferred_cycle_waits(store, monkeypatch):
    make(store)
    scheduler = TaskPlanScheduler(store.root, event_source=done)
    monkeypatch.setattr("run.agents.ensure_session_execution_available",
                        Mock(side_effect=SessionExecutionBusyError("busy")))
    wait = Mock(side_effect=lambda t: scheduler._stop_event.set())
    monkeypatch.setattr(scheduler._wake_event, "wait", wait)
    with ThreadPoolExecutor(1) as pool:
        worker = pool.submit(scheduler._run_loop)
        try:
            worker.result(timeout=2)
        finally:
            scheduler._stop_event.set()
    wait.assert_called_once()


@pytest.mark.parametrize("started", [False, True])
def test_request_busy_after_claim(store, started):
    pid = make(store)

    def source(request):
        if started:
            yield RunEvent(type="tool_call_start", tool_name="file")
        event = error_event(SessionExecutionBusyError("busy"), phase="request")
        event.metadata.update(status="busy", committed=False)
        yield event

    last = list(execute(store, pid, source))[-1]
    plan = store.read(pid)
    assert not lease(store, pid)
    if started:
        assert plan["steps"][0]["status"] == "failed"
    else:
        assert (last.metadata["status"], last.metadata["reason"]) == ("deferred", "session_busy")
        assert plan["status"] == "approved" and plan["steps"][0]["status"] == "pending"
        assert plan["steps"][0]["error"] is None


@pytest.mark.parametrize("close", [True, False])
def test_manual_completion_wins(store, close):
    pid = make(store)

    def failure(request):
        yield RunEvent(type="text_delta", content="在途")
        yield error_event(RuntimeError("late"))

    events = execute(store, pid, failure)
    assert next(events).type == "tool_call_start"
    assert next(events).type == "text_delta"
    assert run(action="step_done", plan_id=pid, step_id="step_1", result="manual",
               context=context(store))["ok"]
    before = store.read(pid)
    if close:
        events.close()
    else:
        list(events)
    assert store.read(pid) == before
    assert before["status"] == "running" and before["steps"][0]["result"] == "manual"
    assert lease(store, pid) is None
    assert resume_plan(store.root, "alice", pid)["status"] == "approved"


def test_pause_resume_dedup_and_revision(store):
    pid = make(store)
    seen = AttemptToolDedup()
    tracker = Mock(count=0, signature="")
    tracker.is_blocked.return_value = False
    before = None
    for action in ("resume", "pause", "resume", "pause", "resume"):
        args = {"action": action, "plan_id": pid}
        for iteration in range(2):
            assert seen.check("task_plan", args, tracker) is None
            value = run(**args, context=context(store))
            assert value["ok"]
            seen.remember("task_plan", args, value, 1)
            if iteration == 0:
                before = store.read(pid), store.list_revisions(pid)
            else:
                assert before == (store.read(pid), store.list_revisions(pid))
    assert store.read(pid)["status"] == "approved"


def test_paused_projection(store):
    make(store, status="paused")
    text = select_prompt_plans(store.root, "alice", max_chars=4000).text
    assert "status: paused" in text and "status: active" not in text


def receipt(store, session="same", args=None, status="completed", live=False):
    card = IntegrationStore(CardStore(store.root, "alice"), "web", session, "integration_a")
    card.start()
    execution, _ = card.register_tool("write1", {"name": "file", "arguments": args or WRITE})
    card.tool_result(execution["execution_id"], {"ok": True, "result": {"written": True}},
                     status=status, duration_ms=2, execution_live=live)
    return card


def test_exact_receipt_only_once(store):
    pid = make(store, status="paused", tool=True)
    receipt(store)
    ctx = context(store)
    out = run(action="step_done", plan_id=pid, context=ctx, step_id="step_1", result="真实回执")
    assert out["ok"] and out["plan_status"] == "paused" and out["next_step"] is None
    before = store.read(pid)
    assert run(action="step_done", plan_id=pid, context=ctx, step_id="step_1")["ok"]
    assert run(action="step_done", plan_id=pid, context=ctx,
               step_id="step_2")["error_code"] == "step_completion_evidence_required"
    assert store.read(pid) == before


@pytest.mark.parametrize("case", ["missing", "other", "cross", "dependency", "failed", "live", "duplicate"])
def test_invalid_receipts(store, case):
    pid = make(store, status="paused", tool=True)
    if case != "missing":
        receipt(store, "other" if case == "cross" else "same",
                {**WRITE, "content": "other"} if case == "other" else WRITE,
                "failed" if case == "failed" else "duplicate_blocked" if case == "duplicate" else "completed",
                case == "live")
    before = store.read(pid)
    out = run(action="step_done", plan_id=pid, step_id="step_2" if case == "dependency" else "step_1",
              context=context(store), result="自述")
    assert not out["ok"] and out["error_code"] == "step_completion_evidence_required"
    assert store.read(pid) == before


def test_web_pause_is_not_exit(store, monkeypatch):
    pid = make(store)
    entered, release, finished = threading.Event(), threading.Event(), threading.Event()

    def source(request, **kwargs):
        entered.set()
        assert release.wait(5)
        yield from done(request)

    service = WebRunService(store.root, event_source=source)
    original_finish = PlanStore.finish_execution

    def finish(*args, **kwargs):
        original_finish(*args, **kwargs)
        finished.set()

    monkeypatch.setattr(PlanStore, "finish_execution", finish)
    stream = service.stream_plan("alice", "same", pid, run_id="run_test_a", cancel_event=threading.Event())
    try:
        assert entered.wait(2)
        stream.close()
        assert lease(store, pid)["mode"] == "agent_managed"
        assert TaskPlanScheduler(store.root, event_source=done).scan_once() is None
        pause_plan(store.root, "alice", pid)
        before = store.read(pid)
        out = run(action="resume", plan_id=pid, context=context(store))
        assert not out["ok"] and out["error_code"] == "execution_busy"
        with pytest.raises(ConflictError, match="execution_busy"):
            service.stream_plan("alice", "same", pid, cancel_event=threading.Event())
        for rid, sid in [("run_test_b", "step_1"), ("run_test_a", "step_2")]:
            ctx = dict(context(store), task_plan_id=pid, task_plan_mode="agent_managed", run_id=rid,
                       integration_id=lease(store, pid)["integration_id"])
            assert not run(action="step_done", plan_id=pid, step_id=sid, context=ctx)["ok"]
        assert store.read(pid) == before
    finally:
        release.set()
        assert finished.wait(3)
    assert not lease(store, pid)


def test_web_failed_start_restores_original(store, monkeypatch):
    pid = make(store, status="pending")
    store.arm_approval_timeout(pid, 1, threading.Event())
    before = store.read(pid)
    service = WebRunService(store.root, event_source=done)
    monkeypatch.setattr(threading.Thread, "start", Mock(side_effect=RuntimeError("not started")))
    with pytest.raises(RuntimeError, match="not started"):
        service.stream_plan("alice", "same", pid, cancel_event=threading.Event())
    assert not lease(store, pid)
    assert store.read(pid)["status"] == "pending"
    assert store.read(pid)["approval_deadline"] == before["approval_deadline"]


def test_expired_plan_busy_is_untouched(store):
    pid = make(store, status="pending")
    before = store.update(pid, lambda p: p, approval_deadline=1, skip_unchanged=True)
    assert before["approval_deadline"] == 1
    scheduler = TaskPlanScheduler(store.root, event_source=done)
    with ThreadPoolExecutor(1) as pool, session_lock(store.root, "alice", "web", "same"):
        assert (pool.submit(scheduler.scan_once).result(3) or {})["terminal"]["status"] == "deferred"
    assert store.read(pid) == before and not lease(store, pid)
    assert (scheduler.scan_once() or {})["status"] == "completed"


@pytest.mark.parametrize("status", ["completed", "failed"])
def test_cancel_terminal_plan_preserves_completed_result(store, status):
    from run.tasks import cancel_plan

    pid = make(store)

    def finish(plan):
        plan["status"] = status
        plan["steps"][0].update(status="completed", result={"written": True})
        plan["steps"][1]["status"] = status
        return plan

    before = store.update(pid, finish)
    cancelled = cancel_plan(store.root, store.user, pid)
    assert cancelled["status"] == "cancelled"
    assert store.read(pid)["steps"] == before["steps"]


def test_cancel_between_steps_and_manual_terminal(store):
    from run.tasks import cancel_plan

    pid = make(store)
    events = execute(store, pid)
    assert next(events).type == "tool_call_start"
    assert next(events).type == "tool_call_result"
    events.close()
    assert store.read(pid)["status"] == "paused"
    assert store.read(pid)["steps"][0]["status"] == "completed"
    resume_plan(store.root, "alice", pid)
    events = execute(store, pid)
    assert next(events).metadata["step_id"] == "step_2"
    cancelled = cancel_plan(store.root, "alice", pid)
    events.close()
    assert store.read(pid) == cancelled and cancelled["steps"][1]["status"] == "cancelled"
    assert lease(store, pid) is None


def test_concurrent_execution_and_web_claim(store):
    pid = make(store)
    gate = threading.Barrier(3)
    entered, release = threading.Event(), threading.Event()
    started = []

    def source(request, **kwargs):
        started.append(request["_task_plan_step_id"])
        entered.set()
        assert release.wait(5)
        yield from done(request)

    def race():
        gate.wait(3)
        return list(execute(store, pid, source))

    with ThreadPoolExecutor(2) as pool:
        futures = [pool.submit(race) for _ in range(2)]
        gate.wait(3)
        try:
            assert entered.wait(3)
            owner = lease(store, pid)
            assert owner["mode"] == "executor_managed" and owner["step_id"] == "step_1"
            before = store.read(pid)
            assert resume_plan(store.root, "alice", pid) == before
            assert store.recover_interrupted() == []
            assert not any(k in before for k in ("executor_id", "owner", "lease"))
            assert owner["executor_id"] not in json.dumps(store.get_revision(pid, before["revision"]))
            pause_plan(store.root, "alice", pid)
            with pytest.raises(ConflictError, match="execution_busy"):
                WebRunService(store.root, event_source=source).stream_plan(
                    "alice", "same", pid, cancel_event=threading.Event())
        finally:
            release.set()
        for future in futures:
            future.result(3)
    assert started == ["step_1"]
    assert not lease(store, pid)
    assert store.read(pid)["status"] == "paused"
    assert resume_plan(store.root, "alice", pid)["status"] == "approved"


@pytest.mark.parametrize("identity,recovered", [
    ({"exists": True, "process_started_at": "original"}, False),
    ({"exists": True, "query_status": "access_denied"}, False),
    ({"exists": False, "query_status": "not_found"}, True),
    ({"exists": True, "process_started_at": "new-process"}, True),
])
def test_recovery_requires_confirmed_owner_loss(store, monkeypatch, identity, recovered):
    from run.tasks.execution_lease import new_owner

    pid = make(store)
    owner = new_owner("agent_managed", "run_test_a")
    owner["process_started_at"] = "original"

    def claim(p, slot):
        slot.claim(p, owner)
        p["status"] = "running"

    store.update(pid, transition=claim)
    monkeypatch.setattr("run.tasks.execution_lease.process_snapshot", lambda _: identity)
    assert store.recover_interrupted() == ([pid] if recovered else [])
    assert (lease(store, pid) is None) is recovered
    assert store.read(pid)["status"] == ("paused" if recovered else "running")
    assert store.recover_interrupted() == []


def test_late_owner_result_and_release_cannot_replace_successor(store, monkeypatch):
    pid = make(store)
    def in_flight(request):
        yield RunEvent(type="text_delta", content="在途")
        yield from done(request)

    events = execute(store, pid, in_flight)
    next(events)
    next(events)
    first = lease(store, pid)
    with monkeypatch.context() as patch:
        patch.setattr("run.tasks.store.owner_dead", lambda _: True)
        assert store.recover_interrupted() == [pid]
    assert store.read(pid)["steps"][0]["status"] == "pending"
    resume_plan(store.root, "alice", pid)
    successor = execute(store, pid)
    next(successor)
    try:
        second, before = lease(store, pid), store.read(pid)
        assert first["executor_id"] != second["executor_id"]
        list(events)
        store.finish_execution(pid, first["executor_id"])
        assert lease(store, pid) == second and store.read(pid) == before
    finally:
        successor.close()


def test_paused_claim_blocks_rollback_delete_and_reactivate(store):
    from run.tasks.execution_lease import ExecutionBusy
    from run.tasks.mutations import revise_remaining_steps

    pid = make(store)
    events = execute(store, pid)
    next(events)
    try:
        before = pause_plan(store.root, "alice", pid)
        with pytest.raises(ExecutionBusy):
            store.delete(pid)
        with pytest.raises(ExecutionBusy):
            store.rollback(pid, 1, expected_revision=before["revision"])
        with pytest.raises(ExecutionBusy):
            revise_remaining_steps(store, pid, expected_revision=before["revision"],
                                   steps=[{"step_id": "step_2", "position": 1, "depends_on": ["step_1"]}])
        assert store.read(pid) == before
    finally:
        events.close()


def test_orphan_recovery_waits_for_live_tool(store, monkeypatch):
    from run.tasks.execution_lease import new_owner

    pid = make(store)
    card = receipt(store, live=True)
    owner = dict(new_owner("agent_managed", "run_test_a"), integration_id=card.id)

    def claim(p, slot):
        slot.claim(p, owner)
        p["status"] = "running"

    store.update(pid, transition=claim)
    monkeypatch.setattr("run.tasks.store.owner_dead", lambda _: True)
    assert not store.recover_interrupted()
    assert lease(store, pid)
    card.tool_result(card.live_executions()[0]["id"], {"ok": True}, status="completed", duration_ms=3)
    assert store.recover_interrupted() == [pid]


def test_real_process_reads_card_evidence_and_lease(store):
    from pathlib import Path
    from run.tools import discover_tools, execute_tool

    tool = discover_tools(Path(__file__).resolve().parents[2], "alice").get("task_plan")
    assert tool.execution_mode == "process"
    pid = make(store, status="paused", tool=True)
    receipt(store)
    result = execute_tool(tool, {"action": "step_done", "plan_id": pid, "step_id": "step_1"},
                          context=context(store), timeout=10)
    assert result["ok"] and result["plan_status"] == "paused"
    resume_plan(store.root, "alice", pid)
    events = execute(store, pid)
    next(events)
    try:
        before = pause_plan(store.root, "alice", pid)
        result = execute_tool(tool, {"action": "resume", "plan_id": pid}, context=context(store), timeout=10)
        assert not result["ok"] and result["error_code"] == "execution_busy"
        assert store.read(pid) == before
    finally:
        events.close()


@pytest.mark.parametrize("name,action", [
    ("task_plan", "approve"), ("task_plan", "step_done"), ("task_plan", "retry_step"),
    ("task_plan", "edit"), ("external_message", "send"), ("network", "post"),
    ("file", "write"), ("shell", "run"),
])
def test_protected_calls_still_block(name, action):
    seen = AttemptToolDedup()
    tracker = Mock(count=0, signature="")
    tracker.is_blocked.return_value = False
    args = {"action": action}
    assert seen.check(name, args, tracker) is None
    seen.remember(name, args, {"ok": True}, 1)
    blocked = seen.check(name, args, tracker)
    assert blocked is not None
    assert blocked[1] == "duplicate_blocked"


@pytest.mark.parametrize("action", ["step_done", "step_fail"])
def test_executor_managed_mode_cannot_use_receipts(store, action):
    pid = make(store, status="paused", tool=True)
    receipt(store)
    before = store.read(pid)
    result = run(action=action, plan_id=pid, step_id="step_1", error="不允许",
                 context=dict(context(store), task_plan_mode="executor_managed"))
    assert not result["ok"] and "框架执行器" in result["error"]
    assert store.read(pid) == before


def test_live_timeout_blocks_resume_until_completion(store, monkeypatch):
    from run.tools import ToolTimeoutError

    pid = make(store, tool=True)
    outstanding = Future()
    timeout = ToolTimeoutError("timeout", still_running=True, completion_future=outstanding)
    monkeypatch.setattr("run.tasks.plan_execution.execute_tool", Mock(side_effect=timeout))
    events = execute_plan(root=store.root, user="alice", plan_id=pid,
                          config={"tools": {"enabled": True}}, tool_registry=Mock())
    assert list(events)[-1].metadata["status"] == "paused"
    assert lease(store, pid)["phase"] == "waiting_tool"
    assert run(action="resume", plan_id=pid, context=context(store))["error_code"] == "execution_busy"
    outstanding.set_result(None)
    assert lease(store, pid) is None
    assert store.read(pid)["steps"][0]["status"] == "failed"


def test_terminal_cancelled_does_not_mark_step_failed(store):
    pid = make(store)

    def source(request):
        yield RunEvent(type="done", metadata={"status": "cancelled", "committed": False})

    list(execute(store, pid, source))
    assert not lease(store, pid)
    assert store.read(pid)["status"] == "paused"
    assert store.read(pid)["steps"][0]["status"] == "pending"


def test_matching_decision_only_transfers_a_confirmed_lost_owner(store, monkeypatch):
    from run.tasks.execution_lease import StaleExecution, new_owner
    from web.services.decisions import _resume_plan_owner

    pid = make(store)
    owner = dict(new_owner("agent_managed", "run_test_a"), integration_id="integration_a")

    def claim(plan, slot):
        slot.claim(plan, owner)
        plan["status"] = "running"

    store.update(pid, transition=claim)
    request = dict(context(store), _task_plan_id=pid, _task_plan_mode="agent_managed",
                   _resume_decision_integration="integration_a")
    with pytest.raises(StaleExecution):
        _resume_plan_owner(store.root, request)
    monkeypatch.setattr("web.services.decisions.owner_dead", lambda _: True)
    with pytest.raises(StaleExecution):
        _resume_plan_owner(store.root, dict(request, run_id="different"))
    finish = _resume_plan_owner(store.root, request)
    new = lease(store, pid)
    assert new["executor_id"] != owner["executor_id"]
    store.finish_execution(pid, owner["executor_id"])
    assert lease(store, pid) == new
    finish()
    assert store.read(pid)["status"] == "paused" and not lease(store, pid)


def test_paused_running_last_step_and_ambiguous_evidence(store):
    pid = make(store, status="paused", tool=True)

    def setup(plan):
        plan["steps"][0]["status"] = "completed"
        plan["steps"][1]["status"] = "running"
        return plan

    store.update(pid, setup)
    card = receipt(store)
    ctx = context(store)
    assert run(action="step_done", plan_id=pid, step_id="step_2", context=ctx)["plan_status"] == "completed"
    assert run(action="step_done", plan_id=pid, step_id="step_2", context=ctx)["ok"]

    another = make(store, status="paused", tool=True)
    execution, _ = card.register_tool("write2", {"name": "file", "arguments": WRITE})
    card.tool_result(execution["execution_id"], {"ok": True}, status="completed", duration_ms=1)
    assert run(action="step_done", plan_id=another, step_id="step_1",
               context=context(store))["error_code"] == "step_completion_evidence_required"


def test_real_ledger_fence_blocks_recovery_until_children_exit(store, monkeypatch):
    from run.agents.task_ledger import TaskLedger

    pid = make(store)
    events = execute(store, pid)
    next(events)
    try:
        ledger = TaskLedger(store.root, "alice")
        owner = lease(store, pid)
        ledger.create_root("parent", "web", "same", owner["run_id"], "attempt", "plan")
        with ledger.db(write=True) as db:
            ledger.put(db, dict(id="child", root_task_id="parent", source="web", session_id="same",
                                status="running", execution_live=True, updated_at="now", created_at="now"))
        ledger.update("parent", status="partial", response_closed=True, execution_live=True)
        monkeypatch.setattr("run.tasks.store.owner_dead", lambda _: True)
        assert store.recover_interrupted() == []
        assert lease(store, pid) == owner
        ledger.update("child", status="completed", execution_live=False)
        assert store.recover_interrupted() == [pid]
    finally:
        events.close()


@pytest.mark.parametrize("identity", ["run_id", "context_window"])
def test_closed_failed_integration_receipt_only_once(store, identity):
    pid = make(store, status="paused", tool=True)
    card = receipt(store)
    if identity == "context_window":
        card.request_started(context_window={"context_policy": {"run_id": "run_test_a"}})
        card.request_finished()
    card.finish("failed", metadata={"run_id": "run_test_a"} if identity == "run_id" else {})
    with card.store.db() as db:
        assert tuple(db.execute("SELECT status,response_closed FROM card_integrations").fetchone()) == ("failed", 1)
    ctx = context(store)
    out = run(action="step_done", plan_id=pid, context=ctx, step_id="step_1")
    assert out["ok"] and out["plan_status"] == "paused"
    before = store.read(pid)
    assert before["steps"][0]["status"] == "completed"
    assert run(action="step_done", plan_id=pid, context=ctx,
               step_id="step_2")["error_code"] == "step_completion_evidence_required"
    assert store.read(pid) == before


@pytest.mark.parametrize("case", ["live", "different", "wrong_run", "unknown_run", "failed", "duplicate", "not_executed"])
def test_closed_integration_rejects_unproven_receipt(store, case):
    pid = make(store, status="paused", tool=True)
    status = {"failed": "failed", "duplicate": "duplicate_blocked", "not_executed": "not_executed"}
    card = receipt(store, args={**WRITE, "content": "契约 "} if case == "different" else WRITE,
                   status=status.get(case, "completed"), live=case == "live")
    if case == "wrong_run":
        card.request_started(context_window={"context_policy": {"run_id": "run_other"}})
        card.request_finished()
    card.finish("failed", metadata={} if case in {"wrong_run", "unknown_run"} else {"run_id": "run_test_a"})
    before = store.read(pid)
    out = run(action="step_done", plan_id=pid, step_id="step_1", context=context(store))
    assert out["error_code"] == "step_completion_evidence_required"
    assert store.read(pid) == before


@pytest.mark.parametrize("same_run_id", [False, True])
def test_completed_lease_ignores_other_run_in_same_session(store, same_run_id):
    from run.agents import ensure_session_execution_available
    from run.agents.task_ledger import TaskLedger

    pid = make(store)
    events = execute(store, pid)
    for event in events:
        if event.type == "tool_call_result" and event.tool_call_id == "step_2":
            break
    assert store.read(pid)["status"] == "completed"
    ledger = TaskLedger(store.root, "alice")
    ledger.create_root("own", "web", "same", lease(store, pid)["run_id"], "attempt", "plan")
    ledger.update("own", status="completed", response_closed=True, execution_live=False)
    run_id = lease(store, pid)["run_id"] if same_run_id else "run_other"
    ledger.create_root("other", "web", "same", run_id, "attempt", "foreground")
    ledger.update("other", cardstream_integration_id="integration_other")
    with ledger.db(write=True) as db:
        ledger.put(db, dict(id="other_child", root_task_id="other", source="web", session_id="same",
                            status="running", execution_live=True, updated_at="now", created_at="now"))
    ledger.update("other", status="partial", response_closed=True, execution_live=True)
    events.close()
    assert lease(store, pid) is None
    unrelated = ledger.peek("other_child", "web", "same")
    assert unrelated and unrelated["execution_live"] and not unrelated.get("reconcile_unverified")
    with pytest.raises(SessionExecutionBusyError):
        ensure_session_execution_available(store.root, "alice", "web", "same")


def test_draining_waits_for_owned_child_required_shell_only(store):
    from run.agents.task_ledger import TaskLedger
    from run.tools.background_job_files import JOB_SCHEMA_VERSION

    pid = make(store)
    events = execute(store, pid)
    next(events)
    ledger = TaskLedger(store.root, "alice")
    ledger.create_root("own", "web", "same", lease(store, pid)["run_id"], "attempt", "plan")
    with ledger.db(write=True) as db:
        ledger.put(db, dict(id="child", root_task_id="own", source="web", session_id="same",
                            status="completed", execution_live=False, updated_at="now", created_at="now"))
    ledger.update("own", status="partial", response_closed=True, execution_live=True)
    jobs = ledger.path.parent / "background_jobs"
    jobs.mkdir(exist_ok=True)

    def job(suffix, owner, status):
        job_id = "job_" + suffix * 32
        record = dict(schema_version=JOB_SCHEMA_VERSION, job_id=job_id, user="alice", source="web",
                      session_id="same", notification_enabled=True, completion_mode="required",
                      owner_task_id=owner, status=status)
        (jobs / f"{job_id}.json").write_text(json.dumps(record), encoding="utf-8")

    job("a", "child", "running")
    job("b", "unrelated", "running")
    events.close()
    assert lease(store, pid)["phase"] == "draining"
    store.retire_drained(pid)
    assert lease(store, pid)
    job("a", "child", "completed")
    store.retire_drained(pid)
    assert lease(store, pid) is None
