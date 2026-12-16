"""Durable per-user metadata for managed Shell background jobs."""

from __future__ import annotations

import logging
from pathlib import Path
import time
from typing import Any, Callable
import uuid

from run.history import index_lock
from run.infra import (
    process_identity_matches,
    process_snapshot,
    terminate_pid_tree,
)
from run.tools.background_job_files import (
    BACKGROUND_JOB_RETENTION_SECONDS,
    JOB_ACTIVE_STATUSES,
    JOB_SCHEMA_VERSION as JOB_SCHEMA_VERSION,
    JOB_TERMINAL_STATUSES,
    MAX_BACKGROUND_JOB_RECORDS_PER_USER,
    _atomic_json,
    _cleanup_background_jobs,
    _exit_unverified,
    _iter_job_records,
    _jobs_dir,
    _legacy_web_binding,
    _now,
    _parse_timestamp,
    _read_record,
    _storage_bytes,
    _validate_job_id,
    job_paths,
    required_shell_state as required_shell_state,
)
from run.tools.shell_policy import SHELL_BACKGROUND_CAP, SHELL_DEFAULT_CAP, SHELL_HEARTBEAT_INTERVAL


FOREGROUND_HANDOFF = "foreground_handoff"
MAX_BACKGROUND_JOB_RECORD_BYTES = 128 * 1024
MAX_ACTIVE_BACKGROUND_JOBS_PER_USER = 8
MAX_BACKGROUND_JOB_STORAGE_BYTES = 256 * 1024 * 1024
BACKGROUND_JOB_RECONCILE_GRACE_SECONDS = 30.0
_RUN_STOP_ESCALATION_SECONDS = 1.0
MAX_BACKGROUND_JOB_LOG_BYTES = 16 * 1024 * 1024
HEARTBEAT_LOST = "background_heartbeat_lost"


def web_shell_sessions(root: Path, user: str) -> set[str]:
    return {record["session_id"] for _, record in _iter_job_records(_jobs_dir(root, user, create=False))
            if record.get("source") == "web" and record.get("user") == user
            and record.get("session_id") and record.get("notification_enabled")
            and required_shell_state(record, expects_receipt=_legacy_web_binding(record))}


def _stale_active_job_ids(
    records: list[tuple[Path, dict[str, Any]]],
    *,
    now: float | None = None,
) -> list[str]:
    """Return old active records that are safe to reconcile outside the lock.

    A fresh ``starting`` record is deliberately left alone: another process may
    still be launching its detached worker and registering the worker identity.
    """

    current_time = time.time() if now is None else float(now)
    cutoff = current_time - BACKGROUND_JOB_RECONCILE_GRACE_SECONDS
    result: list[str] = []
    for _, record in records:
        if (record.get("owner_kind") == FOREGROUND_HANDOFF
                or record.get("status") not in JOB_ACTIVE_STATUSES):
            continue
        if record.get("status") == "running" and record.get("heartbeat_interval_seconds"):
            if not background_reconcile_due(record, now=current_time):
                continue
        else:
            updated_at = _parse_timestamp(record.get("updated_at")) or _parse_timestamp(record.get("started_at"))
            if updated_at is not None and updated_at > cutoff:
                continue
        try:
            result.append(_validate_job_id(record.get("job_id")))
        except ValueError:
            continue
    return result


def _reconcile_stale_jobs(root: Path, user: str, directory: Path) -> None:
    with index_lock(root, user):
        _cleanup_background_jobs(directory)
        stale_active = _stale_active_job_ids(_iter_job_records(directory))
    # Reconciliation can inspect and stop a legacy worker. Do it outside the
    # directory lock; reserving a slot still requires a fresh check under it.
    for job_id in stale_active:
        try:
            reconcile_background_job(root, user, job_id)
        except (KeyError, OSError, RuntimeError, ValueError):
            continue


def _require_active_job_slot(directory: Path) -> None:
    active_count = sum(
        1 for _, record in _iter_job_records(directory) if record.get("status") in JOB_ACTIVE_STATUSES
    )
    if active_count >= MAX_ACTIVE_BACKGROUND_JOBS_PER_USER:
        raise ValueError("后台活动作业数量已达到用户上限")


