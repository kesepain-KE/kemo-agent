"""Runtime task-plan management exposed to the main agent."""

from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path
import re
from typing import Any

from run.config import load_config
from run.tasks import (
    approve_plan,
    cancel_plan,
    pause_plan,
    resume_plan,
)
from run.tasks import (
    edit_plan_fields,
    plan_fix_activation_result,
    revise_remaining_steps,
    reset_plan_step,
    skip_plan_step,
)
from run.tasks import (
    PLAN_ID_RE,
    STEP_ID_RE,
    PlanConflictError,
    PlanError,
    PlanNotFoundError,
    PlanStore,
)
from run.config import validate_user_name
from run.tasks import EvidenceRequired, ExecutionBusy, completion_receipt, current_step, next_plan_step


_ACTIVE_STATUSES = frozenset({"pending", "approved", "running", "paused"})
_STEP_TERMINAL_STATUSES = frozenset(
    {"completed", "failed", "skipped", "cancelled"}
)
_ACTIONS = frozenset(
    {
        "view", "list", "edit", "revise_remaining", "retry_step", "reset_step",
        "skip_step",
        "step_done", "step_fail", "abort", "approve", "pause", "resume",
    }
)


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _result(ok: bool, **fields: Any) -> dict[str, Any]:
    return {"ok": ok, **fields}


def _find_active_plan(
    store: PlanStore,
    *,
    source: str = "",
    session_id: str = "",
) -> dict[str, Any] | None:
    # A missing scope is never a wildcard.  Returning no plan here prevents a
    # caller that forgot its conversation identity from selecting another
    # session's active plan.
    if not source or not session_id:
        return None
    for plan in store.list_plans():
        if str(plan.get("status") or "") not in _ACTIVE_STATUSES:
            continue
        if str(plan.get("source") or "") != source:
            continue
        if str(plan.get("session_id") or "") != session_id:
            continue
        return plan
    return None


def _step_by_id(plan: dict[str, Any], step_id: str) -> dict[str, Any] | None:
    return next(
        (
            step
            for step in plan.get("steps") or []
            if isinstance(step, dict) and step.get("step_id") == step_id
        ),
        None,
    )


def _progress_payload(plan: dict[str, Any], *, completed_step_id: str = "") -> dict[str, Any]:
    steps = [step for step in (plan.get("steps") or []) if isinstance(step, dict)]
    completed = sum(step.get("status") == "completed" for step in steps)
    remaining_steps = [
        step for step in steps if step.get("status") not in _STEP_TERMINAL_STATUSES
    ]
    next_step = next_plan_step(plan) if plan.get("status") == "running" else None
    completed_step = _step_by_id(plan, completed_step_id) if completed_step_id else None
    return {
        "completed_step": completed_step,
        "progress": {
            "completed": completed,
            "total": len(steps),
            "remaining": len(remaining_steps),
        },
        "next_step": next_step,
        "remaining_steps": remaining_steps,
        "plan_status": str(plan.get("status") or ""),
    }


def _belongs_to_conversation(plan: dict[str, Any], context: dict[str, Any]) -> bool:
    source = str(context.get("source") or "")
    session_id = str(context.get("session_id") or "")
    if not source or not session_id:
        return False
    return (
        str(plan.get("source") or "") == source
        and str(plan.get("session_id") or "") == session_id
    )


def _auto_complete_check(store: PlanStore, plan_id: str) -> dict[str, Any]:
    plan = store.read(plan_id)
    steps = plan.get("steps") or []
    if steps and all(
        isinstance(step, dict) and step.get("status") in {"completed", "skipped"}
        for step in steps
    ):
        if plan.get("status") != "completed":
            def mark_completed(current: dict[str, Any]) -> dict[str, Any]:
                current_steps = current.get("steps") or []
                # Re-check the predicate inside the atomic update.  A reset,
                # cancellation, or retry may have changed the plan after the
                # read above; a stale completion check must never resurrect it.
                if (
                    not current_steps
                    or not all(
                        isinstance(step, dict)
                        and step.get("status") in {"completed", "skipped"}
                        for step in current_steps
                    )
                    or current.get("status") not in {"approved", "running", "paused"}
                ):
                    return current
                return {**current, "status": "completed"}

            return store.update(
                plan_id,
                mark_completed, skip_unchanged=True,
            )
    return plan


