"""File layout, record I/O and retention for managed Shell jobs."""

from __future__ import annotations

from datetime import datetime, timezone
import json
import os
from pathlib import Path
import re
import stat
import time
from typing import Any
import uuid

from run.config import user_dir
from run.infra import replace_with_retry


JOB_SCHEMA_VERSION = 1
JOB_TERMINAL_STATUSES = frozenset({"completed", "failed", "cancelled", "interrupted"})
JOB_ACTIVE_STATUSES = frozenset({"starting", "running", "cancelling"})
MAX_BACKGROUND_JOB_RECORDS_PER_USER = 256
BACKGROUND_JOB_RETENTION_SECONDS = 7 * 24 * 60 * 60
_UNKNOWN_EXIT = {"background_identity_unknown", "background_timeout_identity_unknown"}
_RECORD_READ_RETRY_DELAYS = (0.02, 0.05, 0.1)
_JOB_ID_RE = re.compile(r"^job_[a-f0-9]{32}$")
_REPARSE_POINT = getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400)
_JOB_ARTIFACT_SUFFIXES = (".json", ".request.json", ".stdout.log", ".stderr.log")


def _is_reparse_point(path: Path) -> bool:
    try:
        info = os.lstat(path)
    except FileNotFoundError:
        return False
    except OSError as exc:
        raise ValueError("后台作业目录不可检查") from exc
    return bool(stat.S_ISLNK(info.st_mode)) or bool(
        getattr(info, "st_file_attributes", 0) & _REPARSE_POINT
    )


def _assert_safe_directory_chain(root: Path, user: str) -> Path:
    root = root.resolve()
    users_root = root / "users"
    base = user_dir(user, root)
    for candidate in (users_root, base):
        if _is_reparse_point(candidate):
            raise ValueError("用户目录不能是符号链接或目录联接")
    try:
        resolved_users = users_root.resolve(strict=True)
        resolved_base = base.resolve(strict=True)
        resolved_base.relative_to(resolved_users)
    except (FileNotFoundError, ValueError) as exc:
        raise ValueError("用户目录越出 users 根目录") from exc
    return resolved_base


def _jobs_dir(root: Path, user: str, *, create: bool = True) -> Path:
    base = _assert_safe_directory_chain(root, user)
    directory = base / "runtime" / "background_jobs"
    runtime = base / "runtime"
    if _is_reparse_point(runtime) or _is_reparse_point(directory):
        raise ValueError("后台作业目录不能是符号链接或目录联接")
    if create:
        directory.mkdir(parents=True, exist_ok=True)
    resolved = directory.resolve()
    try:
        resolved.relative_to(base)
    except ValueError as exc:
        raise ValueError("后台作业目录越出用户目录") from exc
    return resolved


def _validate_job_id(job_id: Any) -> str:
    value = str(job_id or "").strip()
    if not _JOB_ID_RE.fullmatch(value):
        raise ValueError("job_id 格式无效")
    return value


def job_paths(root: Path, user: str, job_id: str) -> dict[str, Path]:
    normalized = _validate_job_id(job_id)
    directory = _jobs_dir(root, user)
    return {
        "record": directory / f"{normalized}.json",
        "request": directory / f"{normalized}.request.json",
        "stdout": directory / f"{normalized}.stdout.log",
        "stderr": directory / f"{normalized}.stderr.log",
    }


def _artifact_paths(directory: Path, job_id: str) -> tuple[Path, ...]:
    normalized = _validate_job_id(job_id)
    return tuple(directory / f"{normalized}{suffix}" for suffix in _JOB_ARTIFACT_SUFFIXES)


def _remove_job_artifacts(directory: Path, job_id: str) -> None:
    for path in _artifact_paths(directory, job_id):
        try:
            if path.is_file() or path.is_symlink():
                path.unlink()
        except OSError:
            continue


def _storage_bytes(directory: Path) -> int:
    total = 0
    for path in directory.iterdir():
        try:
            info = os.lstat(path)
        except FileNotFoundError:
            continue
        if stat.S_ISREG(info.st_mode):
            total += max(0, int(info.st_size))
    return total


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _parse_timestamp(value: Any) -> float | None:
    text = str(value or "").strip()
    if not text:
        return None
    try:
        return datetime.fromisoformat(text.replace("Z", "+00:00")).timestamp()
    except (TypeError, ValueError, OverflowError):
        return None


def _job_json(payload: dict[str, Any]) -> str:
    return json.dumps(payload, ensure_ascii=False, indent=2) + "\n"