def prepare_background_job(
    root: Path,
    user: str,
    *,
    source: str = "",
    session_id: str = "",
    working_dir: str,
    shell_type: str,
    command_digest: str,
    timeout_seconds: float | None = None,
    ownership: dict[str, Any] | None = None,
    completion_mode: str = "required",
    label: str = "",
    heartbeat: bool = False,
) -> tuple[dict[str, Any], dict[str, Path]]:
    if completion_mode not in {"required", "detached"}:
        raise ValueError("completion_mode 必须是 required/detached")
    if heartbeat and completion_mode != "required":
        raise ValueError("带心跳的作业必须绑定当前回合等待结果")
    from run.infra import diagnostic_text
    ownership = dict(ownership or {})
    if heartbeat and not (source and session_id and ownership.get("root_task_id")):
        raise ValueError("托管长作业没有可等待的对话回合")
    job_id = f"job_{uuid.uuid4().hex}"
    paths = job_paths(root, user, job_id)
    now = _now()
    limit = SHELL_BACKGROUND_CAP if heartbeat else SHELL_DEFAULT_CAP
    normalized_timeout = (
        max(1.0, min(float(timeout_seconds), limit))
        if timeout_seconds is not None
        else None
    )
    record: dict[str, Any] = {
        "schema_version": JOB_SCHEMA_VERSION,
        "job_id": job_id,
        "user": user,
        "source": str(source or ""),
        "session_id": str(session_id or ""),
        "status": "starting",
        "pid": 0,
        "process_started_at": "",
        "process_name": "",
        "worker_pid": 0,
        "worker_started_at": "",
        "started_at": now,
        "updated_at": now,
        "finished_at": "",
        "timeout_seconds": normalized_timeout,
        "deadline_at": (
            time.time() + normalized_timeout
            if normalized_timeout is not None
            else None
        ),
        "exit_code": None,
        "cancel_requested": False,
        "timeout_requested": False,
        "stop_reason": "",
        "error": None,
        "working_dir": str(working_dir),
        "shell_type": str(shell_type),
        "command_digest": str(command_digest),
        "stdout_path": str(paths["stdout"]),
        "stderr_path": str(paths["stderr"]),
        "root_task_id": str((ownership or {}).get("root_task_id") or ""),
        "owner_task_id": str((ownership or {}).get("owner_task_id") or ""),
        "notification_enabled": bool(ownership and source and session_id),
        "notification_handled": False,
        "completion_mode": completion_mode,
        "label": diagnostic_text(label)[:160],
        **({"heartbeat_interval_seconds": SHELL_HEARTBEAT_INTERVAL, "last_heartbeat_at": ""} if heartbeat else {}),
        **{key: ownership[key] for key in (
            "cardstream_integration_id", "cardstream_generation", "cardstream_meter_key",
            "original_call", "tool_call_id", "original_execution_id",
        ) if key in ownership},
    }
    directory = paths["record"].parent
    _reconcile_stale_jobs(root, user, directory)
    with index_lock(root, user):
        _bind_job_owner(root, user, record)
        _cleanup_background_jobs(directory)
        _require_active_job_slot(directory)
        reserved = MAX_BACKGROUND_JOB_LOG_BYTES * 2
        if _storage_bytes(directory) + reserved > MAX_BACKGROUND_JOB_STORAGE_BYTES:
            raise ValueError("后台作业日志空间已达到用户上限，请先清理历史作业")
        _atomic_json(paths["record"], record)
    return record, paths