def _require_agent_owner(plan, slot, step_id, context):
    owner = slot.owner
    if (not owner or owner["mode"] != "agent_managed" or owner["phase"] != "executing"
            or context.get("task_plan_id") != plan["plan_id"]
            or not context.get("run_id") or context["run_id"] != owner["run_id"]
            or (owner.get("integration_id") and owner["integration_id"] != context.get("integration_id"))
            or owner["step_id"] != step_id):
        raise ExecutionBusy()


def _step_done(store, plan_id, step_id, result_text, *, context):
    current = store.read(plan_id)
    step = _step_by_id(current, step_id)
    if step is None:
        raise ValueError(f"步骤不存在: {step_id}")
    if step["status"] == "completed":
        return current
    managed = context.get("task_plan_mode") == "agent_managed"
    receipt = None
    if current["status"] == "paused" and not managed:
        receipt = completion_receipt(store, current, step, context)

    def mark(plan, slot):
        if not _belongs_to_conversation(plan, context):
            raise ValueError("当前对话空间不能访问其他对话空间的任务计划")
        target = _step_by_id(plan, step_id)
        if target is None:
            raise ValueError(f"步骤不存在: {step_id}")
        if target["status"] == "completed":
            return
        if target["status"] not in {"pending", "running"}:
            raise ValueError(f"步骤 {step_id} 当前状态为 {target['status']!r}，无法完成")
        if plan["status"] not in {"approved", "running", "paused"}:
            raise ValueError(f"计划 {plan_id} 当前状态为 {plan['status']!r}，无法更新步骤")
        if managed:
            _require_agent_owner(plan, slot, step_id, context)
        elif plan["status"] == "paused" or receipt:
            slot.require_idle()
            if (not receipt or current["revision"] != plan["revision"] or target != current_step(plan)
                    or not slot.consume(receipt)):
                raise EvidenceRequired()
        target.update(status="completed", error=None, finished_at=_now())
        if result_text:
            target["result"] = result_text
        plan["current_step"] = step_id
        if plan["status"] == "approved":
            plan["status"] = "running"
        if all(s["status"] in {"completed", "skipped"} for s in plan["steps"]):
            plan["status"] = "completed"
        if managed:
            following = next_plan_step(plan) if plan["status"] == "running" else None
            slot.change(step_id=(following or {}).get("step_id", ""))

    return store.update(plan_id, transition=mark, skip_unchanged=True, note=f"完成步骤 {step_id}")


def _step_fail(
    store: PlanStore,
    plan_id: str,
    step_id: str,
    error_text: str,
    context: dict[str, Any],
) -> dict[str, Any]:
    current = store.read(plan_id)
    step = _step_by_id(current, step_id)
    if step is None:
        raise ValueError(f"步骤不存在: {step_id}")
    if step.get("status") in _STEP_TERMINAL_STATUSES:
        raise ValueError(f"步骤 {step_id} 当前状态为 {step.get('status')!r}，无法失败")
    if current.get("status") not in {"approved", "running", "paused"}:
        raise ValueError(
            f"计划 {plan_id} 当前状态为 {current.get('status')!r}，无法更新步骤"
        )

    def mark(plan: dict[str, Any]) -> dict[str, Any]:
        if plan.get("status") not in {"approved", "running", "paused"}:
            raise ValueError(
                f"计划 {plan_id} 当前状态为 {plan.get('status')!r}，无法更新步骤"
            )
        target = _step_by_id(plan, step_id)
        if target is None:
            raise ValueError(f"步骤不存在: {step_id}")
        if target.get("status") in _STEP_TERMINAL_STATUSES:
            raise ValueError(
                f"步骤 {step_id} 当前状态为 {target.get('status')!r}，无法失败"
            )
        target["status"] = "failed"
        target["result"] = None
        target["error"] = {
            "message": error_text,
            "exception_type": "ManualStepFailure",
        }
        target["finished_at"] = _now()
        plan["status"] = "paused"
        plan["current_step"] = step_id
        return plan

    def transition(plan, slot):
        if context.get("task_plan_mode") == "agent_managed":
            _require_agent_owner(plan, slot, step_id, context)
        elif plan["status"] == "paused":
            slot.require_idle()
        mark(plan)

    return store.update(plan_id, transition=transition, note=f"步骤失败 {step_id}")


