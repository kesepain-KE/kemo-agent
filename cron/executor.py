"""Cron 三路执行适配器：主智能体、内部子代理和注册函数。"""

from __future__ import annotations

import json
import math
import uuid
import threading
import time
from concurrent.futures import ThreadPoolExecutor, wait
from contextlib import contextmanager
from datetime import datetime
from run.modules import ModuleSpecError, read_manifest
from pathlib import Path
from typing import Any, Callable, Iterator

from provider.factory import create_provider
from run.agents import AgentCancelledError, AgentRunner, AgentTimeoutError
from run.config import DEFAULT_AGENT_TIMEOUT_SECONDS, load_config
from run.scheduler import CronError, CronStore, CronValidationError, now_beijing
from run.engine import handle_request
from run.history import close_session, new_conversation_id, queue_memory_extraction, rename_session
from run.extensions import record_expand_runtime
from run.extensions import (
    module_update_timeout as _module_update_timeout,
    purge_expired_media_assets,
    record_module_health as _record_module_health,
    run_module_updater,
)
from run.tools import ToolRegistry, discover_tools
from cron.system_execution import module_data_signature
from cron.system_tasks import (
    execute_memory_promotion,
    execute_memory_review,
    execute_session_sweep,
)


def _parse_subagent_prompt(prompt: str) -> tuple[str, dict[str, Any]]:
    try:
        payload = json.loads(prompt)
    except json.JSONDecodeError as exc:
        raise CronValidationError("subagent 任务 prompt 必须是有效 JSON") from exc
    if not isinstance(payload, dict):
        raise CronValidationError("subagent 任务 prompt 必须是 JSON 对象")
    name = payload.get("subagent")
    input_data = payload.get("input")
    if not isinstance(name, str) or not name.strip():
        raise CronValidationError("subagent 任务缺少非空 subagent 字符串")
    if not isinstance(input_data, dict):
        raise CronValidationError("subagent 任务 input 必须是 JSON 对象")
    return name.strip(), input_data


def _parse_function_prompt(prompt: str) -> str:
    try:
        payload = json.loads(prompt)
    except json.JSONDecodeError as exc:
        raise CronValidationError("function 任务 prompt 必须是有效 JSON") from exc
    if not isinstance(payload, dict):
        raise CronValidationError("function 任务 prompt 必须是 JSON 对象")
    name = payload.get("function")
    if not isinstance(name, str) or not name.strip():
        raise CronValidationError("function 任务缺少非空 function 字符串")
    return name.strip()


def _execute_internal_function(
    function_name: str,
    *,
    root: Path,
    user: str,
    config: dict[str, Any],
    provider_factory: Callable[[dict[str, Any]], Any],
    cancel_event: threading.Event | None,
) -> dict[str, Any]:
    if function_name != "cron.review_due.scan_and_promote":
        raise CronValidationError(f"未注册的 cron 内部函数：{function_name}")
    from cron.review_due import scan_and_promote

    return scan_and_promote(
        root=root,
        user=user,
        config=config,
        provider_factory=provider_factory,
        cancel_event=cancel_event,
    )


def _claim_task(store: CronStore, task_id: str) -> dict[str, Any]:
    def _claim(task: dict[str, Any]) -> dict[str, Any]:
        if task["status"] != "enabled":
            raise CronError(f"任务 {task_id} 当前状态为 {task['status']!r}，无法领取")
        task["status"] = "running"
        task["attempt_id"] = uuid.uuid4().hex
        task["latest_run_at"] = now_beijing()
        return task

    try:
        return store.update(task_id, _claim)
    except (CronError, CronValidationError) as exc:
        raise CronError(f"领取任务失败：{exc}") from exc