def _bind_job_owner(root: Path, user: str, record: dict[str, Any]) -> None:
    """Runs under the same cross-process index lock as Web retirement."""
    source, sid, task_id = record["source"], record["session_id"], record["owner_task_id"]
    root_task_id = record["root_task_id"]
    task = None
    web_required = source == "web" and record["completion_mode"] == "required"
    if root_task_id:
        from run.agents import TaskLedger
        parent = TaskLedger(root, user).peek(root_task_id, source, sid)
        if parent and (parent.get("status") == "cancelling" or
                       parent.get("requested_finish_status") == "cancelled"):
            from run.cards import CardConflictError
            raise CardConflictError("所属回合已停止，不能登记新后台作业")
    if task_id and (not record.get("cardstream_integration_id") or web_required):
        from run.agents import TaskLedger
        task = TaskLedger(root, user).peek(task_id, source, sid)
        if task and not record.get("cardstream_integration_id"):
            for key in ("cardstream_integration_id", "cardstream_generation", "cardstream_meter_key"):
                record[key] = task.get(key, "")
    if not web_required or not record.get("cardstream_integration_id"):
        return
    from run.cards import CardConflictError, CardStore, IntegrationStore
    child_live = False
    if task_id:
        child_live = bool(task and task.get("root_task_id") == record["root_task_id"]
                          and task.get("cardstream_integration_id") == record["cardstream_integration_id"]
                          and task.get("cardstream_generation") == record.get("cardstream_generation")
                          and (task.get("execution_live") or task.get("status") == "running"))
        if not child_live:
            raise CardConflictError("子任务已退出或归属已改变，不能登记后台作业")
    IntegrationStore(CardStore(root, user), source, sid, record["cardstream_integration_id"]).require_dependency_owner(
        record.get("cardstream_generation"), tool_call_id=record.get("tool_call_id", ""), child_live=child_live,
    )


def write_job_request(path: Path, payload: dict[str, Any]) -> None:
    _atomic_json(path, payload)


def background_job_visible(root: Path, user: str, record: dict[str, Any]) -> bool:
    if record.get("owner_kind") != FOREGROUND_HANDOFF:
        return True
    from run.tools.foreground_handoff import find_handoff_receipt
    return record.get("user") == user and find_handoff_receipt(
        root, user, record["source"], record["session_id"],
        record["cardstream_integration_id"], record["cardstream_generation"],
        record["execution_id"], job_id=record["job_id"],
    ) is not None


def read_background_job(root: Path, user: str, job_id: str) -> dict[str, Any]:
    paths = job_paths(root, user, job_id)
    # Atomic replace gives readers a complete snapshot without a write lock.
    record = _read_record(paths["record"])
    if record.get("owner_kind") == FOREGROUND_HANDOFF and (
        record.get("job_id") != paths["record"].stem or not background_job_visible(root, user, record)
    ):
        raise KeyError("后台作业不存在")
    return record


def assert_background_job_access(
    record: dict[str, Any],
    *,
    source: str = "",
    session_id: str = "",
) -> None:
    expected_source = str(record.get("source") or "")
    expected_session = str(record.get("session_id") or "")
    actual_source = str(source or "")
    actual_session = str(session_id or "")
    if expected_source and expected_source != actual_source:
        raise KeyError("后台作业不存在")
    if expected_session and expected_session != actual_session:
        raise KeyError("后台作业不存在")


def update_background_job(
    root: Path,
    user: str,
    job_id: str,
    mutator: Callable[[dict[str, Any]], dict[str, Any]],
    *,
    expected: dict[str, Any] | None = None,
) -> dict[str, Any]:
    paths = job_paths(root, user, job_id)
    with index_lock(root, user):
        current = _read_record(paths["record"])
        if expected is not None and current != expected:
            return current
        rendered = mutator(dict(current))
        if not isinstance(rendered, dict):
            raise TypeError("后台作业 mutator 必须返回对象")
        if current.get("status") not in JOB_ACTIVE_STATUSES and rendered.get("status") != current.get("status"):
            raise ValueError("后台作业终态不可变，拒绝状态复活")
        if rendered.get("status") in JOB_TERMINAL_STATUSES:
            rendered.pop("_terminal_control", None)
        rendered["schema_version"] = JOB_SCHEMA_VERSION
        rendered["job_id"] = job_id
        rendered["user"] = user
        rendered["updated_at"] = _now()
        _atomic_json(paths["record"], rendered)
    # The job file is the execution fact. Publishing its history happens after
    # releasing the directory lock, and can be repaired without re-execution.
    return publish_background_result(root, user, rendered)