def run(
    *,
    action: str,
    plan_id: str = "",
    step_id: str = "",
    result: str = "",
    error: str = "",
    revision: int | None = None,
    title: str | None = None,
    description: str | None = None,
    steps: list[dict[str, Any]] | None = None,
    retry_failed: bool = False,
    context: dict[str, Any],
) -> dict[str, Any]:
    if not isinstance(context, dict) or not context.get("root") or not context.get("user"):
        raise ValueError("工具上下文缺少 root 或 user")
    root = Path(str(context["root"])).resolve()
    try:
        user = validate_user_name(str(context["user"]))
    except Exception as exc:
        raise ValueError(str(exc)) from exc
    store = PlanStore(root, user)
    selected_action = str(action or "").strip().casefold()
    if selected_action not in _ACTIONS:
        return _result(False, error=f"未知 action: {selected_action or action}")
    scope_source = str(context.get("source") or "").strip()
    scope_session = str(context.get("session_id") or "").strip()
    if not scope_source or not scope_session:
        return _result(False, error="任务计划操作缺少 source 或 session_id 对话身份")
    if (
        str(context.get("task_plan_mode") or "") == "executor_managed"
        and selected_action in {"step_done", "step_fail"}
    ):
        return _result(
            False,
            error="当前计划步骤由框架执行器维护状态，请只报告执行结果，不要调用 step_done 或 step_fail",
        )

    if selected_action == "list":
        plans = [
            plan
            for plan in store.list_plans()
            if _belongs_to_conversation(plan, context)
        ]
        return _result(True, plans=plans, total=len(plans))

    selected_plan_id = str(plan_id or "").strip()
    if not selected_plan_id and selected_action in {"view", "abort"}:
        active = _find_active_plan(
            store,
            source=str(context.get("source") or ""),
            session_id=str(context.get("session_id") or ""),
        )
        if active is None:
            return _result(False, error="没有活跃计划，请指定 plan_id")
        selected_plan_id = str(active["plan_id"])
    if not selected_plan_id:
        return _result(False, error=f"{selected_action or '该操作'} 需要 plan_id")
    if PLAN_ID_RE.fullmatch(selected_plan_id) is None:
        return _result(False, error=f"plan_id 无效: {selected_plan_id}")

    try:
        selected_plan = store.read(selected_plan_id)
    except PlanNotFoundError:
        return _result(False, error=f"计划不存在: {selected_plan_id}")
    except PlanError as exc:
        return _result(False, error=str(exc))
    if not _belongs_to_conversation(selected_plan, context):
        return _result(False, error="当前对话空间不能访问其他对话空间的任务计划")

    if selected_action == "view":
        return _result(True, plan=selected_plan)

    if selected_action == "revise_remaining":
        if steps is None:
            return _result(False, error="revise_remaining 需要 steps")
        try:
            plan = revise_remaining_steps(
                store,
                selected_plan_id,
                expected_revision=revision,
                steps=steps,
                retry_failed=retry_failed,
            )
            activated = (
                selected_plan.get("status") in {"paused", "failed", "pending"}
                and plan.get("status") == "approved"
            )
            return _result(
                True,
                plan=plan,
                activated=activated,
                reason="plan_revised",
                **_progress_payload(plan),
            )
        except PlanConflictError as exc:
            return _result(False, error=str(exc), error_code=exc.code)
        except (PlanError, ValueError) as exc:
            return _result(False, error=str(exc))

    if selected_action == "edit":
        changes: dict[str, Any] = {}
        if title is not None:
            changes["title"] = title
        if description is not None:
            changes["description"] = description
        if steps is not None:
            changes["steps"] = steps
        try:
            config = load_config(user, root)
            auto_retry_on_fix = (
                (config.get("task_plan") or {}).get("auto_retry_on_fix", False)
                is True
            )
            plan = edit_plan_fields(
                store,
                selected_plan_id,
                expected_revision=revision,
                changes=changes,
                auto_retry_on_fix=auto_retry_on_fix,
            )
            activated, activation_reason = plan_fix_activation_result(
                selected_plan,
                plan,
                auto_retry_on_fix=auto_retry_on_fix,
            )
            return _result(
                True,
                plan=plan,
                activated=activated,
                reason=activation_reason,
            )
        except (PlanError, ValueError) as exc:
            return _result(False, error=str(exc))

    if selected_action == "skip_step":
        selected_step_id = str(step_id or "").strip()
        if not selected_step_id:
            return _result(False, error="skip_step 需要 step_id")
        if STEP_ID_RE.fullmatch(selected_step_id) is None:
            return _result(False, error=f"step_id 无效: {selected_step_id}")
        try:
            plan = skip_plan_step(
                store,
                selected_plan_id,
                selected_step_id,
                expected_revision=revision,
            )
            plan = _auto_complete_check(store, selected_plan_id)
            return _result(
                True,
                plan=plan,
                skipped_step=_step_by_id(plan, selected_step_id),
                **_progress_payload(plan),
            )
        except (PlanError, ValueError) as exc:
            return _result(False, error=str(exc))

    if selected_action in {"retry_step", "reset_step"}:
        selected_step_id = str(step_id or "").strip()
        if not selected_step_id:
            return _result(False, error=f"{selected_action} 需要 step_id")
        if STEP_ID_RE.fullmatch(selected_step_id) is None:
            return _result(False, error=f"step_id 无效: {selected_step_id}")
        try:
            config = load_config(user, root)
            auto_retry_on_fix = (
                (config.get("task_plan") or {}).get("auto_retry_on_fix", False)
                is True
            )
            activation_reason = "reset_only"
            plan = reset_plan_step(
                store,
                selected_plan_id,
                selected_step_id,
                expected_revision=revision,
                activate_paused=selected_action == "retry_step",
                auto_retry_on_fix=auto_retry_on_fix,
            )
            if selected_action == "retry_step":
                activated, activation_reason = plan_fix_activation_result(
                    selected_plan,
                    plan,
                    auto_retry_on_fix=auto_retry_on_fix,
                )
            else:
                activated = False
            return _result(
                True,
                plan=plan,
                reset_step=_step_by_id(plan, selected_step_id),
                activated=activated,
                reason=activation_reason,
                **_progress_payload(plan),
            )
        except (PlanError, ValueError) as exc:
            return _result(False, error=str(exc))

    if selected_action == "step_done":
        selected_step_id = str(step_id or "").strip()
        if not selected_step_id:
            return _result(False, error="step_done 需要 step_id")
        if STEP_ID_RE.fullmatch(selected_step_id) is None:
            return _result(False, error=f"step_id 无效: {selected_step_id}")
        try:
            plan = _step_done(
                store,
                selected_plan_id,
                selected_step_id,
                str(result or ""),
                context=context,
            )
            return _result(
                True,
                plan=plan,
                **_progress_payload(plan, completed_step_id=selected_step_id),
            )
        except (EvidenceRequired, ExecutionBusy) as exc:
            return _result(False, error=str(exc), error_code=exc.code)
        except (PlanError, ValueError) as exc:
            return _result(False, error=str(exc))

    if selected_action == "step_fail":
        selected_step_id = str(step_id or "").strip()
        error_text = str(error or "").strip()
        if not selected_step_id or not error_text:
            return _result(False, error="step_fail 需要 step_id 和 error")
        if STEP_ID_RE.fullmatch(selected_step_id) is None:
            return _result(False, error=f"step_id 无效: {selected_step_id}")
        try:
            plan = _step_fail(store, selected_plan_id, selected_step_id, error_text, context)
            return _result(
                True,
                plan=plan,
                **_progress_payload(plan, completed_step_id=selected_step_id),
            )
        except (PlanError, ValueError) as exc:
            return _result(False, error=str(exc))

    state_actions = {
        "abort": cancel_plan,
        "approve": approve_plan,
        "pause": pause_plan,
        "resume": resume_plan,
    }
    operation = state_actions.get(selected_action)
    try:
        if operation is None:
            raise ValueError(f"Unsupported plan action: {action}")
        return _result(True, plan=operation(root, user, selected_plan_id))
    except ExecutionBusy as exc:
        return _result(False, error=str(exc), error_code=exc.code, plan=store.read(selected_plan_id))
    except Exception as exc:
        return _result(False, error=str(exc))


