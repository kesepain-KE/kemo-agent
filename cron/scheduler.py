"""后台 cron 调度器：扫描用户任务并统一交给主智能体执行。"""

from __future__ import annotations

import logging
import threading
import time
from datetime import datetime
from pathlib import Path
from typing import Any, Callable
from zoneinfo import ZoneInfo

from cron.executor import execute_cron_task
from cron.schedule import compute_next_run, is_due, user_claim_time
from provider.factory import create_provider, provider_semaphore_status
from run.config import memory_review_times, system_update_rate
from run.scheduler import CronLogAggregator
from run.scheduler import (
    SystemCronLease,
    mark_cron_runtime_checkpoint,
    pending_cron_runtime,
    runtime_checkpoint_due,
    update_cron_runtime,
)
from run.scheduler import CronStore, CronValidationError, normalize_task
from run.infra import LogStore
from run.tools import ToolRegistry, discover_tools


BEIJING = ZoneInfo("Asia/Shanghai")
MEMORY_PERIODIC_TASK_ID = "memory_periodic_scan"
MEMORY_DAILY_TASK_ID = "memory_daily_consolidate"
MEMORY_PROMOTION_TASK_ID = "memory_promotion"
PERCEPTION_TASK_ID = "perception_update"
EXPAND_TASK_ID = "expand_update"
SESSION_SWEEP_TASK_ID = "session_lifecycle_sweep"
SESSION_SWEEP_SYSTEM_KEY = SESSION_SWEEP_TASK_ID
SESSION_SWEEP_INTERVAL_SECONDS = 3600
SESSION_IDLE_CLOSE_SECONDS = 24 * 3600
# 仅保留旧导入名，持久化 schema 已不再包含 system_key。
MEMORY_PERIODIC_SYSTEM_KEY = MEMORY_PERIODIC_TASK_ID
MEMORY_DAILY_SYSTEM_KEY = MEMORY_DAILY_TASK_ID
MEMORY_PROMOTION_SYSTEM_KEY = MEMORY_PROMOTION_TASK_ID

_PERIODIC_TITLE = "临时重要记忆定时巡检"
_DAILY_TITLE = "记忆碎片自主整理"
_PROMOTION_TITLE = "记忆碎片到期晋升检查"
_PERCEPTION_TITLE = "全局感知模块数据采集"
_EXPAND_TITLE = "拓展模块数据采集"
_SESSION_SWEEP_TITLE = "对话生命周期兜底巡检"
_SINGLETON_SYSTEM_ACTIONS = frozenset({"perception_update"})
_NO_BACKOFF_SYSTEM_ACTIONS = frozenset({"perception_update", "expand_update"})
_SUCCESS_SYSTEM_STATUSES = frozenset(
    {"success", "completed", "enabled", "ok", "active", "inactive", "skipped"}
)
_DEFAULT_PERSISTENCE_INTERVAL_SECONDS = 300.0


from cron.system_execution import (
    _append_system_execution,
    _system_execution_record,
    _system_result_summary,
)



def _memory_task_specs(config: dict[str, Any]) -> tuple[dict[str, Any], ...]:
    agents = config.get("agents") or {}
    review_hours = agents.get("important_memory_review_hours", 3)
    if (
        isinstance(review_hours, bool)
        or not isinstance(review_hours, (int, float))
        or review_hours <= 0
    ):
        raise CronValidationError("agents.important_memory_review_hours 必须是正数")
    interval_seconds = int(float(review_hours) * 3600)
    if interval_seconds < 60:
        raise CronValidationError("agents.important_memory_review_hours 对应间隔不能小于 60 秒")

    times = memory_review_times(config)

    return (
        {
            "task_id": MEMORY_PERIODIC_TASK_ID,
            "title": _PERIODIC_TITLE,
            "type": "recurring",
            "interval_seconds": interval_seconds,
            "exec_mode": "system",
            "action": "periodic_scan",
        },
        {
            "task_id": MEMORY_DAILY_TASK_ID,
            "title": _DAILY_TITLE,
            "type": "daily",
            "times": times,
            "exec_mode": "system",
            "action": "memory_fragment_defrag",
        },
    )