def publish_background_result(root: Path, user: str, record: dict[str, Any]) -> dict[str, Any]:
    if (record.get("status") not in JOB_TERMINAL_STATUSES
            or (record.get("completion_mode") == "detached" and not (
                record.get("run_stop_requested")
            ))
            or not record.get("cardstream_integration_id")
            or record.get("card_result_seq")
            or _exit_unverified(record)):
        return record
    from run.tools.background_notifications import persist_shell_result
    try:
        seq = persist_shell_result(root, user, record)
        changes = {"card_result_seq": seq, "card_result_error_type": ""}
    except Exception as error:
        logging.getLogger(__name__).exception("后台 Shell 结果卡提交失败：%s", record["job_id"])
        changes = {"card_result_error_type": type(error).__name__}
    path = job_paths(root, user, record["job_id"])["record"]
    with index_lock(root, user):
        current = _read_record(path)
        # Another publisher may already have committed the same event.
        if not current.get("card_result_seq"):
            current.update(changes)
            _atomic_json(path, current)
        return current


def _identity_alive(record: dict[str, Any], *, prefix: str = "") -> tuple[bool, dict[str, Any]]:
    if prefix:
        pid_key = f"{prefix}pid"
        started_key = f"{prefix}started_at"
        name_key = f"{prefix}name"
    else:
        pid_key = "pid"
        started_key = "process_started_at"
        name_key = "process_name"
    try:
        pid = int(record.get(pid_key) or 0)
    except (TypeError, ValueError):
        return False, {
            "pid": 0,
            "exists": False,
            "query_status": "invalid_pid",
            "identity_match": False,
        }
    if pid <= 0:
        return False, {"pid": pid, "exists": False, "query_status": "not_started"}
    snapshot = process_snapshot(pid)
    expected_started = str(record.get(started_key) or "").strip()
    expected_name = str(record.get(name_key) or "").strip()
    matched = process_identity_matches(
        snapshot,
        process_started_at=expected_started,
        process_name=expected_name,
    )
    # A persisted PID is safe to treat as live only when its creation time is
    # available and matches.  A name-only or identity-less record is unknown,
    # never a basis for a destructive operation.
    safe_alive = bool(snapshot.get("exists") and expected_started and matched is True)
    if snapshot.get("exists") and not expected_started:
        matched = None
    return safe_alive, {
        **snapshot,
        "identity_match": matched,
        "identity_strong": bool(expected_started),
    }


def _identity_unknown(snapshot: dict[str, Any]) -> bool:
    return bool(
        snapshot.get("exists")
        and (
            snapshot.get("identity_match") is None
            or snapshot.get("identity_strong") is not True
        )
    )


def _deadline_expired(record: dict[str, Any], *, now: float | None = None) -> bool:
    raw = record.get("deadline_at")
    if raw in (None, ""):
        return False
    try:
        deadline = float(raw)
    except (TypeError, ValueError, OverflowError):
        return False
    current_time = time.time() if now is None else float(now)
    return current_time >= deadline


def _heartbeat_expired(record: dict[str, Any], now: float) -> bool:
    interval = record.get("heartbeat_interval_seconds")
    if record.get("status") != "running" or not interval:
        return False
    stamp = _parse_timestamp(record.get("last_heartbeat_at")) or _parse_timestamp(record.get("started_at"))
    return stamp is not None and now - stamp > interval + BACKGROUND_JOB_RECONCILE_GRACE_SECONDS


def _heartbeat_recheck_due(record: dict[str, Any], now: float) -> bool:
    checked = _parse_timestamp(record.get("heartbeat_probe_at"))
    return checked is None or now - checked >= BACKGROUND_JOB_RECONCILE_GRACE_SECONDS


def background_reconcile_due(record: dict[str, Any], *, now: float | None = None) -> bool:
    now = time.time() if now is None else now
    if _deadline_expired(record, now=now) or _run_stop_escalation_due(record, now):
        return True
    if record.get("status") == "running" and record.get("heartbeat_interval_seconds"):
        return _heartbeat_expired(record, now) and _heartbeat_recheck_due(record, now)
    updated = _parse_timestamp(record.get("updated_at"))
    return updated is not None and now - updated > BACKGROUND_JOB_RECONCILE_GRACE_SECONDS