def _finish_task(store: CronStore, task: dict[str, Any], *, failed: bool, cancelled: bool = False,
                 stop_reason: str = "cancelled") -> dict[str, Any]:
    task_id = task["task_id"]

    def _finish(current: dict[str, Any]) -> dict[str, Any]:
        if task.get("attempt_id") and current.get("attempt_id") != task["attempt_id"]:
            raise CronError("执行代际已变化，拒绝旧 attempt 写终态")
        current["latest_run_at"] = now_beijing()
        if cancelled:
            current["status"] = "timed_out" if stop_reason == "timeout" else "cancelled"
            current["last_stop_reason"] = stop_reason
            current["next_run_at"] = ""
            return current
        current.pop("last_stop_reason", None)
        if failed:
            current["status"] = "failed"
            return current
        current["successful_runs"] = int(current.get("successful_runs") or 0) + 1
        if current["type"] == "once":
            current["status"] = "completed"
            current["next_run_at"] = ""
            return current
        max_runs = current.get("max_runs")
        if isinstance(max_runs, int) and current["successful_runs"] >= max_runs:
            current["status"] = "completed"
            current["next_run_at"] = ""
            return current
        from cron.schedule import compute_next_run

        next_run_at = compute_next_run(current, after=datetime.now().astimezone())
        current["status"] = "enabled" if next_run_at else "completed"
        current["next_run_at"] = next_run_at
        return current

    try:
        return store.update(task_id, _finish)
    except (CronError, CronValidationError) as exc:
        raise CronError(f"持久化执行状态失败：{exc}") from exc


def _revert_claim(store: CronStore, task_id: str) -> dict[str, Any]:
    def _revert(task: dict[str, Any]) -> dict[str, Any]:
        task["status"] = "enabled"
        return task

    try:
        return store.update(task_id, _revert)
    except (CronError, CronValidationError):
        return store.read(task_id)


def cron_task_timeout(
    task: dict[str, Any], config: dict[str, Any], *, default_timeout: float = DEFAULT_AGENT_TIMEOUT_SECONDS,
) -> float | None:
    if task.get("no_timeout") is True:
        return None
    if (timeout := task.get("timeout")) is not None:
        return float(timeout)
    value = (config.get("agent_runtime") or {}).get("default_timeout", default_timeout)
    if type(value) not in (int, float) or value <= 0 or not math.isfinite(value):
        raise CronValidationError("agent_runtime.default_timeout 必须是正有限秒数")
    return float(value)


@contextmanager
def _cron_cancellation(
    parent: threading.Event | None, timeout: float | None, *, on_timeout: Callable[[], None] | None = None,
) -> Iterator[threading.Event]:
    cancel = threading.Event()
    finished = threading.Event()
    lock = threading.Lock()
    deadline = None if timeout is None else time.monotonic() + timeout

    def request_stop(now: float, *, finishing: bool = False) -> None:
        with lock:
            if finished.is_set():
                return
            if finishing:
                finished.set()
            if cancel.is_set():
                return
            if parent is not None and parent.is_set():
                reason = getattr(parent, "stop_reason", "cancelled")
            elif deadline is not None and now >= deadline:
                reason = "timeout"
            else:
                return
            setattr(cancel, "stop_reason", reason)
            cancel.set()
        if reason == "timeout" and on_timeout is not None:
            on_timeout()

    def watch() -> None:
        while not finished.is_set():
            now = time.monotonic()
            request_stop(now)
            if cancel.is_set():
                return
            delay = .05 if parent is not None else 60.
            if deadline is not None:
                delay = min(delay, max(0., deadline - now))
            if finished.wait(delay):
                return

    monitor = None
    request_stop(time.monotonic())
    if not cancel.is_set() and (parent is not None or deadline is not None):
        monitor = threading.Thread(target=watch, daemon=True, name="cron-deadline")
        monitor.start()
    try:
        yield cancel
    finally:
        request_stop(time.monotonic(), finishing=True)
        if monitor is not None:
            monitor.join()


