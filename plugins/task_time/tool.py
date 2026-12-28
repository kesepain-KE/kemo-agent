"""精简 cron 定时任务管理工具。"""

from __future__ import annotations

from pathlib import Path
from typing import Any

from cron.schedule import compute_next_run, reconcile_user_edit
from cron.history import group_cron_runs
from cron.executor import cancel_user_task
from run.config import validate_user_name
from run.infra import LogStore
from run.scheduler import (
    UNSCHEDULED_STATUSES, CronConflictError, CronNotFoundError, CronStore,
    cron_retry_fields, cron_timeout_fields, normalize_task,
)


SCHEDULE_TYPES = frozenset({"daily", "weekly", "monthly", "once", "recurring"})
RETRY_NOTICE = "重试会重新执行任务，可能重复发信、写入或产生费用；上次投递未确认时请先核对，不要补发。"


def _result(ok: bool, **fields: Any) -> dict[str, Any]:
    return {"ok": ok, **fields}


def _recent_runs(root: Path, user: str, task_id: str, limit: int) -> list[dict[str, Any]]:
    safe_limit = max(1, min(50, int(limit)))
    return LogStore(root).list_cron_for_task(user, task_id, limit=safe_limit)


def _summary(task: dict[str, Any], *, root: Path | None = None, history_limit: int = 0) -> dict[str, Any]:
    result = dict(task)
    result.pop("_execution_error", None)
    if root is not None and history_limit > 0:
        result["recent_runs"] = _recent_runs(root, str(task.get("user") or ""), str(task.get("task_id") or ""), history_limit)
    return result


def _string_list(value: list[str] | None, existing: Any) -> list[str] | None:
    if value:
        return list(value)
    return list(existing) if isinstance(existing, list) else None


def _int_list(value: list[int] | None, existing: Any) -> list[int] | None:
    if value:
        return list(value)
    return list(existing) if isinstance(existing, list) else None


def _schedule_fields(
    kind: str,
    *,
    time_value: str,
    times: list[str] | None,
    weekdays: list[int] | None,
    month_days: list[int] | None,
    interval_seconds: int,
    next_run_at: str,
    start_date: str | None,
    end_date: str | None,
    max_runs: int | None,
    clear_max_runs: bool,
    current: dict[str, Any] | None = None,
) -> dict[str, Any]:
    existing = current or {}
    task_type = kind or str(existing.get("type") or "daily")
    if task_type not in SCHEDULE_TYPES:
        raise ValueError(f"未知任务类型: {task_type}，可选: daily / weekly / monthly / once / recurring")
    fields: dict[str, Any] = {"type": task_type}
    if task_type in {"daily", "weekly", "monthly"}:
        # An explicitly supplied single ``time`` must be able to replace an
        # existing multi-time schedule.  Only inherit ``times`` when neither
        # representation was supplied by the caller.
        selected_times = list(times) if times else (
            None if time_value else _string_list(None, existing.get("times"))
        )
        if selected_times:
            fields["times"] = sorted(set(selected_times))
        else:
            fields["time"] = time_value or str(existing.get("time") or "09:00")
        if task_type == "weekly":
            fields["weekdays"] = sorted(set(_int_list(weekdays, existing.get("weekdays")) or [1]))
        elif task_type == "monthly":
            fields["month_days"] = sorted(set(_int_list(month_days, existing.get("month_days")) or [1]))
    elif task_type == "recurring":
        interval = interval_seconds or int(existing.get("interval_seconds") or 0)
        if interval < 60:
            raise ValueError("用户 recurring 任务需要 interval_seconds >= 60")
        fields["interval_seconds"] = interval
    else:
        value = next_run_at or str(existing.get("next_run_at") or "")
        if not value:
            if existing.get("type") == "once" and existing.get("status") in UNSCHEDULED_STATUSES:
                fields["next_run_at"] = ""
                return fields
            raise ValueError("once 任务需要 next_run_at（北京时间 ISO）")
        fields["next_run_at"] = value

    selected_start = str(existing.get("start_date") or "") if start_date is None else start_date
    selected_end = str(existing.get("end_date") or "") if end_date is None else end_date
    selected_max = 0 if clear_max_runs else int(existing.get("max_runs") or 0) if max_runs is None else max_runs
    if selected_start:
        fields["start_date"] = selected_start
    if selected_end:
        fields["end_date"] = selected_end
    if selected_max:
        fields["max_runs"] = selected_max
    if task_type != "once":
        schedule = ("type", "time", "times", "weekdays", "month_days", "interval_seconds", "start_date", "end_date")
        if existing.get("status") in UNSCHEDULED_STATUSES or (
            existing and all(fields.get(key) == existing.get(key) for key in schedule)
        ):
            fields["next_run_at"] = existing["next_run_at"]
        else:
            fields["next_run_at"] = compute_next_run(fields)
            if not fields["next_run_at"]:
                raise ValueError("调度范围内已经没有可执行时间")
    else:
        checked = compute_next_run(fields)
        if not checked:
            raise ValueError("once 任务时间不在生效区间内")
        fields["next_run_at"] = checked
    return fields