def _run_stop_escalation_due(record: dict[str, Any], now: float) -> bool:
    if (record.get("status") != "cancelling" or not record.get("run_stop_requested")
            or record.get("stop_escalated") or record.get("owner_kind") == FOREGROUND_HANDOFF):
        return False
    updated = _parse_timestamp(record.get("updated_at"))
    return updated is not None and now - updated >= _RUN_STOP_ESCALATION_SECONDS


def _terminate_known_identity(
    record: dict[str, Any],
    snapshot: dict[str, Any],
    *,
    prefix: str = "",
    force: bool = False,
) -> bool:
    if snapshot.get("identity_match") is not True:
        return False
    if snapshot.get("identity_strong") is not True:
        return False
    pid_key = f"{prefix}pid" if prefix else "pid"
    started_key = f"{prefix}started_at" if prefix else "process_started_at"
    name_key = f"{prefix}name" if prefix else "process_name"
    try:
        pid = int(record.get(pid_key) or 0)
    except (TypeError, ValueError):
        return False
    if pid <= 0:
        return False
    try:
        return bool(
            terminate_pid_tree(
                pid,
                expected_process_started_at=str(record.get(started_key) or ""),
                expected_process_name=str(record.get(name_key) or ""),
                **({"force": True} if force else {}),
            )
        )
    except (OSError, ValueError):
        return False


def _settle_identity_unknown(
    record: dict[str, Any],
    *,
    timed_out: bool = False,
) -> dict[str, Any]:
    if record.get("status") in JOB_TERMINAL_STATUSES:
        return record
    cancelled = bool(record.get("cancel_requested")) and not timed_out
    record["status"] = "cancelled" if cancelled else "failed"
    record["finished_at"] = _now()
    if timed_out:
        record["timeout_requested"] = True
        record["stop_reason"] = "background_timeout_identity_unknown"
        message = "后台作业已超时，但无法确认进程身份，未执行不安全的 PID 终止"
    else:
        record["stop_reason"] = "background_identity_unknown"
        message = "后台作业进程身份无法确认，未执行不安全的 PID 终止"
    record["error"] = {
        "code": "background_identity_unknown",
        "message": message,
    }
    return record


def _record_worker_lost(record: dict[str, Any]) -> dict[str, Any]:
    cancelled = bool(record.get("cancel_requested")) and not record.get("timeout_requested")
    record.update(status="cancelled" if cancelled else "interrupted", finished_at=_now(),
                  stop_reason="cancelled_without_live_process" if cancelled else "background_worker_lost",
                  error=None if cancelled else {"code": "background_worker_lost",
                        "message": "已登记的后台命令及管理进程均已退出；未重放命令"})
    return record


def settle_required_shell_exit(root: Path, user: str, record: dict[str, Any], *, now: float) -> dict[str, Any]:
    """Recover an orphan without enforcing the job deadline or signalling a PID."""
    stamp = _parse_timestamp(record.get("updated_at")) or _parse_timestamp(record.get("started_at"))
    if stamp is None or now - stamp < BACKGROUND_JOB_RECONCILE_GRACE_SECONDS:
        return record
    # Between Popen and identity publication a missing PID says nothing about
    # whether the worker or its command started. Check both stored identities.
    for pid_key, start_key in (("pid", "process_started_at"), ("worker_pid", "worker_started_at")):
        started = record.get(start_key)
        if not started or not record.get(pid_key):
            return record
        try:
            observed = process_snapshot(int(record[pid_key]))
        except (OSError, ValueError, TypeError, OverflowError):
            return record
        if process_identity_matches(observed, process_started_at=started) is not False:
            return record

    def settle(current):
        if current["status"] in JOB_ACTIVE_STATUSES:
            _record_worker_lost(current)
        current["execution_exit_confirmed"] = True
        return current

    return update_background_job(root, user, record["job_id"], settle, expected=record)