def _promotion_spec() -> dict[str, Any]:
    return {
        "task_id": MEMORY_PROMOTION_TASK_ID,
        "title": _PROMOTION_TITLE,
        "type": "recurring",
        "interval_seconds": 30,
        "exec_mode": "system",
        "action": "memory_promotion",
    }


def _perception_spec(config: dict[str, Any]) -> dict[str, Any]:
    return {
        "task_id": PERCEPTION_TASK_ID,
        "title": _PERCEPTION_TITLE,
        "type": "recurring",
        "interval_seconds": system_update_rate(config, "sense_update_rate"),
        "exec_mode": "system",
        "action": "perception_update",
    }


def _expand_spec(config: dict[str, Any]) -> dict[str, Any]:
    return {
        "task_id": EXPAND_TASK_ID,
        "title": _EXPAND_TITLE,
        "type": "recurring",
        "interval_seconds": system_update_rate(config, "expand_update_rate"),
        "exec_mode": "system",
        "action": "expand_update",
    }


def _session_sweep_spec() -> dict[str, Any]:
    return {
        "task_id": SESSION_SWEEP_TASK_ID,
        "title": _SESSION_SWEEP_TITLE,
        "type": "recurring",
        "interval_seconds": SESSION_SWEEP_INTERVAL_SECONDS,
        "exec_mode": "system",
        "action": "session_lifecycle_sweep",
    }


def _same_schedule(task: dict[str, Any], spec: dict[str, Any]) -> bool:
    if task.get("type") != spec["type"]:
        return False
    if spec["type"] == "recurring":
        return task.get("interval_seconds") == spec["interval_seconds"]
    if spec["type"] == "daily":
        return (task.get("times") or [task.get("time")]) == spec["times"]
    return True


def _reconcile_system_task(
    store: CronStore,
    current: dict[str, Any] | None,
    *,
    spec: dict[str, Any],
    now: datetime,
) -> dict[str, Any]:
    if current is None:
        draft: dict[str, Any] = {
            "type": spec["type"],
            "next_run_at": "",
        }
        if spec["type"] == "recurring":
            draft["interval_seconds"] = spec["interval_seconds"]
        elif spec["type"] == "daily":
            draft["times"] = spec["times"]
        draft["next_run_at"] = compute_next_run(draft, after=now)
        return store.create(
            normalize_task(
                task_id=spec["task_id"],
                title=spec["title"],
                prompt="",
                user="",
                type=spec["type"],
                interval_seconds=spec.get("interval_seconds"),
                times=spec.get("times"),
                next_run_at=draft["next_run_at"],
                exec_mode=spec["exec_mode"],
                action=spec["action"],
            )
        )

    interrupted_pending_confirmation = (
        current.get("status") == "paused"
        and current.get("last_stop_reason") == "interrupted_pending_confirmation"
    )
    inactive = current.get("status") not in {"enabled", "failed"}
    schedule_changed = not _same_schedule(current, spec)
    changed = (
        inactive
        or schedule_changed
        or (spec["type"] == "daily" and "time" in current)
        or current.get("title") != spec["title"]
        or current.get("exec_mode") != spec["exec_mode"]
        or current.get("action") != spec["action"]
    )
    if not changed:
        return current

    def mutate(task: dict[str, Any]) -> dict[str, Any]:
        task.update({
            "title": spec["title"],
            "prompt": "",
            "user": "",
            "type": spec["type"],
            "exec_mode": spec["exec_mode"],
            "action": spec["action"],
        })
        task.pop("interval_seconds", None)
        task.pop("time", None)
        task.pop("times", None)
        if spec["type"] == "recurring":
            task["interval_seconds"] = spec["interval_seconds"]
        elif spec["type"] == "daily":
            task["times"] = spec["times"]
        if interrupted_pending_confirmation:
            # Startup recovery is an explicit confirmation boundary.  Do not
            # turn an interrupted system task back on merely because its
            # canonical spec is being reconciled.
            task["status"] = "paused"
            task["next_run_at"] = ""
            task["last_stop_reason"] = "interrupted_pending_confirmation"
        elif inactive:
            task["status"] = "enabled"
        if (inactive or schedule_changed) and not interrupted_pending_confirmation:
            task["next_run_at"] = compute_next_run(task, after=now)
        return task

    return store.update(current["task_id"], mutate)


