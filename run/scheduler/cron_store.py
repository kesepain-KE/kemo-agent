"""用户与系统隔离的精简 cron 任务存储，支持旧格式自动迁移。"""

from __future__ import annotations

import json
import logging
import os
import re
from shutil import copy2
from tempfile import mkdtemp
import threading
import uuid
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Any, Callable
from zoneinfo import ZoneInfo

from run.scheduler.runtime_state import clear_cron_runtime, overlay_cron_runtime
from run.infra import BoundedReadCache


BEIJING = ZoneInfo("Asia/Shanghai")
TASK_ID_RE = re.compile(r"^cron_[0-9a-f]{8}$")
TASK_STATUSES = frozenset({
    "enabled", "paused", "running", "completed", "failed", "cancelled", "timed_out", "retry_wait",
})
UNSCHEDULED_STATUSES = frozenset({"completed", "cancelled", "timed_out", "failed"})
MAX_CRON_TIMEOUT_SECONDS = 86400
CRON_SCHEMA_VERSION = 2
CRON_RETRY_DEFAULTS = {
    "retry_max_retries": 0, "retry_initial_seconds": 60,
    "retry_max_seconds": 900, "retry_on_timeout": False,
}
CRON_RETRY_LIMITS = {
    "retry_max_retries": (0, 10), "retry_initial_seconds": (1, 3600), "retry_max_seconds": (1, 86400),
}
CRON_ATTEMPT_FIELDS = ("occurrence_id", "attempt_id", "retry_attempts", "retry_at", "last_failure")
CRON_FAILURE_TEXT = frozenset({"category", "code", "phase", "exception_type", "retryable_origin", "status", "terminal_event"})
CRON_FAILURE_FLAGS = frozenset({"retryable", "cancelled", "retry_exhausted", "retry_budget_exhausted"})
TASK_TYPES = frozenset({"once", "daily", "weekly", "monthly", "recurring"})
MAX_USER_TASKS = 100
SYSTEM_EXEC_MODE = "system"
EXEC_MODES = frozenset({"agent", "subagent", "function", SYSTEM_EXEC_MODE})
SYSTEM_TASK_IDS = frozenset({
    "memory_promotion",
    "memory_periodic_scan",
    "memory_daily_consolidate",
})
SYSTEM_TASK_ID_RE = re.compile(r"^[a-z][a-z0-9_]{1,63}$")
_TIME_RE = re.compile(r"^\d{2}:\d{2}$")
_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")

_STORE_LOCKS: dict[tuple[str, str], threading.RLock] = {}
_STORE_LOCKS_GUARD = threading.Lock()
_LIST_CACHE = BoundedReadCache(max_entries=128, max_bytes=8 * 1024 * 1024, per_owner=1)


def _store_lock(root: Path, user: str) -> threading.RLock:
    key = (os.path.normcase(str(root.resolve())), user)
    with _STORE_LOCKS_GUARD:
        return _STORE_LOCKS.setdefault(key, threading.RLock())


def _task_signature(paths: list[Path]) -> tuple[tuple, ...]:
    signature: list[tuple] = []
    for path in paths:
        try:
            stat = path.stat()
        except OSError:
            continue
        signature.append((path.name, stat.st_mtime_ns, stat.st_ctime_ns, stat.st_size, stat.st_ino, stat.st_mode))
    return tuple(signature)


class CronError(RuntimeError):
    pass


class CronNotFoundError(CronError):
    pass


class CronValidationError(CronError):
    pass


class CronConflictError(CronError):
    pass