# ── 新模型契约入口 ────────────────────────────────────────────────


def _new_failure(operation: str, error: BaseException) -> dict[str, Any]:
    return {
        "ok": False,
        "operation": operation,
        "error": {
            "code": "plan_error",
            "category": "tool_error",
            "message": str(error),
            "repair_action": "inspect_plan_state",
        },
    }


def _new_call(
    operation: str, action: str, context: dict[str, Any], **kwargs: Any,
) -> dict[str, Any]:
    try:
        result = run(action=action, context=context, **kwargs)
    except ValueError as error:
        return _new_failure(operation, error)
    value = dict(result)
    value.pop("action", None)
    value["operation"] = operation
    if value.get("ok") is False and isinstance(value.get("error"), str):
        error_code = str(value.get("error_code") or "plan_error")
        message = value["error"]
        revision_match = re.search(r"revision[=:]\s*(\d+)", message)
        current_revision = int(revision_match.group(1)) if revision_match else None
        conflict = (
            error_code in {"plan_revision_conflict", "plan_conflict"}
            or "版本" in message or "冲突" in message
        )
        if conflict and current_revision is None:
            plan_id = str(kwargs.get("plan_id") or "")
            if plan_id:
                try:
                    current_revision = int(
                        PlanStore(Path(str(context["root"])), str(context["user"]))
                        .read(plan_id).get("revision")
                    )
                except Exception:
                    current_revision = None
        value["error"] = {
            "code": "plan_revision_conflict" if conflict and error_code == "plan_error" else error_code,
            "category": "precondition_failed" if error_code in {
                "evidence_required", "execution_busy", "plan_conflict",
            } or conflict else "tool_error",
            "message": message,
            "repair_action": "inspect_plan_state",
        }
        if conflict:
            value["error"]["suggested_action"] = "reload_plan_and_retry"
            value.setdefault("suggested_action", "reload_plan_and_retry")
            if current_revision is not None:
                value["error"]["current_revision"] = current_revision
                value.setdefault("current_revision", current_revision)
    plan = value.get("plan")
    if isinstance(plan, dict):
        steps = [item for item in (plan.get("steps") or []) if isinstance(item, dict)]
        progress_value = value.get("progress")
        progress: dict[str, Any] = progress_value if isinstance(progress_value, dict) else {}
        completed = progress.get("completed")
        if not isinstance(completed, int):
            completed = sum(item.get("status") == "completed" for item in steps)
        total = progress.get("total")
        if not isinstance(total, int):
            total = len(steps)
        current_step = value.get("current_step") or value.get("next_step")
        if not isinstance(current_step, dict):
            current_step = (
                next((item for item in steps if item.get("status") == "running"), None)
                or next((item for item in steps if item.get("status") == "pending"), None)
            )
        blocked_reason = value.get("blocked_reason")
        if not blocked_reason and plan.get("status") in {"paused", "failed", "cancelled"}:
            failed = next(
                (item for item in steps if item.get("status") == "failed" and item.get("error")),
                None,
            )
            blocked_reason = str(
                (failed or {}).get("error") or plan.get("stop_reason") or plan.get("status") or ""
            )
        value.setdefault("current_step", current_step)
        value.setdefault("completed", completed)
        value.setdefault("total", total)
        value.setdefault("percent", round(completed / total * 100, 1) if total else 0.0)
        value.setdefault("blocked_reason", blocked_reason or "")
    return value