def reconcile_background_job(root: Path, user: str, job_id: str) -> dict[str, Any]:
    current = read_background_job(root, user, job_id)
    if current.get("owner_kind") == FOREGROUND_HANDOFF:
        # The original execution still owns the deadline and process tree.
        return current
    if current.get("status") in JOB_TERMINAL_STATUSES:
        return publish_background_result(root, user, current)
    process_alive, process = _identity_alive(current)
    worker_alive, worker = _identity_alive(current, prefix="worker_")
    now = time.time()
    timed_out = _deadline_expired(current, now=now)
    if not timed_out and _heartbeat_expired(current, now):
        if worker_alive:
            if not current.get("heartbeat_probe_at"):
                # Give an otherwise live worker time to publish after a
                # host suspension or a clock jump, before stopping its job.
                return update_background_job(
                    root, user, job_id, lambda record: {**record, "heartbeat_probe_at": _now()},
                    expected=current,
                )
            if not _heartbeat_recheck_due(current, now):
                return current
        # Recheck the persisted heartbeat before any signal. A new heartbeat,
        # job exit or cancellation can win while identities are being checked.
        current = update_background_job(
            root, user, job_id,
            lambda record: {**record, "status": "cancelling", "stop_reason": HEARTBEAT_LOST},
            expected=current,
        )
        if current.get("stop_reason") != HEARTBEAT_LOST or current.get("status") != "cancelling":
            return current
    heartbeat_lost = current.get("stop_reason") == HEARTBEAT_LOST
    if timed_out or heartbeat_lost:
        reason = "background_timeout" if timed_out else HEARTBEAT_LOST
        message = "后台作业超过截止时间" if timed_out else "后台管理进程未按期更新心跳"
        _terminate_known_identity(current, process)
        _terminate_known_identity(current, worker, prefix="worker_")
        process_alive, process = _identity_alive(current)
        worker_alive, worker = _identity_alive(current, prefix="worker_")
        still_live = process_alive or worker_alive
        if not still_live and (_identity_unknown(process) or _identity_unknown(worker)):
            return update_background_job(
                root,
                user,
                job_id,
                lambda record: _settle_identity_unknown(record, timed_out=timed_out),
            )

        def settle_stop(record: dict[str, Any]) -> dict[str, Any]:
            if record.get("status") in JOB_TERMINAL_STATUSES:
                return record
            record["status"] = "cancelling" if still_live else "failed"
            if not still_live:
                record["finished_at"] = _now()
            record["timeout_requested"] = timed_out
            record["stop_reason"] = reason
            record["error"] = {"code": reason, "message": message + ("，正在终止" if still_live else "")}
            return record

        if not still_live and _needs_web_exit_evidence(current, process, worker):
            return current
        return update_background_job(root, user, job_id, settle_stop, expected=current)
    if process_alive and _run_stop_escalation_due(current, now):
        escalate = False

        def claim(record):
            nonlocal escalate
            escalate = True
            return {**record, "stop_escalated": True}

        current = update_background_job(root, user, job_id, claim, expected=current)
        if escalate:
            # Only the recorded command is targeted. Its manager can still save output.
            _terminate_known_identity(current, process, force=True)
        return current
    if process_alive or worker_alive:
        return {
            **current,
            "observation": {"process": process, "worker": worker},
        }

    if _identity_unknown(process) or _identity_unknown(worker):
        return update_background_job(
            root,
            user,
            job_id,
            _settle_identity_unknown,
        )

    if _needs_web_exit_evidence(current, process, worker):
        return current
    return update_background_job(root, user, job_id, _record_worker_lost, expected=current)


def _needs_web_exit_evidence(record, *snapshots):
    if not (record.get("run_stop_requested") or (
        record.get("source") == "web" and record.get("completion_mode") == "required"
        and record.get("cardstream_integration_id")
    )):
        return False
    for snapshot, key in zip(snapshots, ("process_started_at", "worker_started_at")):
        if not record.get(key) or process_identity_matches(snapshot, process_started_at=record[key]) is not False:
            return True
    return False


