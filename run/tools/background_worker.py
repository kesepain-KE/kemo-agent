"""Detached worker that owns one managed Shell background command."""

from __future__ import annotations

from datetime import datetime, timezone
import json
import math
from pathlib import Path
import subprocess
import sys
import threading
import time
from typing import Any
from run.tools.background_output import OutputTail
from run.tools.terminal_control import TerminalControl

from run.infra import (
    cancellable_subprocess_kwargs,
    command_environment,
    process_snapshot,
    terminate_process_tree,
)
from run.tools.background_jobs import HEARTBEAT_LOST
from run.tools import (
    JOB_TERMINAL_STATUSES,
    MAX_BACKGROUND_JOB_LOG_BYTES,
    job_paths,
    read_background_job,
    update_background_job,
)


MAX_LOG_BYTES = MAX_BACKGROUND_JOB_LOG_BYTES
_LOG_CHUNK_BYTES = 64 * 1024


def _capture_stream(stream: Any, path: Path, *, max_bytes: int = MAX_LOG_BYTES,
                    tail: OutputTail | None = None, stream_name: str = "stdout") -> None:
    """Drain one child stream while bounding the durable log size."""

    truncated = False
    written = 0
    marker = f"\n...[日志输出已截断，单个流上限 {max_bytes} 字节]...\n".encode(
        "utf-8"
    )
    if len(marker) > max_bytes:
        marker = b"\n...[truncated]...\n"[:max(0, max_bytes)]
    content_limit = max(0, max_bytes - len(marker))
    output = None
    try:
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            output = path.open("wb", buffering=0)
        except (OSError, ValueError):
            # Keep draining the child pipe even when the durable log cannot be
            # opened.  A stopped reader can fill the OS pipe and deadlock the
            # managed process forever.
            output = None
        while True:
            try:
                # BufferedReader.read(size) can wait for an entire 64 KiB or EOF.
                # read1 drains the available pipe data so running jobs stay visible.
                chunk = getattr(stream, "read1", stream.read)(_LOG_CHUNK_BYTES)
            except (OSError, ValueError):
                break
            if not chunk:
                if tail is not None:
                    tail.feed(stream_name, b"")
                break
            if tail is not None:
                tail.feed(stream_name, chunk)
            if output is None:
                continue
            try:
                if written < content_limit:
                    portion = chunk[: content_limit - written]
                    output.write(portion)
                    written += len(portion)
                    if len(portion) < len(chunk):
                        truncated = True
                else:
                    truncated = True
            except (OSError, ValueError):
                try:
                    output.close()
                except (OSError, ValueError):
                    pass
                output = None
        if output is not None and truncated:
            try:
                output.write(marker)
            except (OSError, ValueError):
                pass
    finally:
        if output is not None:
            try:
                output.close()
            except (OSError, ValueError):
                pass


def _load_request(path: Path) -> dict[str, Any]:
    try:
        value = json.loads(path.read_text("utf-8"))
    finally:
        try:
            path.unlink(missing_ok=True)
        except OSError:
            pass
    if not isinstance(value, dict):
        raise ValueError("后台作业请求必须是对象")
    return value


def _finish(
    root: Path,
    user: str,
    job_id: str,
    *,
    exit_code: int | None,
    error_code: str = "",
    exception_type: str = "",
    output_tail: list[str] | None = None,
    output_tail_complete: bool = False,
    activity: dict | None = None,
) -> None:
    def mutate(record: dict[str, Any]) -> dict[str, Any]:
        if record.get("status") in JOB_TERMINAL_STATUSES:
            return record
        timeout_requested = bool(record.get("timeout_requested")) or error_code == (
            "background_timeout"
        )
        cancelled = bool(record.get("cancel_requested")) and not timeout_requested
        failure = HEARTBEAT_LOST if record.get("stop_reason") == HEARTBEAT_LOST else error_code
        record["status"] = (
            "cancelled"
            if cancelled
            else "completed"
            if exit_code == 0 and not failure and not timeout_requested
            else "failed"
        )
        record.update(activity or {})
        record["finished_at"] = datetime.now(timezone.utc).isoformat()
        record["exit_code"] = exit_code
        record["output_tail"] = output_tail or []
        record["output_tail_complete"] = output_tail_complete
        record["stop_reason"] = (
            "user_cancel"
            if cancelled
            else "background_timeout"
            if timeout_requested
            else failure or "process_exit"
        )
        record["error"] = (
            None
            if record["status"] in {"completed", "cancelled"}
            else {
                "code": "background_timeout" if timeout_requested else failure or "background_process_failed",
                "message": "后台命令执行失败",
                **(
                    {"exception_type": str(exception_type)[:160]}
                    if exception_type
                    else {}
                ),
            }
        )
        return record

    update_background_job(root, user, job_id, mutate)


