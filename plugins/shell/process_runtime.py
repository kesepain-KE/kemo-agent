"""Subprocess lifecycle implementation for the shell plugin."""

from __future__ import annotations


import subprocess

from contextlib import contextmanager, nullcontext
from dataclasses import dataclass
from functools import partial
import json
from pathlib import Path
import threading
from typing import Any, Callable
from run.infra import environment_delta
from run.tools import OutputTail, long_shell_job, start_independent_shell

@dataclass(frozen=True)
class ProcessRuntimeDependencies:
    prepare_process_command: Any
    subprocess: Any
    time: Any
    hashlib: Any
    sys: Any
    decode_output: Any
    truncate: Any
    visible_subprocess_kwargs: Any
    hidden_subprocess_kwargs: Any
    cancellable_subprocess_kwargs: Any
    detached_subprocess_kwargs: Any
    terminate_process_tree: Any
    process_snapshot: Any
    prepare_background_job: Any
    write_job_request: Any
    update_background_job: Any
    read_background_job: Any
    cancel_background_job: Any
    reconcile_background_job: Any
    public_background_job: Any


@contextmanager
def _windows_launch_error_mode():
    import ctypes

    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    previous = kernel32.GetThreadErrorMode()
    # Return loader errors to Popen instead of waiting for a system dialog.
    if not kernel32.SetThreadErrorMode(previous | 0x0001, None):  # SEM_FAILCRITICALERRORS
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        yield
    finally:
        kernel32.SetThreadErrorMode(previous, None)


