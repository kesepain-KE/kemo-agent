"""Internal plan ownership. All mutations use the caller's plan write transaction."""
from __future__ import annotations

import json
import os
import sqlite3
from typing import TYPE_CHECKING, Any
from uuid import uuid4

from run.infra import process_identity_matches, process_snapshot
from run.tasks.errors import PlanError, PlanNotFoundError
from run.tasks.execution_support import _next_step

if TYPE_CHECKING:
    from run.tasks.store import PlanStore


class ExecutionBusy(PlanError):
    code = "execution_busy"

    def __init__(self):
        super().__init__("execution_busy：原计划执行器尚未退出，不能重新领取或恢复")


class StaleExecution(PlanError):
    pass


def new_owner(mode: str, run_id: str = "") -> dict[str, Any]:
    pid = os.getpid()
    return dict(executor_id=uuid4().hex, pid=pid,
                process_started_at=process_snapshot(pid).get("process_started_at", ""),
                mode=mode, run_id=run_id, step_id="", phase="executing")


def owner_dead(owner):
    try:
        if not owner.get("process_started_at"):
            return False
        observed = process_snapshot(owner["pid"])
        return process_identity_matches(
            observed, process_started_at=owner["process_started_at"]
        ) is False
    except (KeyError, OSError, ValueError, TypeError):
        return False


class ExecutionSlot:
    """Scoped to one BEGIN IMMEDIATE; never included in a plan or its revisions."""

    def __init__(self, db: sqlite3.Connection, plan_id: str):
        self.db = db
        self.key = "execution:" + plan_id
        row = db.execute("SELECT value FROM task_plan_meta WHERE key=?", (self.key,)).fetchone()
        try:
            self.owner = json.loads(row[0]) if row else None
        except ValueError as exc:
            raise PlanError("计划执行租约损坏") from exc
        if row and (not isinstance(self.owner, dict) or not self.owner.get("executor_id")):
            raise PlanError("计划执行租约损坏")

    def require_idle(self):
        if self.owner is not None:
            raise ExecutionBusy()

    def require_owner(self, executor_id):
        if not self.owner or self.owner["executor_id"] != executor_id:
            raise StaleExecution("计划执行归属已变化")

    def claim(self, plan, owner):
        self.require_idle()
        self.owner = dict(owner, original_status=plan["status"],
                          original_deadline=plan.get("approval_deadline"))
        if owner["mode"] == "agent_managed":
            self.owner["step_id"] = (_next_step(plan) or {}).get("step_id", "")
        self.db.execute("INSERT INTO task_plan_meta(key,value) VALUES(?,?)",
                        (self.key, json.dumps(self.owner)))

    def change(self, **fields):
        if not self.owner:
            raise StaleExecution("计划没有执行租约")
        self.owner.update(fields)
        self.db.execute("UPDATE task_plan_meta SET value=? WHERE key=?",
                        (json.dumps(self.owner), self.key))

    def release(self):
        self.db.execute("DELETE FROM task_plan_meta WHERE key=?", (self.key,))
        self.owner = None

    def consume(self, execution_id):
        return self.db.execute(
            "INSERT OR IGNORE INTO task_plan_meta(key,value) VALUES(?,?)",
            ("completion:" + execution_id, self.key),
        ).rowcount == 1


def reset_step(step):
    step.update(status="pending", result=None, error=None, started_at="", finished_at="")


def settle(plan, owner, *, deferred=False):
    """Only reset our actual in-flight step; a manual completion wins."""
    if plan["status"] in {"completed", "cancelled", "failed"}:
        return plan
    active = owner["step_id"]
    web = owner["mode"] == "agent_managed"
    target = next((s for s in plan["steps"] if s["step_id"] == active), None)
    if target and target["status"] == "running":
        reset_step(target)
    elif not web and active:
        return plan
    if plan["status"] == "running":
        if all(s["status"] in {"completed", "skipped"} for s in plan["steps"]):
            plan["status"] = "completed"
        else:
            plan["status"] = "approved" if deferred else "paused"
    return plan