def plan_view(
    *, context: dict[str, Any], plan_id: str = "", **kwargs: Any,
) -> dict[str, Any]:
    return _new_call("plan_view", "view", context, plan_id=plan_id)


def plan_list(*, context: dict[str, Any], **kwargs: Any) -> dict[str, Any]:
    return _new_call("plan_list", "list", context)


def plan_edit(
    plan_id: str,
    revision: int,
    *,
    context: dict[str, Any],
    title: str | None = None,
    description: str | None = None,
    steps: list[dict[str, Any]] | None = None,
    **kwargs: Any,
) -> dict[str, Any]:
    return _new_call(
        "plan_edit", "edit", context,
        plan_id=plan_id, revision=revision, title=title,
        description=description, steps=steps,
    )


def plan_revise_remaining(
    plan_id: str,
    revision: int,
    steps: list[dict[str, Any]],
    *,
    context: dict[str, Any],
    retry_failed: bool = False,
    **kwargs: Any,
) -> dict[str, Any]:
    return _new_call(
        "plan_revise_remaining", "revise_remaining", context,
        plan_id=plan_id, revision=revision, steps=steps,
        retry_failed=retry_failed,
    )


def plan_step_done(
    plan_id: str,
    step_id: str,
    *,
    context: dict[str, Any],
    result: str = "",
    **kwargs: Any,
) -> dict[str, Any]:
    return _new_call(
        "plan_step_done", "step_done", context,
        plan_id=plan_id, step_id=step_id, result=result,
    )