def _execute_claimed_task(
    *,
    root: Path,
    user: str,
    task: dict[str, Any],
    config: dict[str, Any],
    provider_factory: Callable[[dict[str, Any]], Any],
    tool_registry_factory: Callable[[Path, str], ToolRegistry],
    cancel_event: threading.Event | None,
    transport_registry: Any | None = None,
    default_timeout: float = DEFAULT_AGENT_TIMEOUT_SECONDS,
    on_timeout: Callable[[], None] | None = None,
) -> dict[str, Any]:
    store = CronStore(root, user)
    task_id = task["task_id"]
    if cancel_event is not None and cancel_event.is_set():
        return _revert_claim(store, task_id)

    failure: Exception | None = None
    stopped = None
    try:
        timeout = cron_task_timeout(task, config, default_timeout=default_timeout)
        with _cron_cancellation(cancel_event, timeout, on_timeout=on_timeout) as stopped:
            if not stopped.is_set():
                _run_user_attempt(
                    root=root, user=user, task=task, config=config, provider_factory=provider_factory,
                    tool_registry_factory=tool_registry_factory, cancel_event=stopped,
                    transport_registry=transport_registry,
                )
    except Exception as exc:
        failure = exc
    reason = getattr(stopped, "stop_reason", "cancelled")
    result = _finish_task(store, task, failed=failure is not None,
                          cancelled=stopped is not None and stopped.is_set(), stop_reason=reason)
    if result["status"] == "timed_out":
        failure = TimeoutError("定时任务执行超时")
    if failure is not None:
        result["_execution_error"] = {
            "type": type(failure).__name__,
            "message": str(failure)[:1000],
        }
    return result


def _run_user_attempt(
    *,
    root: Path,
    user: str,
    task: dict[str, Any],
    config: dict[str, Any],
    provider_factory: Callable[[dict[str, Any]], Any],
    tool_registry_factory: Callable[[Path, str], ToolRegistry],
    cancel_event: threading.Event,
    transport_registry: Any | None,
) -> None:
    task_id = task["task_id"]
    exec_mode = task.get("exec_mode", "agent")
    if exec_mode == "subagent":
        name, input_data = _parse_subagent_prompt(task["prompt"])
        try:
            AgentRunner(
                root,
                user,
                config=config,
                provider_factory=provider_factory,
            ).run(
                name,
                input_data,
                cancel_event=cancel_event,
                task_id=task_id,
            )
        except (AgentCancelledError, AgentTimeoutError) as exc:
            if exc.completion_future is not None:
                wait((exc.completion_future,))
            raise
        return
    if exec_mode == "function":
        _execute_internal_function(
            _parse_function_prompt(task["prompt"]),
            root=root,
            user=user,
            config=config,
            provider_factory=provider_factory,
            cancel_event=cancel_event,
        )
        return
    background_session_id = new_conversation_id()
    background_source = f"background:cron:{task_id}"
    request_payload: dict[str, Any] = {
        "user": task["user"],
        "prompt": task["prompt"],
        "source": background_source,
        "session_id": background_session_id,
    }
    if transport_registry is not None:
        request_payload["_transport_registry"] = transport_registry
    try:
        handle_request(
            request_payload,
            root=root,
            provider_factory=provider_factory,
            tool_registry_factory=tool_registry_factory,
            cancel_event=cancel_event,
        )
    finally:
        try:
            try:
                rename_session(
                    root,
                    task["user"],
                    background_source,
                    background_session_id,
                    str(task.get("title") or task_id),
                )
            except Exception:
                pass
            try:
                queue_memory_extraction(
                    root, task["user"], background_source, background_session_id,
                    reason="cron_session_closed",
                )
            finally:
                close_session(root, task["user"], background_source, background_session_id)
        except Exception:
            pass


def _is_link_or_junction(path: Path) -> bool:
    """Return true for symbolic links and Windows directory junctions."""

    try:
        if path.is_symlink():
            return True
        is_junction = getattr(path, "is_junction", None)
        return bool(callable(is_junction) and is_junction())
    except OSError:
        return True


def _run_module_updater(
    update_path: Path,
    module_root: Path,
    *,
    timeout: float,
    cancel_event: threading.Event | None = None,
) -> dict[str, Any]:
    """Backward-compatible public seam for module updater tests and callers."""

    return run_module_updater(
        update_path,
        module_root,
        timeout=timeout,
        cancel_event=cancel_event,
    )


