"""Launch one command outside Kemo's managed-job lifecycle."""

from __future__ import annotations

import json
import os
from pathlib import Path
from queue import Empty, Queue
import shutil
import subprocess
import sys
from threading import Thread
import time
from typing import Any
from uuid import uuid4

if __name__ == "__main__":
    # Invoked by absolute path with isolated Python startup.
    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from run.infra import (
    cancellable_subprocess_kwargs,
    command_environment,
    detached_subprocess_kwargs,
    environment_delta,
    terminate_process_tree,
)


def _in_windows_job() -> bool:
    import ctypes
    from ctypes import wintypes

    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.GetCurrentProcess.restype = wintypes.HANDLE
    kernel.IsProcessInJob.argtypes = [wintypes.HANDLE, wintypes.HANDLE, ctypes.POINTER(wintypes.BOOL)]
    inside = wintypes.BOOL()
    if not kernel.IsProcessInJob(kernel.GetCurrentProcess(), None, ctypes.byref(inside)):
        raise ctypes.WinError(ctypes.get_last_error())
    return bool(inside.value)


def _launch_command() -> tuple[list[str], dict[str, Any], str]:
    argv = [sys.executable, "-I", str(Path(__file__).resolve())]
    options = detached_subprocess_kwargs()
    if sys.platform == "win32":
        if _in_windows_job():
            options["creationflags"] |= subprocess.CREATE_BREAKAWAY_FROM_JOB
        return argv, options, ""
    if sys.platform == "linux":
        binary = shutil.which("systemd-run", path=os.defpath)
        if not binary:
            raise RuntimeError("独立 Shell 需要可用的 systemd 用户管理器")
        unit = f"kemo-shell-{uuid4().hex}.service"
        runtime = f"/run/user/{os.getuid()}"
        if not os.getenv("XDG_RUNTIME_DIR") and Path(runtime, "bus").exists():
            options["env"] = {**os.environ, "XDG_RUNTIME_DIR": runtime}
        # A user service starts in its own cgroup; setsid or migrating our
        # own process to a scope cannot leave an undelegated system service.
        return [
            binary, "--user", "--pipe", "--quiet", "--collect", "--service-type=exec",
            f"--unit={unit}", "--", *argv,
        ], options, unit
    raise RuntimeError("当前平台没有独立 Shell 执行器")


def start_independent_shell(
    command: str | list[str], *, cwd: Path, environment: dict[str, str],
    timeout: float | None, show_terminal: bool, cancel_event: Any,
) -> dict[str, Any]:
    if cancel_event is not None and cancel_event.is_set():
        return {"ok": False, "status": "cancelled", "output": "独立作业未启动"}
    argv, options, unit = _launch_command()
    data = json.dumps({
        "command": command, "cwd": str(cwd),
        "env": environment if unit else environment_delta(environment),
        "replace_env": bool(unit),
        "timeout": timeout, "show_terminal": show_terminal,
    }).encode("utf-8") + b"\n"
    try:
        supervisor = subprocess.Popen(
            argv, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
            bufsize=0, **options,
        )
    except OSError as exc:
        raise RuntimeError("宿主没有允许独立 Shell 启动") from exc
    sender, receiver = supervisor.stdin, supervisor.stdout
    assert sender is not None and receiver is not None
    replies: Queue[dict[str, Any]] = Queue(maxsize=1)

    def exchange() -> None:
        try:
            pending = memoryview(data)
            while pending:
                pending = pending[sender.write(pending):]
            replies.put(json.loads(receiver.readline(4096)))
        except (OSError, ValueError):
            replies.put({})

    committed = False
    try:
        Thread(target=exchange, name="independent-shell-start", daemon=True).start()
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            if cancel_event is not None and cancel_event.is_set():
                return {"ok": False, "status": "cancelled", "output": "独立作业启动已取消"}
            try:
                reply = replies.get(timeout=0.1)
            except Empty:
                continue
            if not reply.get("pid"):
                message = reply.get("error") or (
                    "systemd 用户管理器未确认独立作业启动" if unit else "宿主未确认独立作业启动"
                )
                raise RuntimeError(message)
            if cancel_event is not None and cancel_event.is_set():
                return {"ok": False, "status": "cancelled", "output": "独立作业启动已取消"}
            sender.write(b"1")
            committed = True
            return {
                "ok": True, "status": "launched", "lifetime": "independent",
                "pid": reply["pid"], "timeout_seconds": timeout,
                **({"unit": unit} if unit else {}),
                "output": "独立作业已启动；Kemo 不等待完成、不监控状态",
            }
        raise RuntimeError("独立作业启动确认超时")
    finally:
        sender.close()
        if committed and unit:
            # --pipe passes the descriptors to the service. The local
            # systemd-run client is only waiting for its exit, not supervising it.
            if supervisor.poll() is None:
                supervisor.terminate()
            try:
                supervisor.wait(timeout=1)
            except subprocess.TimeoutExpired:
                supervisor.kill()
        elif not committed:
            try:
                supervisor.wait(timeout=1)
            except subprocess.TimeoutExpired:
                terminate_process_tree(supervisor)
        receiver.close()


def _reply(**values: Any) -> None:
    sys.stdout.buffer.write(json.dumps(values, ensure_ascii=True).encode("ascii") + b"\n")
    sys.stdout.buffer.flush()


def _run() -> int:
    if sys.platform == "win32" and _in_windows_job():
        _reply(error="宿主进程仍受 Windows Job Object 管理，不能确认独立运行")
        return 1
    request = json.loads(sys.stdin.buffer.readline())
    started = time.monotonic()
    try:
        process = subprocess.Popen(
            request["command"], cwd=request["cwd"],
            env=request["env"] if request["replace_env"] else command_environment(request["env"]),
            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            **cancellable_subprocess_kwargs(show_terminal=request["show_terminal"]),
        )
    except (OSError, ValueError):
        _reply(error="独立执行器未能启动命令")
        return 1
    try:
        _reply(pid=process.pid)
        if sys.stdin.buffer.read(1) != b"1":
            return 1
        timeout = request["timeout"]
        remaining = None if timeout is None else max(0.0, timeout - (time.monotonic() - started))
        return process.wait(timeout=remaining)
    except subprocess.TimeoutExpired:
        return 124
    finally:
        if process.poll() is None:
            terminate_process_tree(process)


if __name__ == "__main__":
    raise SystemExit(_run())