def _atomic_json(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(f".{path.name}.{uuid.uuid4().hex}.tmp")
    try:
        temporary.write_text(_job_json(payload), "utf-8")
        try:
            os.chmod(temporary, 0o600)
        except OSError:
            pass
        replace_with_retry(temporary, path)
    finally:
        try:
            temporary.unlink(missing_ok=True)
        except OSError:
            pass


def _read_record(path: Path) -> dict[str, Any]:
    attempt = 0
    while True:
        try:
            value = json.loads(path.read_text("utf-8"))
            break
        except FileNotFoundError:
            raise KeyError("后台作业不存在") from None
        except PermissionError as exc:
            # A Windows atomic replacement can briefly deny new read handles.
            # Retry only access failures, never malformed JSON or missing jobs.
            if attempt >= len(_RECORD_READ_RETRY_DELAYS):
                raise RuntimeError("后台作业记录损坏或不可读") from exc
            time.sleep(_RECORD_READ_RETRY_DELAYS[attempt])
            attempt += 1
        except (OSError, UnicodeError, json.JSONDecodeError) as exc:
            raise RuntimeError("后台作业记录损坏或不可读") from exc
    if not isinstance(value, dict) or value.get("schema_version") != JOB_SCHEMA_VERSION:
        raise RuntimeError("后台作业记录版本无效")
    return value


def _iter_job_records(directory: Path) -> list[tuple[Path, dict[str, Any]]]:
    records: list[tuple[Path, dict[str, Any]]] = []
    try:
        candidates = tuple(directory.iterdir())
    except FileNotFoundError:
        return records
    for path in candidates:
        if path.suffix != ".json" or not _JOB_ID_RE.fullmatch(path.stem):
            continue
        try:
            info = os.lstat(path)
        except FileNotFoundError:
            continue
        if not stat.S_ISREG(info.st_mode):
            continue
        try:
            record = _read_record(path)
        except KeyError:  # A collected job disappeared between listing and opening.
            continue
        except RuntimeError as exc:
            raise RuntimeError(f"后台作业索引不可确认：{path.stem}") from exc
        records.append((path, record))
    return records


def _exit_unverified(record):
    return not record.get("execution_exit_confirmed") and (
        record.get("stop_reason") in _UNKNOWN_EXIT or record.get("execution_exit_unverified")
    )


def required_shell_state(record: dict[str, Any], *, expects_receipt: bool = False) -> str:
    if record.get("completion_mode") != "required" and not record.get("run_stop_requested"):
        return ""
    if record.get("source") == "web" and _exit_unverified(record):
        return "owner_unknown"
    if record.get("status") in JOB_ACTIVE_STATUSES:
        return "required_shell"
    if record.get("status") not in JOB_TERMINAL_STATUSES:
        return "owner_unknown"
    if ((expects_receipt or record.get("cardstream_integration_id")) and not record.get("card_result_seq")
            and (record.get("completion_mode") == "required" or record.get("run_stop_requested"))):
        return "result_pending"
    return ""


def _legacy_web_binding(record: dict[str, Any]) -> bool:
    return bool(record.get("source") == "web" and record.get("notification_enabled")
                and (record.get("owner_task_id") or record.get("root_task_id")))


def _job_collectible(record: dict[str, Any]) -> bool:
    return (record.get("status") in JOB_TERMINAL_STATUSES
            and not _exit_unverified(record)
            and not required_shell_state(record, expects_receipt=_legacy_web_binding(record)))


def _cleanup_background_jobs(directory: Path, *, now: float | None = None) -> None:
    current_time = time.time() if now is None else float(now)
    records = _iter_job_records(directory)
    cutoff = current_time - BACKGROUND_JOB_RETENTION_SECONDS
    for _, record in records:
        if not _job_collectible(record):
            continue
        finished_at = _parse_timestamp(record.get("finished_at"))
        if finished_at is not None and finished_at <= cutoff:
            try:
                _remove_job_artifacts(directory, str(record.get("job_id") or ""))
            except ValueError:
                continue

    records = _iter_job_records(directory)
    if len(records) <= MAX_BACKGROUND_JOB_RECORDS_PER_USER:
        return
    terminal = [
        item
        for item in records
        if _job_collectible(item[1])
    ]
    terminal.sort(
        key=lambda item: (
            _parse_timestamp(item[1].get("finished_at"))
            or _parse_timestamp(item[1].get("updated_at"))
            or 0.0
        )
    )
    excess = len(records) - MAX_BACKGROUND_JOB_RECORDS_PER_USER
    for _, record in terminal[:excess]:
        try:
            _remove_job_artifacts(directory, str(record.get("job_id") or ""))
        except ValueError:
            continue