def run(
    action: str,
    task_id: str = "",
    title: str = "",
    prompt: str = "",
    type: str = "",
    time: str = "",
    times: list[str] | None = None,
    weekdays: list[int] | None = None,
    month_days: list[int] | None = None,
    interval_seconds: int = 0,
    next_run_at: str = "",
    start_date: str | None = None,
    end_date: str | None = None,
    max_runs: int | None = None,
    clear_max_runs: bool = False,
    timeout: int | None = None,
    no_timeout: bool = False,
    clear_timeout: bool = False,
    retry_max_retries: int | None = None,
    retry_initial_seconds: int | None = None,
    retry_max_seconds: int | None = None,
    retry_on_timeout: bool | None = None,
    status: str = "",
    query: str = "",
    history_limit: int = 0,
    *,
    context: dict[str, Any],
) -> dict[str, Any]:
    if not isinstance(context, dict) or not context.get("root") or not context.get("user"):
        raise ValueError("工具上下文缺少 root 或 user")
    root = Path(str(context["root"])).resolve()
    try:
        user = validate_user_name(str(context["user"]))
    except Exception as exc:
        raise ValueError(str(exc)) from exc
    store = CronStore(root, user)
    timeout_change = {"timeout": timeout, "no_timeout": no_timeout, "clear_timeout": clear_timeout}
    retry_change = {key: value for key, value in (
        ("retry_max_retries", retry_max_retries), ("retry_initial_seconds", retry_initial_seconds),
        ("retry_max_seconds", retry_max_seconds), ("retry_on_timeout", retry_on_timeout),
    ) if value is not None}

    if action == "list":
        tasks = [_summary(task) for task in store.list_tasks()]
        if not isinstance(query, str):
            raise ValueError("list query 必须是字符串")
        needle = query.strip().casefold()
        if needle:
            tasks = [task for task in tasks if needle in str(task.get("title") or "").casefold()]
        active = sum(1 for task in tasks if task["status"] in {"enabled", "running", "retry_wait"})
        return _result(True, tasks=tasks, total=len(tasks), active=active)

    if action in {"get", "history"}:
        if not task_id:
            raise ValueError(f"{action} 需要 task_id")
        try:
            task = store.read(task_id)
        except CronNotFoundError:
            return _result(False, error=f"任务不存在: {task_id}")
        if action == "history":
            runs = _recent_runs(root, user, task_id, history_limit or 10)
            return _result(
                True,
                task_id=task_id,
                runs=runs,
                occurrences=group_cron_runs(runs),
            )
        return _result(True, task=_summary(task, root=root, history_limit=history_limit))

    if action == "create":
        timeout_fields = cron_timeout_fields(timeout_change)
        if not title.strip() or not prompt.strip():
            raise ValueError("title 和 prompt 不能为空")
        fields = _schedule_fields(
            type or "daily", time_value=time, times=times, weekdays=weekdays,
            month_days=month_days, interval_seconds=interval_seconds,
            next_run_at=next_run_at, start_date=start_date, end_date=end_date,
            max_runs=max_runs, clear_max_runs=clear_max_runs,
        )
        task = normalize_task(
            title=title, prompt=prompt, user=user, type=fields["type"],
            interval_seconds=fields.get("interval_seconds"), time=fields.get("time"),
            times=fields.get("times"), weekdays=fields.get("weekdays"),
            month_days=fields.get("month_days"), start_date=fields.get("start_date", ""),
            end_date=fields.get("end_date", ""), max_runs=fields.get("max_runs"),
            next_run_at=fields["next_run_at"],
            **timeout_fields,
            **cron_retry_fields(retry_change),
        )
        try:
            return _result(True, task=_summary(store.create(task)),
                           **({"warning": RETRY_NOTICE} if task["retry_max_retries"] else {}))
        except CronConflictError as exc:
            return _result(False, error=str(exc))

    if action == "update":
        if not task_id:
            raise ValueError("update 需要 task_id")
        if status not in {"", "enabled", "paused", "cancelled"}:
            raise ValueError("status 只能设置 enabled、paused 或 cancelled")
        if status == "cancelled":
            if (title or prompt or type or time or times or weekdays or month_days or interval_seconds
                    or next_run_at or start_date is not None or end_date is not None or max_runs is not None
                    or clear_max_runs or timeout is not None or no_timeout or clear_timeout or retry_change):
                raise ValueError("取消任务不能同时修改任务配置")
            try:
                task, requested = cancel_user_task(root, user, task_id)
            except (CronNotFoundError, CronConflictError) as exc:
                return _result(False, error=str(exc))
            return _result(True, task=_summary(task), cancellation_requested=requested)

        def mutate(current: dict[str, Any]) -> dict[str, Any]:
            previous = dict(current)
            timeout_fields = cron_timeout_fields(timeout_change, current=current)
            current.pop("timeout", None)
            current.pop("no_timeout", None)
            current.update(timeout_fields)
            current.update(cron_retry_fields(retry_change, current=current))
            if title.strip():
                current["title"] = title.strip()
            if prompt.strip():
                current["prompt"] = prompt.strip()
            schedule_changed = bool(
                type or time or times or weekdays or month_days or interval_seconds
                or next_run_at or start_date is not None or end_date is not None
                or max_runs is not None or clear_max_runs
            )
            if schedule_changed:
                fields = _schedule_fields(
                    type, time_value=time, times=times, weekdays=weekdays,
                    month_days=month_days, interval_seconds=interval_seconds,
                    next_run_at=next_run_at, start_date=start_date, end_date=end_date,
                    max_runs=max_runs, clear_max_runs=clear_max_runs, current=current,
                )
                for field in ("time", "times", "weekdays", "month_days", "interval_seconds", "start_date", "end_date", "max_runs"):
                    current.pop(field, None)
                current.update(fields)
            if status:
                current["status"] = status
            return reconcile_user_edit(previous, current)

        try:
            task = store.update(task_id, mutate, require_idle=True)
            return _result(True, task=_summary(task),
                           **({"warning": RETRY_NOTICE} if retry_change and task["retry_max_retries"] else {}))
        except (CronNotFoundError, CronConflictError) as exc:
            return _result(False, error=str(exc))

    if action == "delete":
        if not task_id:
            raise ValueError("delete 需要 task_id")
        try:
            if not store.delete(task_id):
                return _result(False, error=f"任务不存在: {task_id}")
        except CronConflictError as exc:
            return _result(False, error=str(exc))
        return _result(True, task_id=task_id, deleted=True)

    raise ValueError("未知 action，可选: create / list / get / history / update / delete")