def ensure_memory_maintenance_tasks(
    root: Path,
    config: dict[str, Any],
) -> list[dict[str, Any]]:
    """校准热画像巡检和记忆碎片自主整理。"""
    store = CronStore(root, "__system__", system=True)
    tasks = store.list_tasks()
    by_id = {task.get("task_id"): task for task in tasks}
    now = datetime.now(BEIJING)
    return [
        _reconcile_system_task(
            store,
            by_id.get(spec["task_id"]),
            spec=spec,
            now=now,
        )
        for spec in _memory_task_specs(config)
    ]


def ensure_memory_promotion_task(
    root: Path,
) -> dict[str, Any]:
    """创建或校准 30 秒一次的记忆晋升扫描任务。"""
    store = CronStore(root, "__system__", system=True)
    tasks = store.list_tasks()
    spec = _promotion_spec()
    return _reconcile_system_task(
        store,
        next((task for task in tasks if task.get("task_id") == spec["task_id"]), None),
        spec=spec,
        now=datetime.now(BEIJING),
    )


def ensure_perception_task(root: Path, config: dict[str, Any]) -> dict[str, Any]:
    """Create or recalibrate the global perception data update task."""

    store = CronStore(root, "__system__", system=True)
    tasks = store.list_tasks()
    spec = _perception_spec(config)
    return _reconcile_system_task(
        store,
        next((task for task in tasks if task.get("task_id") == spec["task_id"]), None),
        spec=spec,
        now=datetime.now(BEIJING),
    )


def ensure_expand_task(root: Path, config: dict[str, Any]) -> dict[str, Any]:
    """Create or recalibrate the global expand data update task."""

    store = CronStore(root, "__system__", system=True)
    tasks = store.list_tasks()
    spec = _expand_spec(config)
    return _reconcile_system_task(
        store,
        next((task for task in tasks if task.get("task_id") == spec["task_id"]), None),
        spec=spec,
        now=datetime.now(BEIJING),
    )


def ensure_session_sweep_task(root: Path) -> dict[str, Any]:
    store = CronStore(root, "__system__", system=True)
    tasks = store.list_tasks()
    spec = _session_sweep_spec()
    return _reconcile_system_task(
        store,
        next((task for task in tasks if task.get("task_id") == spec["task_id"]), None),
        spec=spec,
        now=datetime.now(BEIJING),
    )


def cleanup_old_system_tasks(root: Path, user: str) -> int:
    return CronStore(root, user).cleanup_legacy_system_tasks()