def _update_modules(
    modules_dir: Path,
    category: str,
    *,
    config: dict[str, Any],
    cancel_event: threading.Event | None,
    module_prefix: str = "",
    _entries: list[Path] | None = None,
) -> dict[str, Any]:
    """Run declared sense/expand updaters in bounded child processes."""

    manifest_name = "module.yaml"
    if _is_link_or_junction(modules_dir):
        return {
            "status": "failed",
            "category": category,
            "reason": f"{modules_dir.name} 目录不能是符号链接或目录联接",
            "updated": [],
            "failed": [module_prefix.rstrip("/") or modules_dir.name],
            "errors": [
                {
                    "module": module_prefix.rstrip("/") or modules_dir.name,
                    "reason": "模块根目录不能是符号链接或目录联接",
                }
            ],
        }
    if not modules_dir.is_dir():
        return {
            "status": "skipped",
            "category": category,
            "reason": f"{modules_dir.name} 目录不存在",
            "updated": [],
            "failed": [],
            "errors": [],
            "data_changed": False,
        }

    entries = sorted(modules_dir.iterdir(), key=lambda item: item.name) if _entries is None else _entries
    if category in {"expand", "sense"} and _entries is None and len(entries) > 1:
        def refresh(entry: Path) -> dict[str, Any]:
            return _update_modules(
                modules_dir, category, config=config, cancel_event=cancel_event,
                module_prefix=module_prefix, _entries=[entry],
            )

        with ThreadPoolExecutor(max_workers=min(4, len(entries)), thread_name_prefix=f"{category}-refresh") as executor:
            result = _merge_module_results(list(executor.map(refresh, entries)), category=category)
        if category == "sense" and cancel_event is not None and cancel_event.is_set():
            # Cancellation may reach every updater after all entries have started.
            if result["status"] == "cancelled" or any(
                item.get("exception_type") == "ModuleRuntimeCancelled" for item in result["errors"]
            ):
                result["status"] = "cancelled"
                result.pop("data_changed")
        return result

    updated: list[str] = []
    failed: list[str] = []
    errors: list[dict[str, str]] = []
    data_changed = False

    def module_id(name: str) -> str:
        return f"{module_prefix}{name}" if module_prefix else name

    def reject(
        module: str,
        reason: str,
        exc: BaseException | None = None,
        *,
        exception_type: str = "",
    ) -> None:
        failed.append(module)
        detail = {"module": module, "reason": reason}
        if exc is not None:
            detail["exception_type"] = type(exc).__name__
        elif exception_type:
            detail["exception_type"] = exception_type
        errors.append(detail)

    for entry in entries:
        if cancel_event is not None and cancel_event.is_set():
            return {
                "status": "cancelled",
                "category": category,
                "updated": updated,
                "failed": failed,
                "errors": errors,
            }
        if entry.name.startswith(".") or entry.name == "__pycache__":
            continue
        logical_name = module_id(entry.name)
        if _is_link_or_junction(entry):
            reject(logical_name, "模块目录不能是符号链接或目录联接")
            continue
        if not entry.is_dir():
            continue

        manifest_path = entry / manifest_name
        try:
            spec = read_manifest(entry, kind_hint="sense" if category == "sense" else "expand", scope="global")
        except ModuleSpecError as exc:
            reject(logical_name, str(exc), exc)
            continue
        module_root = entry.resolve()
        update_path = spec.update_script

        before_data = module_data_signature(module_root, manifest_name)
        run_started = time.monotonic()
        run_result = _run_module_updater(
            update_path,
            module_root,
            timeout=_module_update_timeout(config),
            cancel_event=cancel_event,
        )
        duration_ms = round((time.monotonic() - run_started) * 1000)
        if run_result.get("ok") is not True:
            reason = str(run_result.get("reason") or "更新脚本执行失败")
            if category == "expand":
                try:
                    record_expand_runtime(
                        module_root,
                        "update",
                        ok=False,
                        duration_ms=duration_ms,
                        error=reason,
                    )
                except Exception as runtime_exc:
                    reason = f"{reason}；写回运行诊断失败：{runtime_exc}"
            try:
                _record_module_health(manifest_path, category, healthy=False)
            except Exception as health_exc:
                reason = f"{reason}；写回异常健康状态失败：{health_exc}"
            reject(
                logical_name,
                reason,
                exception_type=str(run_result.get("exception_type") or ""),
            )
            continue
        try:
            _record_module_health(manifest_path, category, healthy=True)
        except Exception as exc:
            reject(logical_name, f"更新成功但健康状态写回失败：{exc}", exc)
            continue
        if category == "expand":
            try:
                record_expand_runtime(
                    module_root,
                    "update",
                    ok=True,
                    duration_ms=duration_ms,
                    result=run_result.get("result"),
                )
            except Exception as exc:
                reject(logical_name, f"更新成功但运行诊断写回失败：{exc}", exc)
                continue
        after_data = module_data_signature(module_root, manifest_name)
        data_changed = data_changed or before_data is None or before_data != after_data
        updated.append(logical_name)

    status = "completed" if not failed else ("partial" if updated else "failed")
    return {
        "status": status,
        "category": category,
        "updated": updated,
        "failed": failed,
        "errors": errors,
        "data_changed": bool(failed) or data_changed,
    }