def plan_step_fail(
    plan_id: str,
    step_id: str,
    error: str,
    *,
    context: dict[str, Any],
    **kwargs: Any,
) -> dict[str, Any]:
    return _new_call(
        "plan_step_fail", "step_fail", context,
        plan_id=plan_id, step_id=step_id, error=error,
    )


def plan_step_retry(
    plan_id: str,
    step_id: str,
    revision: int,
    *,
    context: dict[str, Any],
    **kwargs: Any,
) -> dict[str, Any]:
    return _new_call(
        "plan_step_retry", "retry_step", context,
        plan_id=plan_id, step_id=step_id, revision=revision,
    )


def plan_step_reset(
    plan_id: str,
    step_id: str,
    revision: int,
    *,
    context: dict[str, Any],
    **kwargs: Any,
) -> dict[str, Any]:
    return _new_call(
        "plan_step_reset", "reset_step", context,
        plan_id=plan_id, step_id=step_id, revision=revision,
    )


def plan_step_skip(
    plan_id: str,
    step_id: str,
    revision: int,
    *,
    context: dict[str, Any],
    **kwargs: Any,
) -> dict[str, Any]:
    return _new_call(
        "plan_step_skip", "skip_step", context,
        plan_id=plan_id, step_id=step_id, revision=revision,
    )


def plan_abort(
    *, context: dict[str, Any], plan_id: str = "", **kwargs: Any,
) -> dict[str, Any]:
    return _new_call("plan_abort", "abort", context, plan_id=plan_id)


def plan_approve(
    plan_id: str, *, context: dict[str, Any], **kwargs: Any,
) -> dict[str, Any]:
    return _new_call("plan_approve", "approve", context, plan_id=plan_id)


def plan_pause(
    plan_id: str, *, context: dict[str, Any], **kwargs: Any,
) -> dict[str, Any]:
    return _new_call("plan_pause", "pause", context, plan_id=plan_id)


def plan_resume(
    plan_id: str, *, context: dict[str, Any], **kwargs: Any,
) -> dict[str, Any]:
    return _new_call("plan_resume", "resume", context, plan_id=plan_id)