def cron_timeout_fields(
    change: dict[str, Any], *, current: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Validate a timeout selection and return its persisted fields."""
    timeout = change.get("timeout")
    no_timeout = change.get("no_timeout", False)
    clear_timeout = change.get("clear_timeout", False)
    if timeout is not None and (
        type(timeout) is not int or not 1 <= timeout <= MAX_CRON_TIMEOUT_SECONDS
    ):
        raise CronValidationError(f"timeout 必须是 1 到 {MAX_CRON_TIMEOUT_SECONDS} 秒的整数")
    for field, value in (("no_timeout", no_timeout), ("clear_timeout", clear_timeout)):
        if type(value) is not bool:
            raise CronValidationError(f"{field} 必须是布尔值")
    if sum((timeout is not None, no_timeout, clear_timeout)) > 1:
        raise CronValidationError("timeout、no_timeout 和 clear_timeout 不能同时指定")
    if clear_timeout:
        if current is None:
            raise CronValidationError("clear_timeout 仅用于更新")
        return {}
    if no_timeout:
        return {"no_timeout": True}
    if timeout is not None:
        return {"timeout": timeout}
    previous = current or {}
    return {key: previous[key] for key in ("timeout", "no_timeout") if key in previous}


def cron_retry_fields(
    change: dict[str, Any], *, current: dict[str, Any] | None = None,
) -> dict[str, Any]:
    previous = current or {}
    result = {key: change.get(key, previous.get(key, default)) for key, default in CRON_RETRY_DEFAULTS.items()}
    for key, (minimum, maximum) in CRON_RETRY_LIMITS.items():
        value = result[key]
        if type(value) is not int or not minimum <= value <= maximum:
            raise CronValidationError(f"{key} 必须是 {minimum} 到 {maximum} 的整数")
    if result["retry_max_seconds"] < result["retry_initial_seconds"]:
        raise CronValidationError("retry_max_seconds 不能小于 retry_initial_seconds")
    if type(result["retry_on_timeout"]) is not bool:
        raise CronValidationError("retry_on_timeout 必须是布尔值")
    return result


def now_beijing() -> str:
    return datetime.now(BEIJING).isoformat()


def _generate_task_id() -> str:
    return f"cron_{uuid.uuid4().hex[:8]}"


def _valid_task_id(task_id: Any, system: bool) -> bool:
    return isinstance(task_id, str) and bool(
        TASK_ID_RE.fullmatch(task_id) or system and SYSTEM_TASK_ID_RE.fullmatch(task_id)
    )


def _task_dir(root: Path, user: str, *, system: bool = False) -> Path:
    if system:
        return root / "cron" / "task_cron_system"
    return root / "users" / user / "task_cron"


def _atomic_write(path: Path, data: dict[str, Any]) -> None:
    tmp = path.with_suffix(".tmp")
    try:
        tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), "utf-8")
        os.replace(tmp, path)
        _LIST_CACHE.invalidate(lambda key: isinstance(key, tuple) and bool(key) and key[0] == os.path.normcase(str(path.parent.resolve())))
    except OSError:
        if tmp.exists():
            try:
                tmp.unlink()
            except OSError:
                pass
        raise


def _beijing_iso(value: Any, *, field: str, allow_empty: bool = False) -> str:
    if value in (None, ""):
        if allow_empty:
            return ""
        raise CronValidationError(f"{field} 不能为空")
    if not isinstance(value, str):
        raise CronValidationError(f"{field} 必须是 ISO 时间字符串")
    raw = value.strip()
    if raw.endswith("Z"):
        raw = raw[:-1] + "+00:00"
    try:
        parsed = datetime.fromisoformat(raw)
        # 旧数据中的无时区时间按 UTC 解释；新写入始终转为北京时间。
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=timezone.utc)
        return parsed.astimezone(BEIJING).isoformat()
    except (ValueError, OverflowError) as exc:
        raise CronValidationError(f"{field} 不是有效 ISO 时间：{value!r}") from exc


def _calendar_date(value: Any, *, field: str) -> str:
    if value in (None, ""):
        return ""
    if not isinstance(value, str) or not _DATE_RE.fullmatch(value):
        raise CronValidationError(f"{field} 必须是 YYYY-MM-DD")
    try:
        date.fromisoformat(value)
    except ValueError as exc:
        raise CronValidationError(f"{field} 不是有效日期：{value!r}") from exc
    return value


def _clock_values(data: dict[str, Any]) -> tuple[str, ...]:
    has_time = "time" in data
    has_times = "times" in data
    if has_time == has_times:
        raise CronValidationError("daily/weekly/monthly 任务必须且只能包含 time 或 times")
    values = [data.get("time")] if has_time else data.get("times")
    if not isinstance(values, list) or not values or len(values) > 24:
        raise CronValidationError("times 必须包含 1 到 24 个 HH:MM 时间")
    normalized: list[str] = []
    for value in values:
        if not isinstance(value, str) or not _TIME_RE.fullmatch(value):
            raise CronValidationError(f"时间必须使用 HH:MM：{value!r}")
        hour, minute = (int(part) for part in value.split(":"))
        if hour > 23 or minute > 59:
            raise CronValidationError(f"时间超出有效范围：{value!r}")
        normalized.append(value)
    if normalized != sorted(set(normalized)):
        raise CronValidationError("times 必须升序且不能重复")
    return tuple(normalized)


def _validate_retry_state(task: dict[str, Any]) -> None:
    if type(task.get("schema_version")) is not int or task["schema_version"] != CRON_SCHEMA_VERSION:
        raise CronValidationError("用户定时任务需要 V2 schema")
    if not CRON_RETRY_DEFAULTS.keys() <= task.keys():
        raise CronValidationError("用户定时任务缺少重试配置")
    cron_retry_fields(task)
    attempts = task.get("retry_attempts")
    if type(attempts) is not int or not 0 <= attempts <= CRON_RETRY_LIMITS["retry_max_retries"][1]:
        raise CronValidationError("retry_attempts 无效")
    for key in ("occurrence_id", "attempt_id"):
        if key in task and (not isinstance(task[key], str) or not re.fullmatch(r"[0-9a-f]{32}", task[key])):
            raise CronValidationError(f"{key} 无效")
    retry_at = task.get("retry_at")
    waiting = task["status"] == "retry_wait"
    if retry_at != _beijing_iso(retry_at, field="retry_at", allow_empty=not waiting) or (not waiting and retry_at):
        raise CronValidationError("retry_at 只用于等待重试，且必须使用北京时间")
    failure = task.get("last_failure")
    if failure is not None:
        if not isinstance(failure, dict) or set(failure) - (CRON_FAILURE_TEXT | CRON_FAILURE_FLAGS | {"status_code", "occurred_at"}):
            raise CronValidationError("last_failure 包含未知字段")
        for key in CRON_FAILURE_TEXT & failure.keys():
            if not isinstance(failure[key], str) or not re.fullmatch(r"[A-Za-z0-9_.:-]{1,80}", failure[key]):
                raise CronValidationError(f"last_failure.{key} 无效")
        for key in CRON_FAILURE_FLAGS & failure.keys():
            if type(failure[key]) is not bool:
                raise CronValidationError(f"last_failure.{key} 必须是布尔值")
        if "status_code" in failure and (type(failure["status_code"]) is not int or not 100 <= failure["status_code"] <= 599):
            raise CronValidationError("last_failure.status_code 无效")
        occurred_at = failure.get("occurred_at")
        if occurred_at != _beijing_iso(occurred_at, field="last_failure.occurred_at"):
            raise CronValidationError("last_failure.occurred_at 必须使用北京时间")
    if waiting and (attempts >= task["retry_max_retries"] or not task.get("occurrence_id") or not task.get("attempt_id")
                    or not failure or failure.get("retryable") is not True):
        raise CronValidationError("等待重试需要有效执行代际、可重试失败和剩余次数")


def _validate_task(data: dict[str, Any], *, system: bool | None = None) -> None:
    if not isinstance(data, dict):
        raise CronValidationError("任务必须是 JSON 对象")
    system_mode = bool(system) if system is not None else data.get("exec_mode") == SYSTEM_EXEC_MODE
    task_id = data.get("task_id")
    if not _valid_task_id(task_id, system_mode):
        raise CronValidationError(f"task_id 无效：{task_id!r}")
    required_fields = ("title",) if system_mode else ("title", "prompt", "user")
    for field in required_fields:
        if not isinstance(data.get(field), str) or not data[field].strip():
            raise CronValidationError(f"{field} 不能为空")
    task_type = data.get("type")
    if not isinstance(task_type, str) or task_type not in TASK_TYPES:
        raise CronValidationError(f"type 无效：{task_type!r}")
    status = data.get("status")
    if not isinstance(status, str) or status not in TASK_STATUSES:
        raise CronValidationError(f"任务状态无效：{status!r}")
    exec_mode = data.get("exec_mode")
    if not isinstance(exec_mode, str) or exec_mode not in EXEC_MODES:
        raise CronValidationError(f"exec_mode 无效：{exec_mode!r}")
    if system_mode and exec_mode != SYSTEM_EXEC_MODE:
        raise CronValidationError("系统任务必须使用 system 执行模式")
    if system_mode:
        action = data.get("action")
        if not isinstance(action, str) or not action.strip():
            raise CronValidationError("系统任务需要非空 action")
        if status == "retry_wait":
            raise CronValidationError("系统维护任务不使用用户定时任务的重试状态")
    elif exec_mode == SYSTEM_EXEC_MODE:
        raise CronValidationError("system 执行模式只能用于系统任务")
    else:
        _validate_retry_state(data)
    if task_type == "recurring":
        interval = data.get("interval_seconds")
        if isinstance(interval, bool) or not isinstance(interval, int) or interval < 1:
            raise CronValidationError("recurring 任务需要 interval_seconds >= 1")
        if any(field in data for field in ("time", "times", "weekdays", "month_days")):
            raise CronValidationError("recurring 任务不能包含日历调度字段")
    elif task_type in {"daily", "weekly", "monthly"}:
        _clock_values(data)
        if "interval_seconds" in data:
            raise CronValidationError(f"{task_type} 任务不能包含 interval_seconds")
        if task_type == "weekly":
            weekdays = data.get("weekdays")
            if not isinstance(weekdays, list) or not weekdays or len(weekdays) > 7:
                raise CronValidationError("weekly 任务需要非空 weekdays")
            if any(isinstance(item, bool) or not isinstance(item, int) or not 1 <= item <= 7 for item in weekdays):
                raise CronValidationError("weekdays 只能包含 1 到 7")
            if weekdays != sorted(set(weekdays)):
                raise CronValidationError("weekdays 必须升序且不能重复")
        elif "weekdays" in data:
            raise CronValidationError(f"{task_type} 任务不能包含 weekdays")
        if task_type == "monthly":
            month_days = data.get("month_days")
            if not isinstance(month_days, list) or not month_days or len(month_days) > 31:
                raise CronValidationError("monthly 任务需要非空 month_days")
            if any(isinstance(item, bool) or not isinstance(item, int) or not 1 <= item <= 31 for item in month_days):
                raise CronValidationError("month_days 只能包含 1 到 31")
            if month_days != sorted(set(month_days)):
                raise CronValidationError("month_days 必须升序且不能重复")
        elif "month_days" in data:
            raise CronValidationError(f"{task_type} 任务不能包含 month_days")
    elif any(field in data for field in ("interval_seconds", "time", "times", "weekdays", "month_days")):
        raise CronValidationError("once 任务不能包含重复调度字段")

    start_date = _calendar_date(data.get("start_date"), field="start_date")
    end_date = _calendar_date(data.get("end_date"), field="end_date")
    if start_date and end_date and start_date > end_date:
        raise CronValidationError("start_date 不能晚于 end_date")
    cron_timeout_fields(data)
    max_runs = data.get("max_runs")
    if max_runs is not None and (isinstance(max_runs, bool) or not isinstance(max_runs, int) or max_runs < 1):
        raise CronValidationError("max_runs 必须是 >= 1 的整数")
    successful_runs = data.get("successful_runs", 0)
    if isinstance(successful_runs, bool) or not isinstance(successful_runs, int) or successful_runs < 0:
        raise CronValidationError("successful_runs 必须是 >= 0 的整数")
    if max_runs is not None and successful_runs > max_runs:
        raise CronValidationError("successful_runs 不能大于 max_runs")
    if (
        max_runs is not None
        and successful_runs >= max_runs
        and status in {"enabled", "paused", "failed", "retry_wait"}
    ):
        raise CronValidationError("达到 max_runs 的任务必须是 completed 状态")

    next_run = data.get("next_run_at")
    allow_empty_next = status in UNSCHEDULED_STATUSES or (
        status == "paused" and data.get("last_stop_reason") == "interrupted_pending_confirmation"
    )
    normalized_next = _beijing_iso(
        next_run,
        field="next_run_at",
        allow_empty=allow_empty_next,
    )
    if next_run != normalized_next:
        raise CronValidationError("next_run_at 必须使用北京时间（+08:00）")
    latest = data.get("latest_run_at", "")
    if latest != _beijing_iso(latest, field="latest_run_at", allow_empty=True):
        raise CronValidationError("latest_run_at 必须使用北京时间（+08:00）")
    created = data.get("created_at")
    if created != _beijing_iso(created, field="created_at"):
        raise CronValidationError("created_at 必须使用北京时间（+08:00）")

    allowed = {
        "task_id", "title", "prompt", "user", "type", "next_run_at",
        "latest_run_at", "status", "created_at", "attempt_id", "last_stop_reason",
        "exec_mode", "start_date", "end_date", "max_runs", "successful_runs",
    }
    if system_mode:
        allowed.add("action")
    else:
        allowed.update(("timeout", "no_timeout"))
        allowed.update(("schema_version", *CRON_RETRY_DEFAULTS, *CRON_ATTEMPT_FIELDS))
    if task_type == "recurring":
        allowed.add("interval_seconds")
    elif task_type in {"daily", "weekly", "monthly"}:
        allowed.add("time" if "time" in data else "times")
        if task_type == "weekly":
            allowed.add("weekdays")
        elif task_type == "monthly":
            allowed.add("month_days")
    unknown = set(data) - allowed
    if unknown:
        raise CronValidationError(f"任务包含已废弃或未知字段：{', '.join(sorted(unknown))}")


def normalize_task(
    *,
    task_id: str | None = None,
    title: str,
    prompt: str,
    user: str,
    type: str,
    interval_seconds: int | None = None,
    time: str | None = None,
    times: list[str] | None = None,
    weekdays: list[int] | None = None,
    month_days: list[int] | None = None,
    start_date: str = "",
    end_date: str = "",
    max_runs: int | None = None,
    successful_runs: int = 0,
    next_run_at: str = "",
    latest_run_at: str = "",
    status: str = "enabled",
    created_at: str = "",
    exec_mode: str = "agent",
    action: str | None = None,
    timeout: int | None = None,
    no_timeout: bool = False,
    last_stop_reason: str = "",
    retry_max_retries: int = 0,
    retry_initial_seconds: int = 60,
    retry_max_seconds: int = 900,
    retry_on_timeout: bool = False,
    attempt_fields: dict[str, Any] | None = None,
    current: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """构造仅包含精简 schema 字段的任务。"""
    now = now_beijing()
    if (
        max_runs is not None
        and successful_runs == max_runs
        and status in {"enabled", "paused", "failed", "retry_wait"}
    ):
        status = "completed"
        next_run_at = ""
    allow_empty_next = status in UNSCHEDULED_STATUSES or (
        status == "paused" and last_stop_reason == "interrupted_pending_confirmation"
    )
    if (
        type == "once"
        and not allow_empty_next
        and (not isinstance(next_run_at, str) or not next_run_at.strip())
    ):
        raise CronValidationError("once 任务需要 next_run_at")
    task: dict[str, Any] = {
        "task_id": task_id or _generate_task_id(),
        "title": title.strip() if isinstance(title, str) else title,
        "prompt": prompt.strip() if isinstance(prompt, str) else prompt,
        "user": user.strip() if isinstance(user, str) else user,
        "type": type,
        "next_run_at": _beijing_iso(
            next_run_at or ("" if allow_empty_next else now),
            field="next_run_at",
            allow_empty=allow_empty_next,
        ),
        "latest_run_at": _beijing_iso(
            latest_run_at,
            field="latest_run_at",
            allow_empty=True,
        ),
        "status": status,
        "created_at": _beijing_iso(created_at or now, field="created_at"),
        "exec_mode": exec_mode,
        "successful_runs": successful_runs,
    }
    if start_date:
        task["start_date"] = start_date
    if end_date:
        task["end_date"] = end_date
    if max_runs is not None:
        task["max_runs"] = max_runs
    if timeout is not None:
        task["timeout"] = timeout
    if no_timeout is not False:
        task["no_timeout"] = no_timeout
    if last_stop_reason:
        task["last_stop_reason"] = last_stop_reason
    if exec_mode == SYSTEM_EXEC_MODE:
        task["action"] = action or ""
    else:
        settings = {"retry_max_retries": retry_max_retries, "retry_initial_seconds": retry_initial_seconds,
                    "retry_max_seconds": retry_max_seconds, "retry_on_timeout": retry_on_timeout}
        task.update(schema_version=CRON_SCHEMA_VERSION, retry_attempts=0, retry_at="")
        task.update(cron_retry_fields(settings))
        if attempt_fields:
            task.update({key: attempt_fields[key] for key in CRON_ATTEMPT_FIELDS if key in attempt_fields})
    if type == "recurring":
        task["interval_seconds"] = 60 if interval_seconds is None else interval_seconds
    elif type in {"daily", "weekly", "monthly"}:
        if times:
            task["times"] = sorted(set(times))
        else:
            task["time"] = time or "00:00"
        if type == "weekly":
            task["weekdays"] = sorted(set(weekdays or [1]))
        elif type == "monthly":
            task["month_days"] = sorted(set(month_days or [1]))
    if current is not None:
        from cron.schedule import reconcile_user_edit
        reconcile_user_edit(current, task)
    _validate_task(task)
    return task


def _migrate_task(data: dict[str, Any], *, fallback_user: str) -> dict[str, Any]:
    """将旧嵌套 schema 或不规范时间转换为当前精简 schema。"""
    schedule = (checked_361 if isinstance(checked_361 := data.get("schedule"), dict) else {})
    task_type = str(data.get("type") or schedule.get("type") or "recurring")
    status = str(data.get("status", "enabled"))
    last_stop_reason = str(data.get("last_stop_reason") or "")
    next_run_at = data.get("next_run_at") or schedule.get("start_at") or (
        "" if status in UNSCHEDULED_STATUSES
        or (status == "paused" and last_stop_reason == "interrupted_pending_confirmation")
        else now_beijing()
    )
    latest_run_at = data.get("latest_run_at") or data.get("last_run_at") or ""
    created_at = data.get("created_at") or now_beijing()
    interval = data.get("interval_seconds", schedule.get("interval_seconds"))
    time_value = data.get("time", schedule.get("time"))
    times = data.get("times")
    weekdays = data.get("weekdays")
    month_days = data.get("month_days")
    old_system = bool(data.get("system_key")) or data.get("exec_mode") == SYSTEM_EXEC_MODE
    return normalize_task(
        task_id=data.get("task_id"),
        title=str(data.get("title") or "未命名定时任务"),
        prompt="" if old_system else str(data.get("prompt") or "执行定时任务"),
        user="" if old_system else str(data.get("user") or fallback_user),
        type=task_type,
        interval_seconds=interval,
        time=time_value,
        times=times if isinstance(times, list) else None,
        weekdays=weekdays if isinstance(weekdays, list) else None,
        month_days=month_days if isinstance(month_days, list) else None,
        start_date=str(data.get("start_date") or ""),
        end_date=str(data.get("end_date") or ""),
        max_runs=(checked_386 if isinstance(checked_386 := data.get("max_runs"), int) else None),
        successful_runs=int(data.get("successful_runs", data.get("run_count")) or 0),
        next_run_at=str(next_run_at),
        latest_run_at=str(latest_run_at),
        status=status,
        created_at=str(created_at),
        exec_mode=SYSTEM_EXEC_MODE if old_system else str(data.get("exec_mode") or "agent"),
        action=str(data.get("action") or _legacy_system_action(data.get("system_key"), data.get("task_id"))) if old_system else None,
        timeout=data.get("timeout"),
        no_timeout=data.get("no_timeout", False),
        last_stop_reason=last_stop_reason,
        attempt_fields={"attempt_id": value} if isinstance(value := data.get("attempt_id"), str)
        and re.fullmatch(r"[0-9a-f]{32}", value) else None,
    )


def _legacy_system_action(system_key: Any, task_id: Any) -> str:
    key = str(system_key or "")
    if key.endswith("periodic_scan"):
        return "periodic_scan"
    if key.endswith("daily_consolidate"):
        return "daily_consolidate"
    if key.endswith("memory_promotion"):
        return "memory_promotion"
    return str(task_id or "")


class CronStore:
    """按用户隔离的 cron 定义存储，读取时叠加进程内运行态。"""

    def __init__(self, root: Path, user: str, *, system: bool = False) -> None:
        self.root = root.resolve()
        self.user = user
        self._system = system
        self._dir = _task_dir(self.root, self.user, system=self._system)
        lock_user = f"system:{self.user}" if self._system else self.user
        self._lock = _store_lock(self.root, lock_user)

    def _path(self, task_id: str) -> Path:
        if not _valid_task_id(task_id, self._system):
            raise CronNotFoundError("定时任务 ID 无效")
        return self._dir / f"{task_id}.json"

    def _with_runtime(self, task: dict[str, Any]) -> dict[str, Any]:
        return overlay_cron_runtime(
            self.root,
            self.user,
            self._system,
            task,
        )

    def _backup_before_v2(self) -> None:
        backup = self._dir / ".before-v2"
        if backup.is_dir():
            return
        stage = Path(mkdtemp(prefix=".before-v2-", dir=self._dir))
        for original in self._dir.glob("cron_*.json"):
            copy2(original, stage / original.name)
        stage.rename(backup)

    def cleanup_legacy_system_tasks(self) -> int:
        """Back up the user directory before removing obsolete system definitions."""
        with self._lock:
            obsolete = []
            for path in self._dir.glob("cron_*.json"):
                try:
                    data = json.loads(path.read_text("utf-8"))
                except (OSError, ValueError):
                    continue
                if isinstance(data, dict) and data.get("system_key"):
                    obsolete.append(path)
            if obsolete:
                self._backup_before_v2()
            for path in obsolete:
                path.unlink()
            return len(obsolete)

    def _load(self, path: Path, *, migrate: bool = True, include_runtime: bool = True) -> dict[str, Any]:
        try:
            data = json.loads(path.read_text("utf-8"))
        except (OSError, ValueError) as exc:
            raise CronError(f"任务文件损坏：{path.stem}（{exc}）") from exc
        if not isinstance(data, dict):
            raise CronError(f"任务文件损坏：{path.stem}（根节点不是对象）")
        version = data.get("schema_version")
        if not self._system and version is not None and (
            type(version) is not int or version not in {1, CRON_SCHEMA_VERSION}
        ):
            raise CronValidationError(f"不支持的 Cron schema：{version!r}")
        try:
            _validate_task(data, system=self._system)
            return self._with_runtime(data) if include_runtime else data
        except CronValidationError:
            if not migrate or (not self._system and version == CRON_SCHEMA_VERSION):
                raise
        migrated = None
        if not self._system:
            # V1 has no retry authority, even if fields with these names were present.
            if data.get("status") == "retry_wait":
                raise CronValidationError("旧定时任务不能恢复未知来源的重试")
            flat = {**data, **CRON_RETRY_DEFAULTS, "schema_version": CRON_SCHEMA_VERSION,
                    "retry_attempts": 0, "retry_at": ""}
            flat.pop("last_failure", None)
            flat.pop("occurrence_id", None)
            try:
                _validate_task(flat, system=False)
            except CronValidationError:
                pass  # Legacy nested schedules still need normalization.
            else:
                migrated = flat
        if migrated is None:
            try:
                migrated = _migrate_task(data, fallback_user=self.user)
            except (TypeError, ValueError, OverflowError) as exc:
                raise CronValidationError(f"无法迁移定时任务：{path.stem}（{type(exc).__name__}）") from exc
        _validate_task(migrated, system=self._system)
        if not self._system:
            self._backup_before_v2()
        _atomic_write(path, migrated)
        return self._with_runtime(migrated) if include_runtime else migrated

    def create(self, task: dict[str, Any]) -> dict[str, Any]:
        with self._lock:
            _validate_task(task, system=self._system)
            self._dir.mkdir(parents=True, exist_ok=True)
            if not self._system and len(tuple(self._dir.glob("cron_*.json"))) >= MAX_USER_TASKS:
                raise CronConflictError(f"每个用户最多创建 {MAX_USER_TASKS} 个定时任务")
            path = self._path(task["task_id"])
            if path.exists():
                raise CronConflictError(f"定时任务已存在：{task['task_id']}")
            clear_cron_runtime(
                self.root, self.user, self._system, str(task["task_id"])
            )
            _atomic_write(path, task)
            return dict(task)

    def read(self, task_id: str) -> dict[str, Any]:
        with self._lock:
            path = self._path(task_id)
            if not path.exists():
                raise CronNotFoundError(f"定时任务不存在：{task_id}")
            return self._load(path)

    def list_tasks(self) -> list[dict[str, Any]]:
        with self._lock:
            if not self._dir.is_dir():
                return []
            pattern = "*.json" if self._system else "cron_*.json"
            paths = sorted(self._dir.glob(pattern), key=lambda item: item.name)
            signature = _task_signature(paths)
            cache_key = (os.path.normcase(str(self._dir.resolve())), pattern)

            def load_definitions() -> list[dict[str, Any]]:
                tasks: list[dict[str, Any]] = []
                for path in paths:
                    try:
                        tasks.append(self._load(path, include_runtime=False))
                    except (CronError, CronValidationError) as error:
                        logging.getLogger(__name__).warning("Skipping unreadable cron definition (%s)", type(error).__name__)
                        continue
                return tasks

            tasks, _ = _LIST_CACHE.get_or_load(
                cache_key, load_definitions, owner=cache_key, ttl=30, version=signature,
            )
            return [self._with_runtime(item) for item in tasks]

    def update(
        self,
        task_id: str,
        mutator: Callable[[dict[str, Any]], dict[str, Any]],
        *,
        clear_runtime: bool = True,
        require_idle: bool = False,
    ) -> dict[str, Any]:
        with self._lock:
            path = self._path(task_id)
            if not path.exists():
                raise CronNotFoundError(f"定时任务不存在：{task_id}")
            current = self._load(path)
            if require_idle and current["status"] == "running":
                raise CronConflictError("定时任务仍在执行，暂不能修改")
            updated = mutator(dict(current))
            if not isinstance(updated, dict):
                raise CronError("mutator 必须返回 dict")
            _validate_task(updated, system=self._system)
            _atomic_write(path, updated)
            if clear_runtime:
                clear_cron_runtime(self.root, self.user, self._system, task_id)
            return updated

    def delete(self, task_id: str, *, completed_snapshot: dict[str, Any] | None = None) -> bool:
        with self._lock:
            path = self._path(task_id)
            if not path.exists():
                return False
            if completed_snapshot is not None:
                current = self._load(path)
                if (self._system or current.get("status") != "completed"
                        or current.get("exec_mode") == "system" or current != completed_snapshot):
                    return False
            elif not self._system and self._load(path)["status"] == "running":
                raise CronConflictError("定时任务仍在执行，暂不能删除")
            path.unlink()
            _LIST_CACHE.invalidate(lambda key: isinstance(key, tuple) and bool(key) and key[0] == os.path.normcase(str(self._dir.resolve())))
            clear_cron_runtime(self.root, self.user, self._system, task_id)
            return True

    def recover_interrupted(self) -> list[str]:
        """启动时隔离中断任务；可能已产生副作用，禁止自动重放。"""
        recovered: list[str] = []
        with self._lock:
            if not self._dir.is_dir():
                return recovered
            pattern = "*.json" if self._system else "cron_*.json"
            for path in sorted(self._dir.glob(pattern), key=lambda item: item.name):
                try:
                    data = self._load(path)
                    if data.get("status") != "running":
                        continue
                    data["status"] = "paused"
                    data["last_stop_reason"] = "interrupted_pending_confirmation"
                    data.setdefault("attempt_id", uuid.uuid4().hex)
                    data["next_run_at"] = ""
                    if not self._system:
                        data.update(retry_at="", retry_attempts=0)
                    _validate_task(data, system=self._system)
                    _atomic_write(path, data)
                except (CronError, OSError) as exc:
                    logging.getLogger(__name__).warning(
                        "定时任务恢复失败，已跳过 %s/%s（%s）", self.user, path.stem, type(exc).__name__,
                    )
                    continue
                clear_cron_runtime(self.root, self.user, self._system, str(data["task_id"]))
                recovered.append(str(data.get("task_id") or path.stem))
        return recovered