class CronScheduler:
    """后台线程按磁盘状态扫描、领取并执行到期任务。"""

    def __init__(
        self,
        root: Path,
        *,
        poll_interval: float = 30.0,
        config: dict[str, Any] | None = None,
        provider_factory: Callable[[dict[str, Any]], Any] = create_provider,
        tool_registry_factory: Callable[[Path, str], ToolRegistry] = discover_tools,
        on_task_executed: Callable[[str, str, dict[str, Any]], None] | None = None,
        on_error: Callable[[str, Exception], None] | None = None,
        transport_registry: Any | None = None,
        system_actions: set[str] | None = None,
        excluded_system_actions: set[str] | None = None,
        include_user_tasks: bool = True,
        lease_namespace: str = "system-cron",
    ) -> None:
        self.root = root.resolve()
        self.poll_interval = poll_interval
        self._config = config or {}
        self.provider_factory = provider_factory
        self.tool_registry_factory = tool_registry_factory
        self.on_task_executed = on_task_executed
        self.on_error = on_error
        self._transport_registry = transport_registry
        self._system_actions = frozenset(system_actions) if system_actions is not None else None
        self._excluded_system_actions = frozenset(excluded_system_actions or ())
        self._include_user_tasks = include_user_tasks
        self._stop_event = threading.Event()
        self._thread: threading.Thread | None = None
        self._system_worker: threading.Thread | None = None
        self._lock = threading.Lock()
        self._user_executions: dict[tuple[str, str], tuple[threading.Thread, threading.Event]] = {}
        self._execution_failures = 0
        task_config = self._config.get("task_cron_system") or {}
        if not isinstance(task_config, dict):
            task_config = {}
        self._runtime_checkpoint_seconds = self._positive_interval(
            task_config.get("runtime_checkpoint_seconds"),
            _DEFAULT_PERSISTENCE_INTERVAL_SECONDS,
        )
        self._success_log_flush_seconds = self._positive_interval(
            task_config.get("success_log_flush_seconds"),
            3600.0,
        )
        self._log_aggregator = CronLogAggregator(
            self.root,
            flush_seconds=self._success_log_flush_seconds,
        )
        self._system_lease = SystemCronLease(self.root, namespace=lease_namespace)

    @staticmethod
    def _positive_interval(value: Any, default: float) -> float:
        if isinstance(value, bool):
            return default
        try:
            rendered = float(value)
        except (TypeError, ValueError):
            return default
        return min(3600.0, max(1.0, rendered))

    def _record_system_execution(
        self,
        *,
        action: str,
        user: str,
        task_id: str,
        executed_at: datetime,
        duration_ms: int,
        result: dict[str, Any] | None = None,
        error: BaseException | None = None,
    ) -> None:
        record = _system_execution_record(
            user=user,
            task_id=task_id,
            executed_at=executed_at,
            duration_ms=duration_ms,
            result=result,
            error=error,
        )
        try:
            if record["status"] == "success":
                self._log_aggregator.record_success(record)
            elif record["status"] == "partial":
                self._log_aggregator.record_repeated(record)
            else:
                self._log_aggregator.record_immediate(record)
        except Exception:
            # Logging remains diagnostic-only and must never stop collection.
            return

    def _persist_runtime_state(self, state: dict[str, Any]) -> None:
        store = CronStore(
            self.root,
            str(state.get("user") or "__system__"),
            system=bool(state.get("system")),
        )

        def checkpoint(current: dict[str, Any]) -> dict[str, Any]:
            current["latest_run_at"] = str(state.get("latest_run_at") or "")
            current["next_run_at"] = str(state.get("next_run_at") or "")
            current["status"] = str(state.get("status") or "enabled")
            return current

        store.update(
            str(state.get("task_id") or ""),
            checkpoint,
            clear_runtime=False,
        )
        mark_cron_runtime_checkpoint(
            self.root,
            str(state.get("user") or "__system__"),
            bool(state.get("system")),
            str(state.get("task_id") or ""),
            expected_updated_monotonic=float(state.get("updated_monotonic") or 0.0),
            expected_latest_run_at=str(state.get("latest_run_at") or ""),
            expected_next_run_at=str(state.get("next_run_at") or ""),
            expected_status=str(state.get("status") or "enabled"),
        )

    def flush_persistence(self) -> None:
        """Persist aggregated successes and volatile system schedule state."""

        try:
            self._log_aggregator.flush()
        except Exception as error:
            logging.getLogger(__name__).warning("Cron log flush failed (%s)", type(error).__name__)
        for state in pending_cron_runtime(self.root):
            try:
                self._persist_runtime_state(state)
            except Exception as exc:
                if self.on_error:
                    self.on_error(str(state.get("user") or "__system__"), exc)

    def _flush_due_success_logs(self) -> None:
        try:
            self._log_aggregator.flush_due()
        except Exception as error:
            # A failed aggregate remains in memory and will be retried on the
            # next scheduler pass or during normal shutdown.
            logging.getLogger(__name__).warning("Cron log flush deferred (%s)", type(error).__name__)

    def _flush_runtime_states(self) -> None:
        for state in pending_cron_runtime(self.root):
            try:
                self._persist_runtime_state(state)
            except Exception as exc:
                if self.on_error:
                    self.on_error(str(state.get("user") or "__system__"), exc)

    def _should_backoff(self) -> bool:
        cron_config = self._config.get("cron") or {}
        if not isinstance(cron_config, dict):
            cron_config = {}
        if not bool(cron_config.get("avoid_congestion", True)):
            return False
        raw_ratio = cron_config.get("congestion_threshold_ratio", 0.2)
        if isinstance(raw_ratio, bool):
            raw_ratio = 0.2
        try:
            ratio = float(raw_ratio)
        except (TypeError, ValueError):
            ratio = 0.2
        ratio = min(1.0, max(0.0, ratio))
        status = provider_semaphore_status()
        maximum = int(status.get("max_requests") or 0)
        if maximum < 1:
            return False
        available = int(status.get("available_requests") or 0)
        threshold = max(1, int(maximum * ratio))
        return available < threshold

    def start(self) -> None:
        with self._lock:
            if self._thread is not None and self._thread.is_alive():
                if self._stop_event.is_set():
                    raise RuntimeError("上次调度扫描仍在退出，不能重启调度器")
                return
            if self._system_worker is not None and self._system_worker.is_alive():
                raise RuntimeError("上次系统维护仍在退出，不能重启调度器")
            if self._user_executions:
                raise RuntimeError("上次用户任务仍在退出，不能重启调度器")
            self._stop_event.clear()
            self._thread = threading.Thread(
                target=self._run_loop,
                name="cron-scheduler",
                daemon=True,
            )
            self._thread.start()

    def stop(self, *, timeout: float = 10.0) -> None:
        self._stop_event.set()
        with self._lock:
            thread = self._thread
            workers = []
            for worker, cancel in self._user_executions.values():
                setattr(cancel, "stop_reason", "stopped")
                cancel.set()
                workers.append(worker)
            if self._system_worker is not None:
                workers.append(self._system_worker)
        deadline = time.monotonic() + max(0.0, timeout)
        if thread is not None and thread.is_alive():
            thread.join(timeout=timeout)
        for worker in workers:
            if worker is not threading.current_thread() and worker.is_alive():
                worker.join(timeout=max(0.0, deadline - time.monotonic()))
        if thread is not None and thread.is_alive():
            # The worker may still be inside a long-running task.  It must keep
            # leadership until that task returns; releasing now would let a
            # second process execute the same system task concurrently.
            return
        with self._lock:
            self._thread = None
        self.flush_persistence()
        if self._system_worker is None or not self._system_worker.is_alive():
            self._system_lease.release()

    @property
    def running(self) -> bool:
        with self._lock:
            return self._thread is not None and self._thread.is_alive()

    @property
    def fully_stopped(self) -> bool:
        """Unlike running, include maintenance and user work draining after stop()."""
        with self._lock:
            return not (
                self._thread is not None and self._thread.is_alive()
                or self._system_worker is not None and self._system_worker.is_alive()
                or self._user_executions
            )

    def scan_once(self) -> int:
        """Run one foreground scan with temporary system-task leadership.

        A foreground caller cannot retain an OS lease between calls, so its
        volatile schedule advances are checkpointed before releasing it.
        """

        acquired_here = False
        if not self._system_lease.owned:
            acquired_here = self._system_lease.try_acquire()
        try:
            return self._scan_once(include_system=self._system_lease.owned)
        finally:
            self._flush_due_success_logs()
            if acquired_here and not self.running:
                self._flush_runtime_states()
                self._system_lease.release()

    def _scan_once(self, *, include_system: bool) -> int:
        from run.config import list_users

        executed = 0
        now = datetime.now(BEIJING)
        if include_system and not self._stop_event.is_set():
            if self.running:
                from cron.user_execution import dispatch_system_scan
                dispatch_system_scan(self, now)
            else:
                executed += self._scan_system_tasks(now)
        for user in list_users(self.root) if self._include_user_tasks else ():
            if self._stop_event.is_set():
                break
            try:
                executed += self._scan_user_tasks(user, now)
            except Exception as exc:
                if self.on_error:
                    self.on_error(user, exc)
        return executed

    def _scan_system_tasks(self, now: datetime) -> int:
        from run.config import list_users

        store = CronStore(self.root, "__system__", system=True)
        executed = 0
        for task in store.list_tasks():
            if self._stop_event.is_set():
                break
            status = task.get("status", "")
            if status not in {"enabled", "failed"}:
                continue
            if status == "enabled" and not is_due(str(task.get("next_run_at") or ""), now=now):
                continue
            task_id = str(task.get("task_id") or "")
            action = str(task.get("action") or task_id)
            if action in self._excluded_system_actions or (
                self._system_actions is not None and action not in self._system_actions
            ):
                continue
            if action not in _NO_BACKOFF_SYSTEM_ACTIONS and self._should_backoff():
                continue
            users = tuple(list_users(self.root))
            if action == "expand_update":
                execution_users = ("__system__", *users)
            elif action in _SINGLETON_SYSTEM_ACTIONS:
                execution_users = ("__system__",)
            else:
                execution_users = users
            task_had_error = False
            for user in execution_users:
                if self._stop_event.is_set():
                    break
                started_at = datetime.now(BEIJING)
                started = time.monotonic()
                try:
                    execute_kwargs: dict[str, Any] = {
                        "root": self.root,
                        "user": user,
                        "task_id": task_id,
                        "provider_factory": self.provider_factory,
                        "tool_registry_factory": self.tool_registry_factory,
                        "cancel_event": self._stop_event,
                        "system_task": task,
                    }
                    if user == "__system__":
                        execute_kwargs["config"] = self._config
                    result = execute_cron_task(
                        **execute_kwargs,
                    )
                    executed += 1
                    self._record_system_execution(
                        action=action,
                        user=user,
                        task_id=task_id,
                        executed_at=started_at,
                        duration_ms=round((time.monotonic() - started) * 1000),
                        result=result,
                    )
                    if self.on_task_executed:
                        self.on_task_executed(user, task_id, result)
                except Exception as exc:
                    task_had_error = True
                    self._record_system_execution(
                        action=action,
                        user=user,
                        task_id=task_id,
                        executed_at=started_at,
                        duration_ms=round((time.monotonic() - started) * 1000),
                        error=exc,
                    )
                    if self.on_error:
                        self.on_error(user, exc)
            try:
                latest_run_at = now.astimezone(BEIJING).isoformat()
                defrag = action == "memory_fragment_defrag"
                state = update_cron_runtime(
                    self.root,
                    "__system__",
                    True,
                    task_id,
                    latest_run_at=latest_run_at,
                    next_run_at=compute_next_run(
                        task, after=max(now, datetime.now(BEIJING)) if defrag else now,
                    ),
                    status="enabled",
                )
                if defrag or task_had_error or runtime_checkpoint_due(
                    state, self._runtime_checkpoint_seconds
                ):
                    self._persist_runtime_state(state)
            except Exception as exc:
                if self.on_error:
                    self.on_error("__system__", exc)
        return executed

    def _scan_user_tasks(self, user: str, now: datetime) -> int:
        store = CronStore(self.root, user)
        tasks = sorted(store.list_tasks(), key=lambda task: (
            task["status"] == "retry_wait", user_claim_time(task), task["task_id"],
        ))
        executed = 0
        for task in tasks:
            if self._stop_event.is_set():
                break
            if not is_due(user_claim_time(task), now=now):
                continue
            if self._should_backoff():
                break
            if self.running:
                executed += int(self._dispatch_user_task(user, task))
            else:
                executed += self._execute_user_task(user, task, self._stop_event)
        return executed

    def _report_execution_error(self, user, exc):
        from cron.user_execution import _report_execution_error
        return _report_execution_error(self, user, exc)

    def _dispatch_user_task(self, user, task):
        from cron.user_execution import _dispatch_user_task
        return _dispatch_user_task(self, user, task)

    def _execute_user_task(self, user, task, cancel_event):
        from cron.user_execution import _execute_user_task
        return _execute_user_task(self, user, task, cancel_event)

    def _run_loop(self) -> None:
        try:
            while not self._stop_event.is_set():
                try:
                    self._system_lease.try_acquire()
                    self._scan_once(include_system=self._system_lease.owned)
                except Exception as exc:
                    self._report_execution_error("__system__", exc)
                self._flush_due_success_logs()
                self._stop_event.wait(self.poll_interval)
        finally:
            self.flush_persistence()
            if self._system_worker is None or not self._system_worker.is_alive():
                self._system_lease.release()
            with self._lock:
                if self._thread is threading.current_thread():
                    self._thread = None


def recover_all(root: Path) -> list[str]:
    from run.config import list_users

    recovered: list[str] = []
    for user in list_users(root):
        try:
            recovered.extend(CronStore(root, user).recover_interrupted())
        except OSError as exc:
            logging.getLogger(__name__).warning("无法读取用户 %s 的定时任务目录（%s）", user, type(exc).__name__)
    try:
        recovered.extend(CronStore(root, "__system__", system=True).recover_interrupted())
    except Exception as error:
        logging.getLogger(__name__).warning("System cron recovery failed (%s)", type(error).__name__)
    return recovered
