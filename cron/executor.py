"""Cron 三路执行适配器：主智能体、内部子代理和注册函数。"""

from __future__ import annotations

import json
import logging
import uuid
import threading
import time
from concurrent.futures import ThreadPoolExecutor, wait
from dataclasses import replace
from datetime import datetime
from run.modules import ModuleSpecError, read_manifest
from pathlib import Path
from typing import Any, Callable

from provider.factory import create_provider
from run.agents import AgentCancelledError, AgentRunner, AgentTimeoutError
from run.config import DEFAULT_AGENT_TIMEOUT_SECONDS, load_config
from run.scheduler import BEIJING, CronConflictError, CronError, CronStore, CronValidationError, now_beijing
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
from run.infra import diagnostic_text
from run.retry import FailureView, raise_if_host_exception
from cron.attempt import AttemptOutcome, AttemptReceipts
from cron.history import record_attempt
from cron.schedule import compute_next_run, is_due, next_retry_at, reconcile_user_edit, user_claim_time
from cron.timeout import cron_cancellation, cron_task_timeout as cron_task_timeout
from cron.system_execution import module_data_signature
from cron.system_tasks import (
    execute_memory_promotion,
    execute_memory_review,
    execute_session_sweep,
)

_ATTEMPTS_LOCK = threading.RLock()
_ACTIVE_ATTEMPTS: dict[tuple[Path, str, str], tuple[str, threading.Event]] = {}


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


def _claim_task(store: CronStore, task_id: str, *, scheduled: bool = False,
                exec_mode: str | None = None) -> dict[str, Any]:
    def _claim(task: dict[str, Any]) -> dict[str, Any]:
        if exec_mode is not None and task["exec_mode"] != exec_mode:
            raise CronValidationError(f"任务 {task_id} 不是 {exec_mode} 执行模式")
        status = task["status"]
        if status not in {"enabled", "retry_wait"} or (
            (scheduled or status == "retry_wait") and not is_due(user_claim_time(task))
        ):
            raise CronConflictError(f"任务 {task_id} 当前状态为 {status!r} 或未到执行时刻，无法领取")
        if status == "retry_wait":
            task["retry_attempts"] += 1
        else:
            task.update(occurrence_id=uuid.uuid4().hex, retry_attempts=0)
            task.pop("last_failure", None)
            task.pop("last_stop_reason", None)
        task["status"] = "running"
        task["attempt_id"] = uuid.uuid4().hex
        task["latest_run_at"] = now_beijing()
        task["retry_at"] = ""
        return task

    return store.update(task_id, _claim)


def cancel_user_task(root: Path, user: str, task_id: str) -> tuple[dict[str, Any], bool]:
    """Request a stop without releasing the claim before the worker exits."""
    store = CronStore(root, user)
    with _ATTEMPTS_LOCK:
        task = store.read(task_id)
        if task["status"] == "running":
            active = _ACTIVE_ATTEMPTS.get((store.root, user, task_id))
            if active is None or active[0] != task.get("attempt_id"):
                raise CronConflictError("无法确认当前执行归属，不能取消运行中的任务")
            active[1].set()
            return task, True
        if task["status"] == "cancelled":
            return task, False
        if task["status"] not in {"enabled", "paused", "retry_wait"}:
            raise CronConflictError("定时任务已结束，不能取消")
        return store.update(
            task_id, lambda item: reconcile_user_edit(item, {**item, "status": "cancelled"}),
            require_idle=True,
        ), False