def dependencies_live(store, plan, owner):
    """An exited coordinator is not proof of tool, child or required Shell exit."""
    from run.agents import FINAL_TASK_STATUSES, TaskLedger, refresh_closed_execution
    from run.cards import CardStore, IntegrationStore
    from run.tools import ShellInbox, required_shell_state

    source, session = plan["source"], plan["session_id"]
    integration = owner.get("integration_id")
    if integration:
        with CardStore(store.root, store.user).inspect() as db:
            if db:
                row = db.execute("SELECT * FROM card_integrations WHERE integration_id=?",
                                 (integration,)).fetchone()
                if row and (IntegrationStore._decision_resumable(db, row) or db.execute(
                    "SELECT 1 FROM card_tool_executions WHERE integration_id=? AND execution_live=1 LIMIT 1",
                    (integration,),
                ).fetchone()):
                    return True
    ledger = TaskLedger(store.root, store.user)
    if not ledger.path.exists():
        return False
    # Admission fences the entire session. Retirement only follows this Run:
    # another writer can already have started after the last step was saved.
    with ledger.db(read_only=True) as db:
        roots = db.execute(
            "SELECT * FROM agent_tasks WHERE parent='' AND source=? AND session=? "
            "AND json_extract(record,'$.run_id')=?", (source, session, owner["run_id"]),
        ).fetchall()
    for row in roots:
        parent = ledger.decode(row)
        binding = parent.get("cardstream_integration_id")
        if integration and binding and binding != integration:
            continue
        if parent.get("response_closed") and parent.get("execution_live"):
            current = refresh_closed_execution(ledger, parent)
            if current and current.get("execution_live"):
                return True
            continue
        # An interrupted coordinator may never have sealed its root.
        children, _ = ledger.records(source, session, parent=parent["id"], limit=-1, include_events=False)
        if any(c.get("execution_live") or c["status"] not in FINAL_TASK_STATUSES for c in children):
            return True
        inbox = ShellInbox(store.root, store.user, source, session, root_task_id=parent["id"])
        if any(required_shell_state(job) for job in inbox.required_records(
                owned_task_ids={c["id"] for c in children})):
            return True
    return False


def finish_execution(store: PlanStore, plan_id: str, executor_id: str, *, deferred=False,
                     startup_failed=False, waiting: str = "") -> None:
    owner = store.execution_owner(plan_id)
    if not owner or owner["executor_id"] != executor_id:
        return
    try:
        plan = store.read(plan_id)
        draining = bool(waiting) or (
            not startup_failed and not deferred and dependencies_live(store, plan, owner)
        )

        def finish(current, slot):
            if startup_failed:
                if current["status"] == "running":
                    current["status"] = owner["original_status"]
            else:
                settle(current, slot.owner, deferred=deferred)
            if draining:
                slot.change(phase=waiting or "draining")
            else:
                slot.release()

        deadline = owner.get("original_deadline") if startup_failed else None
        store.update(plan_id, executor_id=executor_id, transition=finish,
                     approval_deadline=deadline if plan["status"] == "running" else None,
                     skip_unchanged=True, note="执行器退出收束")
    except (StaleExecution, PlanNotFoundError):
        return


def retire_drained(store: PlanStore, plan_id: str, *, scope: tuple[str, str] | None = None) -> None:
    owner = store.execution_owner(plan_id)
    if not owner or owner["phase"] != "draining":
        return
    plan = store.read(plan_id)
    if scope and scope != (plan["source"], plan["session_id"]):
        return
    if not dependencies_live(store, plan, owner):
        try:
            store.update(plan_id, executor_id=owner["executor_id"],
                         transition=lambda p, slot: slot.release(), skip_unchanged=True)
        except StaleExecution:
            pass
