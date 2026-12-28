"""Detect the execution boundary created by a persisted task plan."""

from __future__ import annotations

from collections.abc import Iterator, Sequence
from dataclasses import dataclass
from typing import Any

from provider.protocol.models import ToolCallItem
from run.cards import Card


def time_plan_writes(name: str, arguments: dict[str, Any]) -> tuple[str, ...]:
    """Map a time parser invocation to the cron writes it controls."""
    is_spawn = (
        name == "agent_spawn"
        or (name == "subagent_dispatch" and arguments.get("action") == "call")
    )
    if not is_spawn or arguments.get("agent") != "time_plan":
        return ()
    payload = arguments.get("input")
    action = payload.get("action") if isinstance(payload, dict) else None
    if action == "create":
        return ("create",)
    if action == "edit":
        return ("update",)
    if action == "delete":
        return ()
    return ("create", "update")


def delivered_time_plan_writes(
    calls: dict[str, str], children: list[dict[str, Any]], cards: Sequence[Card],
    notice_ids: Sequence[str],
) -> set[str]:
    """Only an accepted request containing a successful draft can unlock writes."""
    result_seqs = {card.seq for card in cards if card.view_kind == "tool_result"}
    drafts = {
        child.get("tool_call_id"): child["result"].get("action")
        for child in children
        if child["agent"] == "time_plan" and child["status"] == "completed"
        and not child.get("execution_live") and isinstance(child.get("result"), dict)
        and (child["id"] in notice_ids or child.get("card_result_seq") in result_seqs)
    }
    return {action for action, call_id in calls.items()
            if drafts.get(call_id) == ("edit" if action == "update" else action)}


def task_plan_creation_batch(calls: list[ToolCallItem], *, record) -> Iterator[tuple[ToolCallItem, bool]]:
    """Yield through plan generation and record the remainder as unexecuted."""
    for index, call in enumerate(calls):
        plan_generation = (
            (
                call.name == "agent_spawn"
                or (call.name == "subagent_dispatch"
                    and call.arguments.get("action") == "call")
            )
            and call.arguments.get("agent") == "task_plan"
        )
        yield call, plan_generation
        if not plan_generation:
            continue
        for deferred in calls[index + 1:]:
            record(deferred, {
                "ok": False,
                "execution": {"executed": False},
                "error": {
                    "code": "task_plan_creation_boundary",
                    "message": "本批次先生成任务计划，后续调用未执行；请根据计划创建结果继续。",
                },
            }, status="not_executed")
        return


@dataclass(frozen=True, slots=True)
class TaskPlanCreationBoundary:
    plan_id: str
    status: str
    auto_accept: bool
    revision: int | None = None

    @property
    def awaiting_user_approval(self) -> bool:
        return self.status == "pending"

    @property
    def stop_reason(self) -> str:
        return (
            "task_plan_approval_required"
            if self.awaiting_user_approval
            else "task_plan_created"
        )

    @property
    def message(self) -> str:
        if self.awaiting_user_approval:
            return "任务计划已创建并等待用户批准；当前运行已在计划边界停止。"
        return "任务计划已创建并自动批准；当前运行已停止，后续由任务计划执行器处理。"


def detect_task_plan_creation_boundary(
    *,
    tool_name: str,
    arguments: dict[str, Any],
    result_payload: Any,
) -> TaskPlanCreationBoundary | None:
    """Return a boundary only for a successfully persisted plan creation."""

    if tool_name not in {"subagent_dispatch", "agent_spawn"}:
        return None
    if tool_name == "subagent_dispatch" and (
        str(arguments.get("action") or "").strip().casefold() != "call"
    ):
        return None
    if str(arguments.get("agent") or "").strip() != "task_plan":
        return None
    if not isinstance(result_payload, dict) or result_payload.get("ok") is not True:
        return None
    response = result_payload.get("result")
    if not isinstance(response, dict):
        return None
    if str(response.get("status") or "").strip().casefold() != "completed":
        return None
    data = response.get("data")
    if not isinstance(data, dict) or data.get("action") != "create":
        return None
    plan = response.get("plan")
    if not isinstance(plan, dict):
        return None
    plan_id = str(plan.get("plan_id") or "").strip()
    status = str(plan.get("status") or "").strip().casefold()
    auto_accept = plan.get("auto_accept")
    if not plan_id or not isinstance(auto_accept, bool):
        return None
    if status in {"pending", "approved"}:
        revision = plan.get("revision")
        return TaskPlanCreationBoundary(plan_id, status, auto_accept, revision if type(revision) is int else None)
    return None