def _finish_task(
    store: CronStore, task: dict[str, Any], outcome: AttemptOutcome, *,
    cancel_event: threading.Event | None, manual_cancel: threading.Event,
) -> tuple[dict[str, Any], AttemptOutcome]:
    task_id = task["task_id"]

    def _finish(current: dict[str, Any]) -> dict[str, Any]:
        nonlocal outcome
        if current["status"] != "running" or current.get("attempt_id") != task["attempt_id"]:
            raise CronError("执行代际已变化，拒绝旧 attempt 写终态")
        if manual_cancel.is_set():
            outcome = outcome.with_stop("cancelled")
        elif cancel_event is not None and cancel_event.is_set():
            outcome = outcome.with_stop(getattr(cancel_event, "stop_reason", "cancelled"))
        finished = datetime.now(BEIJING)
        current["latest_run_at"] = finished.isoformat()
        if outcome.status != "completed":
            retryable = outcome.can_retry(current)
            allowed = current["retry_max_retries"] > current["retry_attempts"]
            current["last_failure"] = outcome.summary(
                occurred_at=current["latest_run_at"], retryable=retryable,
                exhausted=retryable and not allowed and current["retry_max_retries"] > 0,
            )
            if outcome.reason:
                current["last_stop_reason"] = outcome.reason
            else:
                current.pop("last_stop_reason", None)
            if retryable and allowed:
                current.update(status="retry_wait", retry_at=next_retry_at(current, finished))
            elif outcome.unconfirmed:
                current.update(status="paused", next_run_at="", last_stop_reason="interrupted_pending_confirmation")
            else:
                terminal = outcome.status if outcome.status in {"timed_out", "cancelled"} else "failed"
                current["status"] = terminal
                if terminal != "failed" or current["retry_max_retries"]:
                    current["next_run_at"] = ""
            return current
        current.pop("last_stop_reason", None)
        current.pop("last_failure", None)
        current.update(retry_attempts=0, successful_runs=current["successful_runs"] + 1)
        max_runs = current.get("max_runs")
        done = current["type"] == "once" or (max_runs is not None and current["successful_runs"] >= max_runs)
        when = "" if done else compute_next_run(current, after=finished)
        current.update(status="enabled" if when else "completed", next_run_at=when)
        return current

    with _ATTEMPTS_LOCK:
        result = store.update(task_id, _finish)
    return result, outcome