def _execute_perception_update(
    root: Path,
    *,
    config: dict[str, Any],
    cancel_event: threading.Event | None,
) -> dict[str, Any]:
    """Update every global perception module exactly once."""

    return _update_modules(
        root / "sense",
        "sense",
        config=config,
        cancel_event=cancel_event,
    )


def _merge_module_results(
    results: list[dict[str, Any]],
    *,
    category: str,
) -> dict[str, Any]:
    updated = [name for result in results for name in result.get("updated", [])]
    failed = [name for result in results for name in result.get("failed", [])]
    errors = [item for result in results for item in result.get("errors", [])]
    if any(result.get("status") == "cancelled" for result in results):
        status = "cancelled"
    elif failed:
        status = "partial" if updated else "failed"
    elif all(result.get("status") == "skipped" for result in results):
        status = "skipped"
    else:
        status = "completed"
    return {
        "status": status,
        "category": category,
        "updated": updated,
        "failed": failed,
        "errors": errors,
        "data_changed": any(result.get("data_changed") is not False for result in results),
    }


def _execute_expand_update(
    root: Path,
    user: str,
    *,
    config: dict[str, Any],
    cancel_event: threading.Event | None,
) -> dict[str, Any]:
    """Refresh shared roots once and user roots under their own identity."""

    if user == "__system__":
        with ThreadPoolExecutor(max_workers=2, thread_name_prefix="expand-group") as executor:
            global_run = executor.submit(
                _update_modules, root / "expand" / "global", "expand",
                config=config, cancel_event=cancel_event, module_prefix="global/",
            )
            shared_run = executor.submit(
                _update_modules, root / "expand" / "share", "expand",
                config=config, cancel_event=cancel_event, module_prefix="shared/",
            )
            result = _merge_module_results([global_run.result(), shared_run.result()], category="expand")
        result["scope"] = "global_shared"
        return result

    from run.config import user_dir

    users_root = root / "users"
    resolved_users_root = users_root.resolve()
    user_root = user_dir(user, root)
    if _is_link_or_junction(users_root) or _is_link_or_junction(user_root):
        return {
            "status": "failed",
            "category": "expand",
            "scope": "user",
            "user": user,
            "updated": [],
            "failed": [user],
            "errors": [{
                "module": user,
                "reason": "用户目录不能是符号链接或目录联接",
            }],
        }
    try:
        user_root.resolve().relative_to(resolved_users_root)
    except ValueError:
        return {
            "status": "failed",
            "category": "expand",
            "scope": "user",
            "user": user,
            "updated": [],
            "failed": [user],
            "errors": [{
                "module": user,
                "reason": "用户目录解析后越出 users 目录",
            }],
        }
    result = _update_modules(
        user_root / "expand",
        "expand",
        config=config,
        cancel_event=cancel_event,
    )
    result["scope"] = "user"
    result["user"] = user
    return result


