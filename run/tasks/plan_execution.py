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
from run.infra import session_writer_lock
from run.tasks.errors import PlanError, PlanNotFoundError
from run.tasks.execution_support import (
    PlanExecutionError,
    _failed_steps_needing_fix,
    _next_step,
    _now,
)
from run.tasks.execution_lease import StaleExecution, new_owner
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

    from run.agents import SessionExecutionBusyError, ensure_session_execution_available

    writer = session_writer_lock(
        root, user, plan_source, plan_session_id,
        check_available=ensure_session_execution_available,
        busy_error=SessionExecutionBusyError,
    )
    owner = new_owner("executor_managed")
    token = owner["executor_id"]
    claimed = acquired = False
    waiting = ""
    completion = None

    def finish(*, deferred=False):
        nonlocal claimed, acquired
        try:
            if claimed:
                store.finish_execution(plan_id, token, deferred=deferred, waiting=waiting)
                claimed = False
                if waiting and completion is not None:
                    completion.add_done_callback(lambda _: store.finish_execution(plan_id, token))
        finally:
            if acquired:
                writer.release()
                acquired = False

    def defer():
        finish(deferred=True)
        return scope_event(RunEvent(type="done", metadata={"status": "deferred", "reason": "session_busy"}))

    try:
        while True:
            if cancel_event is not None and cancel_event.is_set():
                return
            try:
                acquired = writer.acquire(timeout=0)
            except SessionExecutionBusyError:
                acquired = False
            if not acquired:
                yield defer()
                return

            run_id = f"plan_run_{uuid.uuid4().hex}"
            integration_id = f"integration_{uuid.uuid4().hex}"
            terminal: dict[str, Any] = {}

            def begin(current, slot):
                if not claimed:
                    if (not dispatchable(current) or current["source"] != plan_source
                            or current["session_id"] != plan_session_id):
                        raise PlanExecutionError(f"计划 {plan_id} 已被其他执行器领取或状态已变化")
                    slot.claim(current, owner)
                    current["status"] = "running"
                elif current["status"] != "running":
                    terminal.update(status=current["status"], reason="plan_no_longer_running")
                    return

                candidate = _next_step(current)
                if candidate is None:
                    failed = _failed_steps_needing_fix(current)
                    if failed:
                        terminal.update(status="paused", reason="failed_step_needs_fix",
                                        failed_step_ids=failed, message="请先修正失败步骤后重试")
                    elif all(s["status"] in {"completed", "skipped"} for s in current["steps"]):
                        terminal.update(status="completed", steps_total=len(current["steps"]),
                                        steps_completed=sum(s["status"] == "completed" for s in current["steps"]))
                    else:
                        terminal.update(status="failed", reason="no_runnable_step")
                    current["status"] = terminal["status"]
                    return
                candidate.update(status="running", started_at=_now())
                current["current_step"] = candidate["step_id"]
                slot.change(step_id=candidate["step_id"], run_id=run_id, integration_id=integration_id)

            try:
                plan = store.update(plan_id, transition=begin, skip_unchanged=True,
                                    executor_id=token if claimed else None, note="领取任务计划步骤")
                claimed = True
            except (PlanError, PlanExecutionError) as exc:
                phase = "step_start" if claimed else "plan_status"
                finish()
                yield scope_event(error_event(exc, phase=phase))
                return
            if terminal:
                finish()
                yield scope_event(RunEvent(type="done", metadata=terminal))
                return

            step_id = plan["current_step"]
            step = next(s for s in plan["steps"] if s["step_id"] == step_id)
            tool_name = step.get("tool_name")
            tool_arguments = step.get("tool_arguments") or {}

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

            # The consumer can pause, cancel or complete the step at the start yield.
            current = store.read(plan_id)
            if (current["status"] != "running"
                    or not any(s["step_id"] == step_id and s["status"] == "running" for s in current["steps"])
                    or (store.execution_owner(plan_id) or {}).get("executor_id") != token):
                finish()
                yield scope_event(RunEvent(type="done", metadata={
                    "status": store.read(plan_id)["status"], "reason": "step_changed",
                }))
                return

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
                    "run_id": run_id,
                    "_plan_integration_id": integration_id,
                    "_task_plan_id": plan_id,
                    "_task_plan_step_id": step_id,
                    "_task_plan_mode": "executor_managed",
                }
                assistant_text: list[str] = []
                agent_tools: list[dict[str, Any]] = []
                agent_error: dict[str, Any] | None = None
                terminal_done = False
                terminal_metadata: dict[str, Any] = {}
                busy = observed_tool = False
                iterator = iter(agent_event_source(agent_request))
                try:
                    for raw_agent_event in iterator:
                        agent_event = scope_event(raw_agent_event)
                        if agent_event.type in {"tool_call_start", "tool_call_result"}:
                            observed_tool = True
                        if agent_event.type == "error":
                            detail = agent_event.error or {}
                            busy = (agent_error is None and detail.get("exception_type") == "SessionExecutionBusyError"
                                    and detail.get("phase") == "request"
                                    and agent_event.metadata.get("status") == "busy"
                                    and agent_event.metadata.get("committed") is False)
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
                finally:
                    close = getattr(iterator, "close", None)
                    if callable(close):
                        close()
                if busy and not observed_tool and not terminal_done:
                    yield defer()
                    return
                if (terminal_metadata.get("status") == "cancelled"
                        or (cancel_event is not None and cancel_event.is_set() and not terminal_done)):
                    return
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
                    completion = getattr(exc, "completion_future", None)
                    if getattr(exc, "still_running", False):
                        waiting = "waiting_tool" if completion is not None else "unconfirmed_tool"
                    if cancel_event is not None and cancel_event.is_set():
                        return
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

            def persist(current, slot):
                if current["status"] not in {"running", "paused"} or slot.owner["step_id"] != step_id:
                    raise StaleExecution("计划已停止或步骤归属已变化")
                target = next((s for s in current["steps"] if s["step_id"] == step_id), None)
                if not target or target["status"] != "running":
                    raise StaleExecution("步骤已被外部修改")
                target.update(status=status, result=result_payload if status == "completed" else None,
                              error=error_payload, finished_at=_now())
                slot.change(step_id="")
                if status == "failed" and (step.get("critical", True) or waiting):
                    current["status"] = "paused"
                    terminal.update(status="paused", reason="critical_step_failed", step_id=step_id)
                    if error_payload and error_payload.get("stop_reason"):
                        terminal.update(stop_reason=error_payload["stop_reason"], failure=dict(error_payload))
                elif current["status"] != "running":
                    terminal.update(status=current["status"], reason="plan_no_longer_running")
                elif all(s["status"] in {"completed", "skipped"} for s in current["steps"]):
                    current["status"] = "completed"
                    terminal.update(status="completed", steps_total=len(current["steps"]),
                                    steps_completed=sum(s["status"] == "completed" for s in current["steps"]))

            try:
                store.update(plan_id, executor_id=token, transition=persist, note="保存步骤结果")
            except StaleExecution:
                finish()
                yield scope_event(RunEvent(type="done", metadata={
                    "status": store.read(plan_id)["status"], "reason": "step_changed",
                }))
                return
            except PlanError as exc:
                finish()
                yield scope_event(error_event(exc, phase="step_persist"))
                return

            writer.release()
            acquired = False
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

            if terminal:
                finish()
                yield scope_event(RunEvent(type="done", metadata=terminal))
                return
    finally:
        finish()