def run(request_path: Path, *, target_env: dict[str, str] | None = None) -> int:
    request = _load_request(request_path)
    if request.get("schema_version") != 1:
        raise ValueError("后台作业请求版本无效")
    root = Path(str(request["root"])).resolve()
    user = str(request["user"])
    job_id = str(request["job_id"])
    current = read_background_job(root, user, job_id)
    if current.get("status") in JOB_TERMINAL_STATUSES:
        return 0
    if current.get("cancel_requested"):
        _finish(root, user, job_id, exit_code=None)
        return 0

    command = request.get("process_command")
    if not isinstance(command, (str, list)):
        raise ValueError("后台作业 process_command 无效")
    if isinstance(command, list) and not all(isinstance(item, str) for item in command):
        raise ValueError("后台作业 process_command 列表无效")
    show_terminal = request.get("show_terminal", False)
    if not isinstance(show_terminal, bool):
        raise ValueError("后台作业 show_terminal 无效")
    cwd = Path(str(request["cwd"])).resolve()
    paths = job_paths(root, user, job_id)
    stdout_path = paths["stdout"]
    stderr_path = paths["stderr"]
    stdout_path.parent.mkdir(parents=True, exist_ok=True)
    deadline_at = current.get("deadline_at")
    try:
        deadline_at = float(deadline_at) if deadline_at is not None else None
        if deadline_at is not None and not math.isfinite(deadline_at):
            raise ValueError("非有限截止时间")
        if current.get("timeout_seconds") is not None and deadline_at is None:
            raise ValueError("限时作业缺少截止时间")
    except (TypeError, ValueError):
        _finish(root, user, job_id, exit_code=None, error_code="background_deadline_invalid")
        return 1

    if deadline_at is not None and time.time() >= deadline_at:
        _finish(root, user, job_id, exit_code=None, error_code="background_timeout")
        return 0

    terminal = request.get("terminal")
    control = None
    process: Any = None
    capture_threads: list[threading.Thread] = []
    tail = OutputTail(terminal=bool(terminal))
    last_published = None
    next_activity = 0.0

    def commit(changes):
        def apply(record):
            if record.get("status") != "running":
                raise ValueError("后台作业已停止")
            return {**record, **changes}
        update_background_job(root, user, job_id, apply)

    heartbeat_interval = current.get("heartbeat_interval_seconds") or 0
    try:
        if terminal:
            if sys.platform == "win32":
                from run.tools.terminal_windows import WindowsTerminal
                process = WindowsTerminal(command, cwd, target_env, **terminal)
            else:
                from run.tools.terminal_posix import PosixTerminal
                process = PosixTerminal(command, cwd, target_env, **terminal)
            tail.feed("stderr", b"")
        else:
            process = subprocess.Popen(
                command,
                shell=bool(request.get("use_shell")),
                cwd=str(cwd),
                env=target_env,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                **cancellable_subprocess_kwargs(show_terminal=show_terminal),
            )
        # Drain immediately, including on identity or startup failures: closing a
        # pseudoconsole with a full output pipe can otherwise block the worker.
        for name, path in (("stdout", stdout_path), ("stderr", stderr_path)):
            stream = getattr(process, name)
            if stream is not None:
                reader = threading.Thread(target=_capture_stream, args=(stream, path),
                                          kwargs={"tail": tail, "stream_name": name}, daemon=True)
                capture_threads.append(reader)
                reader.start()
        if terminal:
            control = TerminalControl(process, lambda: read_background_job(root, user, job_id), commit)
        if deadline_at is not None and time.time() >= deadline_at:
            terminate_process_tree(process)
            _finish(
                root,
                user,
                job_id,
                exit_code=process.returncode,
                error_code="background_timeout",
            )
            return 0
        snapshot = process_snapshot(process.pid)
        if (
            process.poll() is None
            and snapshot.get("exists")
            and not str(snapshot.get("process_started_at") or "").strip()
        ):
            terminate_process_tree(process)
            _finish(
                root,
                user,
                job_id,
                exit_code=process.returncode,
                error_code="background_process_identity_unavailable",
                exception_type="ProcessIdentityUnavailable",
            )
            return 0

        def mark_running(record: dict[str, Any]) -> dict[str, Any]:
            if control and terminal:
                record.update(terminal, pty=True, next_sequence=1, output_cursor=0,
                              _terminal_control=control.endpoint)
                record.pop("stderr_path", None)
            record["pid"] = process.pid
            record["process_started_at"] = str(
                snapshot.get("process_started_at") or ""
            )
            record["process_name"] = str(snapshot.get("process_name") or "")
            if record.get("cancel_requested"):
                record["status"] = "cancelling"
            else:
                record["status"] = "running"
                if heartbeat_interval:
                    record["last_heartbeat_at"] = datetime.now(timezone.utc).isoformat()
            return record

        current = update_background_job(root, user, job_id, mark_running)
        next_heartbeat = time.monotonic() + heartbeat_interval if heartbeat_interval else None
        if current.get("cancel_requested"):
            terminate_process_tree(process)
        if control:
            control.start()
        timed_out = False
        while process.poll() is None:
            current = read_background_job(root, user, job_id)
            if current.get("cancel_requested") or current.get("status") == "cancelling":
                terminate_process_tree(process)
            elif deadline_at is not None and time.time() >= deadline_at:
                timed_out = True
                terminate_process_tree(process)
            elif next_heartbeat is not None and time.monotonic() >= next_heartbeat:
                def beat(record: dict[str, Any]) -> dict[str, Any]:
                    if record.get("status") == "running":
                        record["last_heartbeat_at"] = datetime.now(timezone.utc).isoformat()
                        record.pop("heartbeat_probe_at", None)
                    return record

                update_background_job(root, user, job_id, beat)
                next_heartbeat = time.monotonic() + heartbeat_interval
            try:
                process.wait(timeout=0.1 if terminal else 0.25)
            except subprocess.TimeoutExpired:
                if current.get("status") == "running" and time.monotonic() >= next_activity:
                    activity = tail.activity()
                    if activity["last_output_at"] != last_published:
                        update_background_job(root, user, job_id, lambda item: (
                            {**item, **activity} if item.get("status") == "running" else item
                        ))
                        last_published = activity["last_output_at"]
                    next_activity = time.monotonic() + (0.1 if terminal else 2.0)
                continue
        # The process can exit in the small window between the last poll and
        # the deadline check.  Treat a late observation as a timeout as well;
        # otherwise the same explicit timeout is reported as process_exit on
        # slower CI hosts and the result is nondeterministic.
        if deadline_at is not None and time.time() >= deadline_at:
            timed_out = True
        exit_code = process.returncode
        if terminal:
            process.finish_output()
        for capture_thread in capture_threads:
            capture_thread.join(timeout=2.0)
        for stream in (process.stdout, process.stderr):
            if stream is not None:
                try:
                    stream.close()
                except OSError:
                    pass
        _finish(
            root,
            user,
            job_id,
            exit_code=exit_code,
            error_code="background_timeout" if timed_out else "",
            output_tail=tail.snapshot(),
            activity=tail.activity(),
            output_tail_complete=tail.complete() and all(not thread.is_alive() for thread in capture_threads),
        )
        return 0
    except BaseException as exc:
        if process is not None and process.poll() is None:
            terminate_process_tree(process)
        _finish(
            root,
            user,
            job_id,
            exit_code=(process.returncode if process is not None else None),
            error_code="background_worker_exception",
            exception_type=type(exc).__name__,
            output_tail=tail.snapshot(),
        )
        return 1
    finally:
        if control:
            control.close()
        if terminal and process is not None:
            process.close()


def main(argv: list[str] | None = None) -> int:
    values = list(sys.argv[1:] if argv is None else argv)
    if len(values) == 3 and values[0] == "--collector":
        from cron.collector import run_collector

        return run_collector(Path(values[1]).resolve(), values[2])
    if len(values) != 1 and not (len(values) == 2 and values[1] == "--command-env"):
        return 2
    try:
        target_env = command_environment(json.load(sys.stdin.buffer)) if len(values) == 2 else None
        return run(Path(values[0]).resolve(), target_env=target_env)
    except BaseException:
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