def _execute_claimed_task(
    *,
    root: Path,
    user: str,
    task: dict[str, Any],
    config: dict[str, Any] | None,
    provider_factory: Callable[[dict[str, Any]], Any],
    tool_registry_factory: Callable[[Path, str], ToolRegistry],
    cancel_event: threading.Event | None,
    manual_cancel: threading.Event,
    transport_registry: Any | None = None,
    default_timeout: float = DEFAULT_AGENT_TIMEOUT_SECONDS,
    on_timeout: Callable[[], None] | None = None,
) -> dict[str, Any]:
    store = CronStore(root, user)
    started_at = datetime.fromisoformat(task["latest_run_at"])
    started = time.monotonic()
    receipts = AttemptReceipts()
    outcome = AttemptOutcome("failed")
    failure: Exception | None = None
    stopped = None
    try:
        config = config if config is not None else load_config(user, root)
        timeout = cron_task_timeout(task, config, default_timeout=default_timeout)
        with cron_cancellation(cancel_event, timeout, manual_cancel=manual_cancel, on_timeout=on_timeout) as stopped:
            if not stopped.is_set():
                outcome = _run_user_attempt(
                    root=root, user=user, task=task, config=config, provider_factory=provider_factory,
                    tool_registry_factory=tool_registry_factory, cancel_event=stopped,
                    transport_registry=transport_registry, receipts=receipts,
                )
    except Exception as exc:
        raise_if_host_exception(exc)
        failure = exc
        outcome = AttemptOutcome.exception(exc)
    if outcome.unconfirmed or (receipts.unconfirmed and outcome.status != "completed"):
        outcome = replace(outcome, status="failed" if outcome.status == "completed" else outcome.status,
                          unconfirmed=True)
    if stopped is not None and stopped.is_set():
        outcome = replace(outcome, unconfirmed=outcome.unconfirmed or receipts.unconfirmed)
        outcome = outcome.with_stop(getattr(stopped, "stop_reason", "cancelled"))
    if receipts.send_unconfirmed:
        outcome = replace(outcome, status="failed" if outcome.status == "completed" else outcome.status,
                          failure=FailureView(category="delivery", code="send_unconfirmed", phase="tool",
                                              retryable=False, retryable_origin="declared"))
    result, outcome = _finish_task(store, task, outcome,
        cancel_event=stopped if stopped is not None else cancel_event, manual_cancel=manual_cancel)
    record_attempt(root, user, task, result, outcome.status, started_at, round((time.monotonic() - started) * 1000))
    if outcome.status == "timed_out":
        failure = TimeoutError("定时任务执行超时")
    if failure is not None:
        result["_execution_error"] = {
            "type": type(failure).__name__,
            "message": diagnostic_text(str(failure))[:1000],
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
    receipts: AttemptReceipts,
) -> AttemptOutcome:
    task_id = task["task_id"]
    exec_mode = task.get("exec_mode", "agent")
    if exec_mode == "subagent":
        name, input_data = _parse_subagent_prompt(task["prompt"])
        subagent_task_id = f"agent-task-{task['attempt_id']}"
        task["_root_execution_id"] = subagent_task_id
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
                task_id=subagent_task_id,
                event_callback=receipts.observe,
            )
        except (AgentCancelledError, AgentTimeoutError) as exc:
            if exc.completion_future is not None:
                wait((exc.completion_future,))
            raise
        return AttemptOutcome("completed")
    if exec_mode == "function":
        result = _execute_internal_function(
            _parse_function_prompt(task["prompt"]),
            root=root,
            user=user,
            config=config,
            provider_factory=provider_factory,
            cancel_event=cancel_event,
        )
        return AttemptOutcome.result(result, function=True)
    background_session_id = new_conversation_id()
    background_source = f"background:cron:{task_id}"
    root_execution_id = f"main-task-{uuid.uuid4().hex}"
    task["_root_execution_id"] = root_execution_id
    task["_session_id"] = background_session_id
    request_payload: dict[str, Any] = {
        "user": task["user"],
        "prompt": task["prompt"],
        "source": background_source,
        "session_id": background_session_id,
        "_agent_root_task_id": root_execution_id,
        "_subagent_event_callback": receipts.observe,
    }
    if transport_registry is not None:
        request_payload["_transport_registry"] = transport_registry
    try:
        result = handle_request(
            request_payload,
            root=root,
            provider_factory=provider_factory,
            tool_registry_factory=tool_registry_factory,
            cancel_event=cancel_event,
            event_callback=receipts.observe,
        )
        return AttemptOutcome.result(result)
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
            except Exception as error:
                logging.getLogger(__name__).warning("Cron session rename failed (%s)", type(error).__name__)
            try:
                queue_memory_extraction(
                    root, task["user"], background_source, background_session_id,
                    reason="cron_session_closed",
                )
            finally:
                close_session(root, task["user"], background_source, background_session_id)
        except Exception as error:
            logging.getLogger(__name__).warning("Cron session finalization failed (%s)", type(error).__name__)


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

        return execute_memory_defrag(
            root, user, config=config, provider_factory=provider_factory, cancel_event=cancel_event,
            task_id=str(task.get("task_id") or action),
        )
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
    scheduled: bool = False,
    expected_exec_mode: str | None = None,
) -> dict[str, Any]:
    """根据 ``exec_mode`` 领取并执行一个 cron 任务。"""
    if system_task is not None:
        return _execute_system_task(
            root=root,
            user=user,
            task=system_task,
            config=config if config is not None else load_config(user, root),
            provider_factory=provider_factory,
            cancel_event=cancel_event,
        )
    store = CronStore(root, user)
    key = store.root, user, task_id
    with _ATTEMPTS_LOCK:
        if cancel_event is not None and cancel_event.is_set():
            return {**store.read(task_id), "_not_started": True}
        if key in _ACTIVE_ATTEMPTS:
            raise CronConflictError(f"任务 {task_id} 已有执行，无法领取")
        task = _claim_task(store, task_id, scheduled=scheduled, exec_mode=expected_exec_mode)
        manual_cancel = threading.Event()
        _ACTIVE_ATTEMPTS[key] = task["attempt_id"], manual_cancel
    try:
        return _execute_claimed_task(
            root=root, user=user, task=task, config=config, provider_factory=provider_factory,
            tool_registry_factory=tool_registry_factory, cancel_event=cancel_event, manual_cancel=manual_cancel,
            transport_registry=transport_registry, default_timeout=default_timeout, on_timeout=on_timeout,
        )
    finally:
        with _ATTEMPTS_LOCK:
            del _ACTIVE_ATTEMPTS[key]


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
    return execute_cron_task(root=root, user=user, task_id=task_id, config=config,
                             provider_factory=provider_factory, cancel_event=cancel_event, expected_exec_mode="subagent")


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
    return execute_cron_task(root=root, user=user, task_id=task_id, config=config,
                             provider_factory=provider_factory, cancel_event=cancel_event, expected_exec_mode="function")
