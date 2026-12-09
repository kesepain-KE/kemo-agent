"""Task-plan step execution extracted from :mod:`run.tasks.executor`."""

from __future__ import annotations

import copy
import json
import threading
import time
import uuid
from pathlib import Path
from typing import Any, Callable, Iterator

from events import RunEvent, error_event
from run.config import DEFAULT_AGENT_TIMEOUT_SECONDS, load_config
from run.tasks.errors import PlanError, PlanNotFoundError, PlanValidationError
from run.tasks.execution_support import (
    PlanExecutionError,
    _failed_steps_needing_fix,
    _next_step,
    _now,
)
from run.tasks.store import PlanStore
from run.tools import (
    ToolRegistry,
    ToolResultTooLargeError,
    apply_runtime_tool_policy,
    discover_tools,
    execute_tool,
)


def execute_plan(
    *,
    root: Path,
    user: str,
    plan_id: str,
    config: dict[str, Any] | None = None,
    provider_factory: Callable[[dict[str, Any]], Any] | None = None,
    tool_registry: ToolRegistry | None = None,
    cancel_event: threading.Event | None = None,
    event_callback: Callable[[RunEvent], None] | None = None,
    agent_event_source: Callable[[dict[str, Any]], Iterator[RunEvent]] | None = None,
    allow_expired_approval: bool = False,
) -> Iterator[RunEvent]:
    """Execute a plan step by step, yielding events.

    Claim an approved plan or, when allowed by the scheduler, one whose
    persisted approval deadline has passed. Each step is persisted before
    and after execution. Critical failure pauses the plan.

    On process restart, ``recover_interrupted`` (called at startup) converts
    leftover ``running`` steps to ``pending`` and pauses the plan.
    """
    cfg = config or load_config(user, root)
    if agent_event_source is None and tool_registry is None:
        tool_config = cfg.get("tools") or {}
        tool_registry = (
            apply_runtime_tool_policy(discover_tools(root, user), cfg)
            if bool(tool_config.get("enabled", True))
            else ToolRegistry({})
        )
    tool_timeout = float((cfg.get("tools") or {}).get("timeout", 240))
    agent_timeout = (cfg.get("agent_runtime") or {}).get("default_timeout", DEFAULT_AGENT_TIMEOUT_SECONDS)

    store = PlanStore(root, user)

    try:
        plan = store.read(plan_id)
    except (PlanNotFoundError, PlanError) as exc:
        yield error_event(exc, phase="plan_read")
        return

    # A plan's persisted ownership is authoritative for every event emitted
    # by this executor.  Agent/provider diagnostics are untrusted input and
    # must not be able to redirect a background event into another source or
    # conversation space.
    plan_source = str(plan.get("source") or "").strip()
    plan_session_id = str(plan.get("session_id") or "").strip()

    def scope_event(event: RunEvent) -> RunEvent:
        rendered = copy.copy(event)
        rendered.metadata = {
            **dict(event.metadata or {}),
            "plan_id": plan_id,
            "source": plan_source,
            "session_id": plan_session_id,
        }
        return rendered

    def dispatchable(value: dict[str, Any]) -> bool:
        return value["status"] == "approved" or (
            allow_expired_approval and value["status"] == "pending"
            and (deadline := value.get("approval_deadline")) is not None and deadline <= time.time()
        )

    if not dispatchable(plan):
        yield scope_event(
            error_event(
                PlanExecutionError(
                    f"计划 {plan_id} 当前状态为 {plan['status']!r}，无法由新的执行器领取"
                ),
                phase="plan_status",
            )
        )
        return

    # Recheck under the write transaction: a manual claim, rejection or edit
    # may have reached the store since the scheduler selected this plan.
    try:
        def _claim(p: dict[str, Any]) -> dict[str, Any]:
            if not dispatchable(p):
                raise PlanExecutionError(
                    f"计划 {plan_id} 已被其他执行器领取或状态已变化"
                )
            return {**p, "status": "running"}

        plan = store.update(plan_id, _claim)
    except (PlanError, PlanValidationError, PlanExecutionError) as exc:
        yield scope_event(error_event(exc, phase="plan_status"))
        return

    active_step_id: str | None = None

    def _settle_execution_exit() -> None:
        """Close a claimed step when cancellation or generator close unwinds."""
        try:
            current = store.read(plan_id)
            plan_status = str(current.get("status") or "")
            if plan_status in {"completed", "failed", "cancelled"} and not active_step_id:
                return
            # An interrupted run pauses the plan, but does not introduce a
            # new persisted step-level pause state.  Return the in-flight
            # step to pending so an explicit resume can retry it.  Keep
            # cancelled as the only terminal step outcome; resume_plan still
            # understands legacy persisted ``paused`` steps.
            target_plan_status = "cancelled" if plan_status == "cancelled" else "paused"
            target_step_status = "cancelled" if plan_status == "cancelled" else "pending"

            def settle(plan_value: dict[str, Any]) -> dict[str, Any]:
                if plan_value.get("status") == "running":
                    plan_value["status"] = target_plan_status
                for candidate in plan_value.get("steps") or []:
                    if (candidate.get("step_id") == active_step_id
                            and candidate.get("status") == "running"):
                        candidate["status"] = target_step_status
                        candidate["started_at"] = ""
                        candidate["finished_at"] = ""
                return plan_value

            if plan_status == "running" or active_step_id:
                store.update(plan_id, settle, note="取消/关闭时收束当前步骤")
        except (PlanError, PlanValidationError, PlanNotFoundError):
            # The original cancellation/close is authoritative; a concurrent
            # deletion or terminal update must not resurrect the plan.
            return

    try:
        while True:
            if cancel_event is not None and cancel_event.is_set():
                return

                    # 每次迭代从磁盘重新读取以获取外部编辑
            try:
                plan = store.read(plan_id)
            except (PlanNotFoundError, PlanError) as exc:
                yield scope_event(error_event(exc, phase="plan_read"))
                return

            if plan["status"] != "running":
                            # 计划被外部暂停或取消
                yield scope_event(
                    RunEvent(
                        type="done",
                        metadata={
                            "status": plan["status"],
                            "reason": "plan_no_longer_running",
                        },
                    )
                )
                return

            step = _next_step(plan)
            if step is None:
                failed_step_ids = _failed_steps_needing_fix(plan)
                if failed_step_ids:
                    try:
                        plan = store.update(
                            plan_id,
                            lambda p: {**p, "status": "paused"},
                            note="等待修正失败步骤",
                        )
                    except (PlanError, PlanValidationError) as exc:
                        yield scope_event(error_event(exc, phase="plan_pause"))
                        return
                    yield scope_event(
                        RunEvent(
                            type="done",
                            metadata={
                                "status": "paused",
                                "reason": "failed_step_needs_fix",
                                "failed_step_ids": failed_step_ids,
                                "message": "请先修正失败步骤后重试",
                            },
                        )
                    )
                    return

                all_succeeded = all(
                    s.get("status") in {"completed", "skipped"}
                    for s in plan["steps"]
                )
                if all_succeeded:
                    try:
                        plan = store.update(
                            plan_id,
                            lambda p: {**p, "status": "completed"},
                            note="计划执行完成",
                        )
                    except (PlanError, PlanValidationError) as exc:
                        yield scope_event(error_event(exc, phase="plan_complete"))
                        return
                    yield scope_event(
                        RunEvent(
                            type="done",
                            metadata={
                                "status": "completed",
                                "steps_total": len(plan["steps"]),
                                "steps_completed": sum(
                                    1 for s in plan["steps"] if s["status"] == "completed"
                                ),
                            },
                        )
                    )
                    return
                try:
                    plan = store.update(
                        plan_id,
                        lambda p: {**p, "status": "failed"},
                        note="无可运行步骤",
                    )
                except (PlanError, PlanValidationError) as exc:
                    yield scope_event(error_event(exc, phase="plan_fail"))
                    return
                yield scope_event(
                    RunEvent(
                        type="done",
                        metadata={
                            "status": "failed",
                            "reason": "no_runnable_step",
                        },
                    )
                )
                return

            step_id = step["step_id"]
            tool_name = step.get("tool_name")
            tool_arguments = step.get("tool_arguments") or {}

            # 保持运行状态
            def _mark_running(p: dict) -> dict:
                if p.get("status") != "running":
                    raise PlanExecutionError(
                        f"计划 {plan_id} 已停止，不能开始步骤 {step_id}"
                    )
                for s in p["steps"]:
                    if s["step_id"] == step_id:
                        if s.get("status") != "pending":
                            raise PlanExecutionError(
                                f"步骤 {step_id} 已被其他执行器领取或状态已变化"
                            )
                        s["status"] = "running"
                        s["started_at"] = _now()
                        break
                else:
                    raise PlanExecutionError(f"步骤不存在: {step_id}")
                p["current_step"] = step_id
                return p

            try:
                plan = store.update(plan_id, _mark_running)
                active_step_id = step_id
            except (PlanError, PlanValidationError, PlanExecutionError) as exc:
                yield scope_event(error_event(exc, phase="step_start"))
                return

            yield scope_event(
                RunEvent(
                    type="tool_call_start",
                    tool_call_id=step_id,
                    tool_name=tool_name or "",
                    arguments=tool_arguments,
                    metadata={"step_id": step_id},
                )
            )

            if cancel_event is not None and cancel_event.is_set():
                return

                    # 执行工具
            status: str
            result_payload: Any
            error_payload: dict[str, Any] | None = None

            if agent_event_source is not None:
                control_prompt = (
                    "【任务计划自动执行】\n"
                    f"计划 ID：{plan_id}\n"
                    f"当前步骤：{step_id} - {step.get('title', '')}\n"
                    f"步骤说明：{step.get('description', '')}\n"
                    f"计划工具：{tool_name or '由主智能体判断'}\n"
                    f"计划参数：{json.dumps(tool_arguments, ensure_ascii=False)}\n\n"
                    "完整活跃计划已注入系统提示词。只执行当前步骤，不要执行后续步骤，"
                    "不要创建或编辑任务计划。本次为 executor-managed 模式，步骤状态由框架维护，"
                    "禁止调用 task_plan.step_done 或 task_plan.step_fail。可以根据实际环境修正工具或参数；"
                    "完成当前步骤后简要报告结果。"
                )
                agent_request = {
                    "user": user,
                    "source": str(plan.get("source") or plan_source or "web"),
                    "session_id": str(plan.get("session_id") or plan_session_id),
                    "prompt": control_prompt,
                    "stream": True,
                    "run_id": f"plan_run_{uuid.uuid4().hex}",
                    "_task_plan_id": plan_id,
                    "_task_plan_step_id": step_id,
                    "_task_plan_mode": "executor_managed",
                }
                assistant_text: list[str] = []
                agent_tools: list[dict[str, Any]] = []
                agent_error: dict[str, Any] | None = None
                terminal_done = False
                terminal_metadata: dict[str, Any] = {}
                for raw_agent_event in agent_event_source(agent_request):
                    agent_event = scope_event(raw_agent_event)
                    agent_event.metadata.setdefault("step_id", step_id)
                    agent_event.metadata.setdefault("background_plan_run", True)
                    if agent_event.type == "text_delta":
                        assistant_text.append(agent_event.content)
                    elif agent_event.type == "tool_call_result":
                        succeeded = bool(
                            (isinstance(agent_event.result, dict) and agent_event.result.get("ok"))
                            or agent_event.metadata.get("status") in {"completed", "success"}
                        )
                        agent_tools.append(
                            {
                                "name": agent_event.tool_name,
                                "status": "completed" if succeeded else "failed",
                            }
                        )
                    elif agent_event.type == "error":
                        agent_error = dict(agent_event.error or {})
                    elif agent_event.type == "done":
                        terminal_done = True
                        terminal_metadata = dict(agent_event.metadata)
                    if agent_event.type not in {"done", "error"}:
                        yield agent_event
                if agent_error is not None:
                    status = "failed"
                    error_payload = agent_error
                    result_payload = {"ok": False, "error": error_payload}
                elif not terminal_done:
                    status = "failed"
                    error_payload = {
                        "message": "主智能体执行未产生完成事件",
                        "exception_type": "PlanAgentRunIncomplete",
                    }
                    result_payload = {"ok": False, "error": error_payload}
                elif str(terminal_metadata.get("status") or "").casefold() not in {
                    "",
                    "completed",
                    "success",
                }:
                    terminal_status = str(terminal_metadata.get("status") or "failed").casefold()
                    stop_reason = str(
                        terminal_metadata.get("stop_reason")
                        or terminal_metadata.get("reason")
                        or terminal_status
                    )
                    exception_type = {
                        "limited": "PlanAgentRunLimited",
                        "cancelled": "PlanAgentRunCancelled",
                        "failed": "PlanAgentRunFailed",
                    }.get(terminal_status, "PlanAgentRunIncomplete")
                    status = "failed"
                    error_payload = {
                        "message": (
                            f"主智能体以非成功状态结束：{terminal_status}"
                            f"（{stop_reason}）"
                        ),
                        "exception_type": exception_type,
                        "agent_status": terminal_status,
                        "stop_reason": stop_reason,
                    }
                    failure = terminal_metadata.get("failure")
                    if isinstance(failure, dict) and failure:
                        error_payload["failure"] = dict(failure)
                    result_payload = {"ok": False, "error": error_payload}
                elif tool_name is not None and not any(
                    item["status"] == "completed" for item in agent_tools
                ):
                    status = "failed"
                    error_payload = {
                        "message": "主智能体未成功执行任何工具",
                        "exception_type": "PlanAgentToolMissing",
                    }
                    result_payload = {"ok": False, "error": error_payload}
                else:
                    status = "completed"
                    result_payload = {
                        "ok": True,
                        "result": {
                            "assistant": "".join(assistant_text)[-4000:],
                            "tool_calls": agent_tools,
                        },
                    }
            elif tool_name is None:
                status = "completed"
                result_payload = {"ok": True, "result": None}
            else:
                try:
                    if tool_registry is None:
                        raise RuntimeError("Tool registry is unavailable for this plan step")
                    definition = tool_registry.get(tool_name)
                    result = execute_tool(
                        definition,
                        tool_arguments,
                        context={
                            "root": str(root),
                            "user": user,
                            "source": str(plan.get("source") or plan_source),
                            "session_id": str(plan.get("session_id") or plan_session_id),
                            "window": "",
                            "tool_timeout": tool_timeout,
                            "agent_timeout": agent_timeout,
                            "plan_id": plan_id,
                            "step_id": step_id,
                        },
                        timeout=tool_timeout,
                        cancel_event=cancel_event,
                    )
                    status = "completed"
                    result_payload = {"ok": True, "result": result}
                except BaseException as exc:
                    if isinstance(exc, (KeyboardInterrupt, GeneratorExit)):
                        raise
                    oversized_result = isinstance(exc, ToolResultTooLargeError)
                    status = "failed"
                    result_payload = {
                        "ok": False,
                        "error": (
                            exc.error_payload()
                            if oversized_result
                            else {
                                "message": str(exc),
                                "exception_type": type(exc).__name__,
                            }
                        ),
                    }
                    error_payload = result_payload["error"]

            yield scope_event(
                RunEvent(
                    type="tool_call_result",
                    tool_call_id=step_id,
                    tool_name=tool_name or "",
                    arguments=tool_arguments,
                    result=result_payload,
                    metadata={
                        "step_id": step_id,
                        "status": status,
                    },
                )
            )

            # 保留步骤结果
            def _mark_step_result(p: dict) -> dict:
                if p.get("status") not in {"running", "paused"}:
                    raise PlanExecutionError(
                        f"计划 {plan_id} 已停止，拒绝覆盖步骤 {step_id} 的最新状态"
                    )
                for s in p["steps"]:
                    if s["step_id"] == step_id:
                        if s.get("status") != "running":
                            raise PlanExecutionError(
                                f"步骤 {step_id} 已被外部修改，拒绝写入陈旧执行结果"
                            )
                        s["status"] = status
                        s["result"] = result_payload if status == "completed" else None
                        s["error"] = error_payload
                        s["finished_at"] = _now()
                        break
                else:
                    raise PlanExecutionError(f"步骤不存在: {step_id}")
                return p

            try:
                plan = store.update(plan_id, _mark_step_result)
                active_step_id = None
            except (PlanError, PlanValidationError, PlanExecutionError) as exc:
                yield scope_event(error_event(exc, phase="step_persist"))
                return

            if status == "failed":
                critical = step.get("critical", True)
                if critical:
                    # 暂停计划
                    try:
                        def _pause_failed(p: dict[str, Any]) -> dict[str, Any]:
                            if p.get("status") == "paused":
                                return p
                            if p.get("status") != "running":
                                raise PlanExecutionError(
                                    f"计划 {plan_id} 已停止，不能由失败步骤改为暂停"
                                )
                            return {**p, "status": "paused"}

                        plan = store.update(plan_id, _pause_failed)
                    except (PlanError, PlanValidationError, PlanExecutionError) as exc:
                        yield scope_event(error_event(exc, phase="plan_pause"))
                        return
                    yield scope_event(
                        RunEvent(
                            type="done",
                            metadata={
                                "status": "paused",
                                "reason": "critical_step_failed",
                                "step_id": step_id,
                                **(
                                    {
                                        "stop_reason": error_payload.get("stop_reason"),
                                        "failure": dict(error_payload),
                                    }
                                    if isinstance(error_payload, dict)
                                    and error_payload.get("stop_reason")
                                    else {}
                                ),
                            },
                        )
                    )
                    return
                            # 非关键：继续下一步
            if cancel_event is not None and cancel_event.is_set():
                return
    finally:
        _settle_execution_exit()