# ── 新模型契约入口 ────────────────────────────────────────────────


def _new_failure(operation: str, error: BaseException) -> dict[str, Any]:
    return {
        "ok": False,
        "operation": operation,
        "error": {
            "code": "invalid_arguments",
            "category": "validation_error",
            "message": str(error),
            "repair_action": "correct_arguments",
        },
    }


def _new_call(
    operation: str, action: str, context: dict[str, Any], **kwargs: Any,
) -> dict[str, Any]:
    try:
        result = run(action, context=context, **kwargs)
    except ValueError as error:
        return _new_failure(operation, error)
    value = dict(result)
    value.pop("action", None)
    value["operation"] = operation
    if value.get("ok") is False and isinstance(value.get("error"), str):
        message = value["error"]
        value["error"] = {
            "code": "schedule_not_found" if "不存在" in message else "schedule_error",
            "category": "not_found" if "不存在" in message else "tool_error",
            "message": message,
            "repair_action": "inspect_schedule_state",
        }
    task = value.get("task")
    if isinstance(task, dict):
        task = _enrich_task(task)
        value["task"] = task
        value.setdefault("next_run_at", task.get("next_run_at", ""))
        value.setdefault("status", task.get("status", ""))
        value.setdefault("last_run", task.get("last_run", ""))
        value.setdefault("last_error", task.get("last_error", ""))
    tasks = value.get("tasks")
    if isinstance(tasks, list):
        value["tasks"] = [_enrich_task(item) if isinstance(item, dict) else item for item in tasks]
    return value


