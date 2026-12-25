"""与条目无关的任务计划执行核心。

从磁盘读取最新的计划，根据选择下一个可运行的步骤
依赖项，通过现有的 ToolRunner 执行它，并持久化
状态以原子方式改变。  磁盘是唯一的事实来源——不
内存状态与之竞争。"""

from __future__ import annotations

import threading
from pathlib import Path
from typing import Any, Callable, Iterator

from events import RunEvent
from provider.factory import create_provider
from run.tasks.store import (
    PlanError,  # noqa: F401 - compatibility re-export
    PlanNotFoundError,  # noqa: F401 - compatibility re-export
    PlanStore,
    PlanValidationError,  # noqa: F401 - compatibility re-export
)
from run.tools import (
    ToolRegistry,
)
from run.tasks.execution_support import (
    PlanExecutionError,
)
from run.tasks.execution_lease import ExecutionBusy, reset_step
from run.tasks.mutations import skip_plan_step
from run.tasks.plan_execution import execute_plan as _execute_plan_impl


def execute_plan(
    *,
    root: Path,
    user: str,
    plan_id: str,
    config: dict[str, Any] | None = None,
    provider_factory: Callable[[dict[str, Any]], Any] = create_provider,
    tool_registry: ToolRegistry | None = None,
    cancel_event: threading.Event | None = None,
    event_callback: Callable[[RunEvent], None] | None = None,
    agent_event_source: Callable[[dict[str, Any]], Iterator[RunEvent]] | None = None,
    allow_expired_approval: bool = False,
) -> Iterator[RunEvent]:
    """Compatibility entry point delegated to the plan execution module."""

    return _execute_plan_impl(
        root=root,
        user=user,
        plan_id=plan_id,
        config=config,
        provider_factory=provider_factory,
        tool_registry=tool_registry,
        cancel_event=cancel_event,
        event_callback=event_callback,
        agent_event_source=agent_event_source,
        allow_expired_approval=allow_expired_approval,
    )

def approve_plan(root: Path, user: str, plan_id: str) -> dict[str, Any]:
    """Transition a plan from pending to approved."""
    store = PlanStore(root, user)

    def _approve(plan: dict[str, Any]) -> dict[str, Any]:
        if plan.get("status") == "approved":
            return plan
        if plan.get("status") != "pending":
            raise PlanExecutionError(
                f"计划 {plan_id} 当前状态为 {plan.get('status')!r}，无法批准"
            )
        return {**plan, "status": "approved"}

    return store.update(plan_id, _approve, skip_unchanged=True)


def pause_plan(root: Path, user: str, plan_id: str) -> dict[str, Any]:
    """Pause a running or approved plan."""
    store = PlanStore(root, user)

    def _pause(plan: dict[str, Any]) -> dict[str, Any]:
        if plan.get("status") == "paused":
            return plan
        if plan.get("status") not in ("running", "approved"):
            raise PlanExecutionError(
                f"计划 {plan_id} 当前状态为 {plan.get('status')!r}，无法暂停"
            )
        return {**plan, "status": "paused"}

    return store.update(plan_id, _pause, skip_unchanged=True)


def resume_plan(root: Path, user: str, plan_id: str) -> dict[str, Any]:
    """Make a paused plan eligible for one executor to claim."""
    store = PlanStore(root, user)

    store.retire_drained(plan_id)

    def resume(plan, slot):
        status = plan["status"]
        if status == "approved":
            return
        if status == "running":
            if slot.owner:
                if slot.owner["phase"] == "executing":
                    return
                raise ExecutionBusy()
            if any(step["status"] == "running" for step in plan["steps"]):
                raise ExecutionBusy()
        elif status == "paused":
            slot.require_idle()
            for step in plan["steps"]:
                if step["status"] == "running":
                    reset_step(step)
        else:
            raise PlanExecutionError(f"计划 {plan_id} 当前状态为 {status!r}，无法恢复")
        plan["status"] = "approved"

    return store.update(plan_id, transition=resume, skip_unchanged=True)


def cancel_plan(root: Path, user: str, plan_id: str) -> dict[str, Any]:
    """Cancel a plan and skip all pending steps."""
    store = PlanStore(root, user)

    def _cancel(p: dict) -> dict:
        p["status"] = "cancelled"
        for s in p["steps"]:
            if s["status"] == "pending":
                s["status"] = "cancelled"
            elif s["status"] == "running":
                s["status"] = "cancelled"
        return p

    return store.update(plan_id, _cancel, skip_unchanged=True)


def get_plan(root: Path, user: str, plan_id: str) -> dict[str, Any]:
    return PlanStore(root, user).read(plan_id)


def list_plans(root: Path, user: str) -> list[dict[str, Any]]:
    return PlanStore(root, user).list_plans()