def run_process(
    command: str,
    *,
    cwd: Path,
    env_extra: dict[str, str],
    stdin: str,
    timeout: float,
    is_cancelled: Callable[[], bool] | None,
    shell_type: str = "auto",
    show_terminal: bool = False,
    isolated: bool = False,
    own_shell_group: bool = False,
    report_command_started: Callable[[dict[str, Any]], None] | None = None,
    report_snapshot: Callable[[dict[str, Any]], None] | None = None,
    deps: ProcessRuntimeDependencies,
) -> dict[str, Any]:
    process_command, use_shell, resolved_shell_type, environment = (
        deps.prepare_process_command(
            command,
            shell_type,
            env_extra=env_extra,
            cwd=cwd,
        )
    )
    decode_output = partial(deps.decode_output, shell_type=resolved_shell_type)
    console_options = deps.visible_subprocess_kwargs if show_terminal else deps.hidden_subprocess_kwargs
    input_data = stdin.encode("utf-8") if stdin else None
    if is_cancelled is None:
        try:
            completed = deps.subprocess.run(
                process_command,
                shell=use_shell,
                cwd=str(cwd),
                env=environment,
                input=input_data,
                timeout=timeout,
                capture_output=True,
                **console_options(),
            )
        except deps.subprocess.TimeoutExpired as exc:
            stdout = decode_output(exc.stdout or b"")
            stderr = decode_output(exc.stderr or b"")
            output, truncated = deps.truncate(
                "\n".join(value for value in (stdout, stderr) if value).strip()
            )
            return {
                "ok": False,
                "output": output or f"命令超时 ({timeout:g}s)",
                "exit_code": -1,
                "timed_out": True,
                "truncated": truncated,
                "shell_type": resolved_shell_type,
            }
        stdout = decode_output(completed.stdout).strip()
        stderr = decode_output(completed.stderr).strip()
        if stdout and stderr:
            output = f"STDOUT:\n{stdout}\n\nSTDERR:\n{stderr}"
        elif stderr:
            output = f"STDERR:\n{stderr}"
        else:
            output = stdout or "(无输出)"
        output, truncated = deps.truncate(output)
        return {
            "ok": completed.returncode == 0,
            "output": output,
            "exit_code": completed.returncode,
            "timed_out": False,
            "truncated": truncated,
            "shell_type": resolved_shell_type,
        }
    # POSIX inherits the host-owned group; Windows isolation keeps its old flags.
    isolated = own_shell_group or isolated
    options = (
        console_options() if isolated
        else deps.cancellable_subprocess_kwargs(show_terminal=show_terminal)
    )
    error_mode = _windows_launch_error_mode() if isolated and deps.sys.platform == "win32" else nullcontext()
    with error_mode:
        process = deps.subprocess.Popen(
            process_command,
            shell=use_shell,
            cwd=str(cwd),
            env=environment,
            stdin=deps.subprocess.PIPE if stdin else (None if isolated else deps.subprocess.DEVNULL),
            stdout=deps.subprocess.PIPE,
            stderr=deps.subprocess.PIPE,
            **options,
        )
    started_at = deps.time.monotonic()
    deadline = started_at + timeout
    cancelled = False
    timed_out = False
    stdout_data = stderr_data = None
    capture = OutputTail() if report_snapshot is not None else None
    output_pipes: list[tuple[threading.Thread, bytearray]] = []
    last_snapshot = ""

    def drain(stream, name: str, data: bytearray, tail: OutputTail) -> None:
        try:
            with stream:
                for chunk in iter(lambda: stream.read1(32 * 1024), b""):
                    # Keep enough UTF-8 bytes for the normal character-limited result.
                    data.extend(chunk[:max(0, 400_004 - len(data))])
                    tail.feed(name, chunk)
                tail.feed(name, b"")
        except OSError:
            return

    def write_input(stream, data: bytes) -> None:
        try:
            with stream:
                stream.write(data)
        except OSError:
            return

    def snapshot() -> None:
        nonlocal last_snapshot
        if report_snapshot is not None and capture is not None:
            output = "\n".join(capture.snapshot())
            if output and output != last_snapshot:
                report_snapshot({
                    "output": output, "shell_type": resolved_shell_type,
                    "cwd": str(cwd), "output_tail_complete": capture.complete(),
                })
                last_snapshot = output

    if capture is not None:
        assert process.stdout is not None and process.stderr is not None
        for name, stream in (("stdout", process.stdout), ("stderr", process.stderr)):
            data = bytearray()
            reader = threading.Thread(target=drain, args=(stream, name, data, capture), daemon=True)
            output_pipes.append((reader, data))
            reader.start()
        if process.stdin is not None and input_data is not None:
            threading.Thread(target=write_input, args=(process.stdin, input_data), daemon=True).start()
    # Preserve subprocess.run's pipe close and direct-child reap for isolation.
    with process if isolated and capture is None else nullcontext():
        try:
            if report_command_started is not None:
                report_command_started({
                    "kind": "shell_command_started",
                    "pid": process.pid,
                    "cwd": str(cwd),
                    "shell_type": resolved_shell_type,
                    "started_at": started_at,
                    "deadline_at": deadline,
                })
            while True:
                if capture is not None:
                    snapshot()
                if is_cancelled():
                    cancelled = True
                    if own_shell_group:
                        # The host owns the group. Do not signal it here or wait
                        # for EOF from descendants still holding the pipes.
                        process.kill()
                        break
                    if not isolated:
                        deps.terminate_process_tree(process)
                    # The isolated Windows worker stays inside the host Job.
                    # Publish available output without waiting for descendant EOF.
                    break
                remaining = deadline - deps.time.monotonic()
                if remaining <= 0 and isolated:
                    timed_out = True
                    process.kill()
                    if not own_shell_group and capture is None:
                        # Windows subprocess.run collects output after killing.
                        stdout_data, stderr_data = process.communicate()
                    break
                if remaining <= 0 and process.poll() is None:
                    timed_out = True
                    deps.terminate_process_tree(process)
                interval = min(0.1, remaining)
                if not isolated:
                    interval = max(0.01, interval)
                if capture is not None:
                    if process.poll() is not None and not any(thread.is_alive() for thread, _ in output_pipes):
                        break
                    deps.time.sleep(interval)
                    continue
                try:
                    stdout_data, stderr_data = process.communicate(input=input_data, timeout=interval)
                    break
                except deps.subprocess.TimeoutExpired as exc:
                    if own_shell_group:
                        stdout_data, stderr_data = exc.stdout, exc.stderr
                    input_data = None
        except BaseException:
            if isolated:
                process.kill()
            raise
        finally:
            if capture is not None:
                snapshot()
        if cancelled and isolated and not own_shell_group and process.poll() is None:
            process.kill()
    if capture is not None:
        stdout_data, stderr_data = (bytes(data) for _, data in output_pipes)
    if cancelled or timed_out:
        stdout = decode_output(stdout_data or b"")
        stderr = decode_output(stderr_data or b"")
        output, truncated = deps.truncate(
            "\n".join(value for value in (stdout, stderr) if value).strip()
        )
        return {
            "ok": False,
            "output": output
            or (
                "命令因用户紧急停止而取消" if cancelled else f"命令超时 ({timeout:g}s)"
            ),
            "exit_code": -1,
            "timed_out": timed_out,
            **({"cancelled": cancelled} if cancelled or not isolated else {}),
            "truncated": truncated,
            "shell_type": resolved_shell_type,
        }
    stdout = decode_output(stdout_data).strip()
    stderr = decode_output(stderr_data).strip()
    if stdout and stderr:
        output = f"STDOUT:\n{stdout}\n\nSTDERR:\n{stderr}"
    elif stderr:
        output = f"STDERR:\n{stderr}"
    else:
        output = stdout or "(无输出)"
    output, truncated = deps.truncate(output)
    return {
        "ok": process.returncode == 0,
        "output": output,
        "exit_code": process.returncode,
        "timed_out": False,
        "truncated": truncated,
        "shell_type": resolved_shell_type,
    }