def _execute_system_task(
    *,
    root: Path,
    user: str,
    task: dict[str, Any],
    config: dict[str, Any],
    provider_factory: Callable[[dict[str, Any]], Any],
    cancel_event: threading.Event | None,
) -> dict[str, Any]:
    if task.get("exec_mode") != "system":
        raise CronValidationError("system_task 必须使用 system 执行模式")
    action = str(task.get("action") or task.get("task_id") or "")
    if action == "memory_promotion":
        return execute_memory_promotion(
            root,
            user,
            config=config,
            provider_factory=provider_factory,
            cancel_event=cancel_event,
        )
    if action == "memory_fragment_defrag":
        from cron.system_tasks import execute_memory_defrag

        return execute_memory_defrag(root, user, cancel_event=cancel_event)
    if action in {"periodic_scan", "daily_consolidate"}:
        return execute_memory_review(
            root,
            user,
            trigger=action,
            config=config,
            provider_factory=provider_factory,
            cancel_event=cancel_event,
            task_id=str(task.get("task_id") or action),
        )
    if action == "perception_update":
        return _execute_perception_update(
            root,
            config=config,
            cancel_event=cancel_event,
        )
    if action == "expand_update":
        return _execute_expand_update(
            root,
            user,
            config=config,
            cancel_event=cancel_event,
        )
    if action == "session_lifecycle_sweep":
        result = execute_session_sweep(root, user, config=config)
        purge_expired_media_assets(root)
        return result
    raise CronValidationError(f"未注册的系统 cron 动作：{action}")


def execute_cron_task(
    *,
    root: Path,
    user: str,
    task_id: str,
    config: dict[str, Any] | None = None,
    provider_factory: Callable[[dict[str, Any]], Any] = create_provider,
    tool_registry_factory: Callable[[Path, str], ToolRegistry] = discover_tools,
    cancel_event: threading.Event | None = None,
    system_task: dict[str, Any] | None = None,
    transport_registry: Any | None = None,
    default_timeout: float = DEFAULT_AGENT_TIMEOUT_SECONDS,
    on_timeout: Callable[[], None] | None = None,
) -> dict[str, Any]:
    """根据 ``exec_mode`` 领取并执行一个 cron 任务。"""
    cfg = config if config is not None else load_config(user, root)
    if system_task is not None:
        return _execute_system_task(
            root=root,
            user=user,
            task=system_task,
            config=cfg,
            provider_factory=provider_factory,
            cancel_event=cancel_event,
        )
    task = _claim_task(CronStore(root, user), task_id)
    return _execute_claimed_task(
        root=root,
        user=user,
        task=task,
        config=cfg,
        provider_factory=provider_factory,
        tool_registry_factory=tool_registry_factory,
        cancel_event=cancel_event,
        transport_registry=transport_registry,
        default_timeout=default_timeout,
        on_timeout=on_timeout,
    )


def execute_subagent_task(
    *,
    root: Path,
    user: str,
    task_id: str,
    config: dict[str, Any] | None = None,
    provider_factory: Callable[[dict[str, Any]], Any] = create_provider,
    cancel_event: threading.Event | None = None,
) -> dict[str, Any]:
    """显式执行 subagent 模式任务，并拒绝其他模式。"""
    store = CronStore(root, user)
    task = store.read(task_id)
    if task.get("exec_mode") != "subagent":
        raise CronValidationError(f"任务 {task_id} 不是 subagent 执行模式")
    cfg = config if config is not None else load_config(user, root)
    return _execute_claimed_task(
        root=root,
        user=user,
        task=_claim_task(store, task_id),
        config=cfg,
        provider_factory=provider_factory,
        tool_registry_factory=discover_tools,
        cancel_event=cancel_event,
    )


def execute_function_task(
    *,
    root: Path,
    user: str,
    task_id: str,
    config: dict[str, Any] | None = None,
    provider_factory: Callable[[dict[str, Any]], Any] = create_provider,
    cancel_event: threading.Event | None = None,
) -> dict[str, Any]:
    """显式执行 function 模式任务，并拒绝其他模式。"""
    store = CronStore(root, user)
    task = store.read(task_id)
    if task.get("exec_mode") != "function":
        raise CronValidationError(f"任务 {task_id} 不是 function 执行模式")
    cfg = config if config is not None else load_config(user, root)
    return _execute_claimed_task(
        root=root,
        user=user,
        task=_claim_task(store, task_id),
        config=cfg,
        provider_factory=provider_factory,
        tool_registry_factory=discover_tools,
        cancel_event=cancel_event,
    )