def cancel_background_job(
    root: Path, user: str, job_id: str, *, request_only: bool = False, run_stop: bool = False,
) -> dict[str, Any]:
    current = read_background_job(root, user, job_id)
    if current.get("status") in JOB_TERMINAL_STATUSES:
        return current

    def request(record: dict[str, Any]) -> dict[str, Any]:
        if record.get("status") not in JOB_TERMINAL_STATUSES:
            record["status"] = "cancelling"
            record["cancel_requested"] = True
            record["stop_reason"] = "user_cancel"
            if run_stop:
                record["run_stop_requested"] = True
        return record

    if current.get("owner_kind") == FOREGROUND_HANDOFF:
        def request_owner_stop(record: dict[str, Any]) -> dict[str, Any]:
            if record.get("status") in JOB_ACTIVE_STATUSES:
                record["cancel_requested"] = True
                if run_stop:
                    record.update(status="cancelling", run_stop_requested=True)
            return record

        return update_background_job(root, user, current["job_id"], request_owner_stop)

    current = update_background_job(root, user, job_id, request)
    if request_only:
        return current
    alive, snapshot = _identity_alive(current)
    if alive and snapshot.get("identity_match") is True:
        # Re-check immediately before the destructive PID operation.  A missing
        # or indeterminate identity is never sufficient to kill a persisted PID.
        latest = process_snapshot(int(current.get("pid") or 0))
        latest_match = process_identity_matches(
            latest,
            process_started_at=str(current.get("process_started_at") or ""),
            process_name=str(current.get("process_name") or ""),
        )
        if latest_match is True and str(current.get("process_started_at") or "").strip():
            terminate_pid_tree(
                int(current.get("pid") or 0),
                expected_process_started_at=str(
                    current.get("process_started_at") or ""
                ),
                expected_process_name=str(current.get("process_name") or ""),
            )
    return reconcile_background_job(root, user, job_id)


def public_background_job(
    record: dict[str, Any], *, root: Path | None = None
) -> dict[str, Any]:
    allowed = (
        "job_id",
        "status",
        "pid",
        "process_started_at",
        "process_name",
        "started_at",
        "updated_at",
        "finished_at",
        "root_task_id",
        "owner_task_id",
        "label",
        "completion_mode",
        "notification_handled",
        "notification_enabled",
        "output_tail",
        "output_tail_complete",
        "exit_code",
        "cancel_requested",
        "timeout_requested",
        "stop_reason",
        "error",
        "shell_type",
        "timeout_seconds",
        "deadline_at",
        "heartbeat_interval_seconds",
        "last_heartbeat_at",
        "observation",
    )
    result = {key: record.get(key) for key in allowed if key in record}
    if record.get("pty"):
        result.update({k: record.get(k) for k in ("pty", "cols", "rows", "next_sequence", "output_cursor")})
    if record.get("status") == "running" and record.get("owner_kind") != FOREGROUND_HANDOFF:
        if record.get("pty"):
            last = str(record.get("terminal_window") or "").rstrip()[-100:]
            result["possible_input_prompt"] = last.endswith((":", "：", "?", "？", ">", "[y/N]", "[Y/n]"))
        stamp = record.get("last_output_at") or _parse_timestamp(record.get("started_at"))
        if stamp:
            seconds = max(0, int(time.time() - stamp))
            result.update(silent_seconds=seconds, silent=seconds >= 10,
                          last_output_at=record.get("last_output_at"))
    if record.get("owner_kind") == FOREGROUND_HANDOFF and record.get("status") in JOB_TERMINAL_STATUSES:
        result["output"] = record["output"]
        result["output_truncated"] = record["output_truncated"]
    if root is not None:
        base = root.resolve()
        for key in ("working_dir", "stdout_path", "stderr_path"):
            value = record.get(key)
            if not value:
                continue
            try:
                resolved = Path(str(value)).resolve(strict=False)
                relative = resolved.relative_to(base)
            except (OSError, ValueError):
                continue
            result[key] = relative.as_posix()
    return result


__all__ = [
    "BACKGROUND_JOB_RETENTION_SECONDS",
    "JOB_ACTIVE_STATUSES",
    "JOB_TERMINAL_STATUSES",
    "MAX_ACTIVE_BACKGROUND_JOBS_PER_USER",
    "MAX_BACKGROUND_JOB_LOG_BYTES",
    "MAX_BACKGROUND_JOB_RECORDS_PER_USER",
    "MAX_BACKGROUND_JOB_STORAGE_BYTES",
    "assert_background_job_access",
    "cancel_background_job",
    "job_paths",
    "prepare_background_job",
    "public_background_job",
    "read_background_job",
    "reconcile_background_job",
    "update_background_job",
    "write_job_request",
]