def start_background(
    command: str,
    *,
    cwd: Path,
    environment: dict[str, str],
    shell_type: str,
    context: dict[str, Any],
    timeout: float | None,
    cancel_event: Any,
    lifetime: str = "managed",
    show_terminal: bool = False,
    deps: ProcessRuntimeDependencies,
    source_root: Path,
) -> dict[str, Any]:
    root = Path(str(context.get("root") or Path.cwd())).resolve()
    user = str(context.get("user") or "").strip()
    if not user:
        raise ValueError("后台模式需要工具上下文 user")
    process_command, use_shell, resolved_shell_type, target_environment = (
        deps.prepare_process_command(
            command,
            shell_type,
            env_extra=environment,
            cwd=cwd,
        )
    )
    if lifetime == "independent":
        return start_independent_shell(
            process_command, cwd=cwd, environment=target_environment,
            timeout=timeout, show_terminal=show_terminal, cancel_event=cancel_event,
        )
    record, paths = deps.prepare_background_job(
        root,
        user,
        source=str(context.get("source") or context.get("caller") or ""),
        session_id=str(context.get("session_id") or context.get("task_id") or ""),
        working_dir=str(cwd),
        shell_type=resolved_shell_type,
        command_digest=deps.hashlib.sha256(command.encode("utf-8")).hexdigest(),
        timeout_seconds=timeout,
        ownership=context.get("shell_ownership"),
        completion_mode=str(context.get("_shell_completion_mode") or "required"),
        label=str(context.get("_shell_label") or ""),
        heartbeat=long_shell_job(timeout),
    )
    terminal = context.get("_shell_terminal")
    if terminal and resolved_shell_type in {"powershell", "pwsh"} and isinstance(process_command, list):
        process_command.remove("-NonInteractive")
    request = {
        "terminal": terminal,
        "schema_version": 1,
        "root": str(root),
        "user": user,
        "job_id": record["job_id"],
        "cwd": str(cwd),
        "process_command": process_command,
        "use_shell": use_shell,
        "show_terminal": show_terminal,
    }
    worker: subprocess.Popen[Any] | None = None
    try:
        deps.write_job_request(paths["request"], request)
        running_worker: subprocess.Popen[bytes] = deps.subprocess.Popen(
            [
                deps.sys.executable,
                "-m",
                "run.tools.background_worker",
                str(paths["request"]),
                "--command-env",
            ],
            cwd=str(source_root),
            stdin=deps.subprocess.PIPE,
            stdout=deps.subprocess.DEVNULL,
            stderr=deps.subprocess.DEVNULL,
            **deps.detached_subprocess_kwargs(),
        )
        worker = running_worker
        assert running_worker.stdin is not None
        with running_worker.stdin as stream:
            worker_snapshot = deps.process_snapshot(running_worker.pid)
            if (
                running_worker.poll() is None
                and worker_snapshot.get("exists")
                and not str(worker_snapshot.get("process_started_at") or "").strip()
            ):
                raise RuntimeError("后台 Worker 进程身份无法确认")

            def mark_worker(current: dict[str, Any]) -> dict[str, Any]:
                if terminal:
                    current.update(terminal, pty=True, output_cursor=0)
                current["worker_pid"] = running_worker.pid
                current["worker_started_at"] = str(worker_snapshot.get("process_started_at") or "")
                current["worker_name"] = str(worker_snapshot.get("process_name") or "")
                return current

            # The worker cannot launch the command until its identity is saved.
            deps.update_background_job(root, user, record["job_id"], mark_worker)
            stream.write(json.dumps(environment_delta(target_environment)).encode("utf-8"))
    except BaseException as exc:
        if worker is not None and worker.poll() is None:
            deps.terminate_process_tree(worker)
        try:
            paths["request"].unlink(missing_ok=True)
        except OSError:
            pass

        def fail_start(current: dict[str, Any]) -> dict[str, Any]:
            if current.get("status") in {"completed", "failed", "cancelled", "interrupted"}:
                return current
            current["status"] = "failed"
            current["finished_at"] = deps.time.strftime("%Y-%m-%dT%H:%M:%SZ", deps.time.gmtime())
            current["stop_reason"] = "background_worker_start_failed"
            current["error"] = {
                "code": "background_worker_start_failed",
                "message": "后台作业管理进程启动失败",
                "exception_type": type(exc).__name__,
            }
            return current

        failed = deps.update_background_job(root, user, record["job_id"], fail_start)
        terminal_ok = failed.get("status") not in {"failed", "interrupted"}
        return {
            "ok": terminal_ok,
            "output": (
                f"后台作业状态：{failed.get('status')}"
                if terminal_ok
                else "后台作业启动失败"
            ),
            **deps.public_background_job(failed, root=root),
        }

    deadline = deps.time.monotonic() + min(timeout or 5.0, 5.0)
    current = deps.read_background_job(root, user, record["job_id"])
    while current.get("status") == "starting" and deps.time.monotonic() < deadline:
        if cancel_event is not None and cancel_event.is_set():
            current = deps.cancel_background_job(root, user, record["job_id"])
            break
        deps.time.sleep(0.05)
        current = deps.read_background_job(root, user, record["job_id"])
    if current.get("status") == "starting":
        current = deps.reconcile_background_job(root, user, record["job_id"])
    public = deps.public_background_job(current, root=root)
    successful = current.get("status") not in {
        "failed",
        "interrupted",
        "cancelled",
        "cancelling",
    }
    return {
        "ok": successful,
        "output": (
            f"后台作业已登记：{record['job_id']}"
            if successful
            else "后台作业未能稳定启动"
        ),
        **public,
    }