def _enrich_task(task: dict[str, Any]) -> dict[str, Any]:
    result = dict(task)
    result.setdefault("next_run_at", "")
    result.setdefault("status", "")
    result.setdefault("last_run", result.get("latest_run_at") or result.get("last_run_at") or "")
    result.setdefault("last_error", result.get("_execution_error") or result.get("last_error") or "")
    return result


def _timeout_kwargs(timeout: dict[str, Any] | None) -> dict[str, Any]:
    if not timeout:
        return {"timeout": None, "no_timeout": False, "clear_timeout": False}
    if "seconds" in timeout:
        return {"timeout": timeout["seconds"], "no_timeout": False, "clear_timeout": False}
    if timeout.get("no_timeout") is True:
        return {"timeout": None, "no_timeout": True, "clear_timeout": False}
    if timeout.get("clear_timeout") is True:
        return {"timeout": None, "no_timeout": False, "clear_timeout": True}
    return {"timeout": None, "no_timeout": False, "clear_timeout": False}


def _retry_kwargs(retry: dict[str, Any] | None) -> dict[str, Any]:
    if not retry:
        return {}
    mapping = {
        "max_retries": "retry_max_retries",
        "initial_seconds": "retry_initial_seconds",
        "max_seconds": "retry_max_seconds",
        "on_timeout": "retry_on_timeout",
    }
    return {target: retry[source] for source, target in mapping.items() if source in retry}


def schedule_list(
    *, context: dict[str, Any], query: str = "", **kwargs: Any,
) -> dict[str, Any]:
    return _new_call("schedule_list", "list", context, query=query)


def schedule_get(
    task_id: str,
    *,
    context: dict[str, Any],
    history_limit: int = 0,
    **kwargs: Any,
) -> dict[str, Any]:
    return _new_call(
        "schedule_get", "get", context, task_id=task_id, history_limit=history_limit,
    )


def schedule_history(
    task_id: str,
    *,
    context: dict[str, Any],
    history_limit: int = 10,
    **kwargs: Any,
) -> dict[str, Any]:
    return _new_call(
        "schedule_history", "history", context,
        task_id=task_id, history_limit=history_limit,
    )


def schedule_create(
    title: str,
    prompt: str,
    *,
    context: dict[str, Any],
    type: str = "daily",
    time: str = "",
    times: list[str] | None = None,
    weekdays: list[int] | None = None,
    month_days: list[int] | None = None,
    interval_seconds: int = 0,
    next_run_at: str = "",
    start_date: str | None = None,
    end_date: str | None = None,
    max_runs: int | None = None,
    timeout: dict[str, Any] | None = None,
    retry: dict[str, Any] | None = None,
    **kwargs: Any,
) -> dict[str, Any]:
    return _new_call(
        "schedule_create", "create", context,
        title=title, prompt=prompt, type=type, time=time, times=times,
        weekdays=weekdays, month_days=month_days,
        interval_seconds=interval_seconds, next_run_at=next_run_at,
        start_date=start_date, end_date=end_date, max_runs=max_runs,
        **_timeout_kwargs(timeout),
        **_retry_kwargs(retry),
    )


def schedule_update(
    task_id: str,
    *,
    context: dict[str, Any],
    title: str = "",
    prompt: str = "",
    type: str = "",
    time: str = "",
    times: list[str] | None = None,
    weekdays: list[int] | None = None,
    month_days: list[int] | None = None,
    interval_seconds: int = 0,
    next_run_at: str = "",
    start_date: str | None = None,
    end_date: str | None = None,
    max_runs: int | None = None,
    clear_max_runs: bool = False,
    timeout: dict[str, Any] | None = None,
    retry: dict[str, Any] | None = None,
    status: str = "",
    **kwargs: Any,
) -> dict[str, Any]:
    return _new_call(
        "schedule_update", "update", context,
        task_id=task_id, title=title, prompt=prompt, type=type,
        time=time, times=times, weekdays=weekdays, month_days=month_days,
        interval_seconds=interval_seconds, next_run_at=next_run_at,
        start_date=start_date, end_date=end_date, max_runs=max_runs,
        clear_max_runs=clear_max_runs, **_timeout_kwargs(timeout),
        status=status, **_retry_kwargs(retry),
    )


def schedule_delete(
    task_id: str, *, context: dict[str, Any], **kwargs: Any,
) -> dict[str, Any]:
    return _new_call("schedule_delete", "delete", context, task_id=task_id)
