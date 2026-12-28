"""无命令黑名单的本地命令执行工具。"""

from __future__ import annotations

from typing import TYPE_CHECKING
if TYPE_CHECKING:
    from run.tools import (
        cancel_background_job as cancel_background_job,
        prepare_background_job as prepare_background_job,
        public_background_job as public_background_job,
        read_background_job as read_background_job,
        reconcile_background_job as reconcile_background_job,
        update_background_job as update_background_job,
        write_job_request as write_job_request,
    )

import hashlib
import locale
import os
import re
import shutil
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Any, cast

from run.infra import (
    cancellable_subprocess_kwargs,
    detached_subprocess_kwargs,
    hidden_subprocess_kwargs,
    terminate_process_tree,
    visible_subprocess_kwargs,
)
from run.infra import process_snapshot
from plugins.shell.windows_shell import bash_working_dir, windows_interpreter
from plugins.shell.job_operations import run_job_operation, terminal_options
from plugins.shell.process_runtime import ProcessRuntimeDependencies, run_process, start_background
from plugins.shell.shell_detection import (
    _WINDOWS_HEAD_PIPE_RE,
    _looks_like_powershell,
    _mask_quoted_shell_content,
)
from run.tools import (
    cancel_background_job,
    long_shell_job,
    prepare_background_job,
    public_background_job,
    read_background_job,
    reconcile_background_job,
    shell_run_timeout,
    update_background_job,
    write_job_request,
)


_ENV_KEY_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
_SESSION_HISTORY_LIMIT = 2000
_SESSION_MAX_COUNT = 500
_SESSION_TTL_SECONDS = 86400
_OUTPUT_MAX_CHARS = 100_000
_BUILTIN_NAMES = frozenset(
    {
        "cat",
        "cd",
        "chdir",
        "del",
        "dir",
        "echo",
        "env",
        "export",
        "history",
        "ls",
        "mkdir",
        "pwd",
        "rm",
        "set",
        "type",
        "unset",
    }
)
_SESSION_LOCK = threading.RLock()
_SESSION_CACHE: dict[tuple[str, str, str, str], dict[str, Any]] = {}
_SHELL_EXECUTABLE_NAMES: dict[str, tuple[str, ...]] = {
    "cmd": ("cmd.exe", "cmd"),
    "powershell": ("powershell.exe", "powershell"),
    "pwsh": ("pwsh.exe", "pwsh"),
    "sh": ("sh",),
    "bash": ("bash",),
    "bash_login": ("bash",),
    "wsl": (),
    "git_bash": (),
    "zsh": ("zsh",),
    "zsh_login": ("zsh",),
    "fish": ("fish",),
    "fish_login": ("fish",),
}
_SHELL_TYPES = frozenset({"auto", *_SHELL_EXECUTABLE_NAMES})


def _is_windows() -> bool:
    return os.name == "nt"


def _auto_shell_priority(command: str) -> tuple[str, ...]:
    """Return deterministic, non-login interpreter priorities for this host."""

    if _is_windows():
        if _looks_like_powershell(command):
            return ("pwsh", "powershell", "cmd")
        return ("cmd", "pwsh", "powershell")
    if sys.platform == "darwin":
        return ("zsh", "bash", "sh")
    if sys.platform.startswith(("linux", "cygwin", "msys")):
        return ("bash", "sh", "zsh")
    return ("sh", "bash", "zsh")


def _environment_key_matches(left: str, right: str) -> bool:
    return left.casefold() == right.casefold() if _is_windows() else left == right


def _environment_value(environment: dict[str, str], name: str) -> str | None:
    for key, value in environment.items():
        if _environment_key_matches(key, name):
            return str(value)
    return None


def _set_environment_value(
    environment: dict[str, str], name: str, value: str
) -> None:
    for key in list(environment):
        if _environment_key_matches(key, name):
            environment.pop(key, None)
    environment[name] = value


def _remove_environment_value(environment: dict[str, str], name: str) -> None:
    for key in list(environment):
        if _environment_key_matches(key, name):
            environment.pop(key, None)


def _merged_shell_environment(env_extra: dict[str, str]) -> dict[str, str]:
    environment = os.environ.copy()
    _set_environment_value(environment, "PYTHONUTF8", "1")
    for name, value in env_extra.items():
        _set_environment_value(environment, str(name), str(value))
    return environment


def _shell_search_directories(search_path: str | None, *, cwd: Path) -> tuple[Path, ...]:
    """Resolve PATH entries against the child cwd without implicit host-cwd search."""

    if not search_path:
        return ()
    directories: list[Path] = []
    seen: set[str] = set()
    for raw_entry in search_path.split(os.pathsep):
        entry = raw_entry
        if len(entry) >= 2 and entry[0] == entry[-1] == '"':
            entry = entry[1:-1]
        # PATH entries are literal OS search locations.  Do not shell-expand
        # '~' here: the child receives the same raw PATH and would not expand it.
        directory = Path(entry) if entry else cwd
        if not directory.is_absolute():
            directory = cwd / directory
        directory = Path(os.path.abspath(directory))
        identity = os.path.normcase(str(directory))
        if identity in seen:
            continue
        seen.add(identity)
        directories.append(directory)
    return tuple(directories)


def _find_shell_executable(
    shell_type: str,
    *,
    search_path: str | None,
    comspec: str = "",
    cwd: Path,
) -> str | None:
    if shell_type == "cmd" and _is_windows() and comspec.strip():
        comspec_path = Path(comspec.strip()).expanduser()
        if comspec_path.is_absolute() and comspec_path.is_file():
            return str(comspec_path.resolve())
    directories = _shell_search_directories(search_path, cwd=cwd)
    if shell_type in {"wsl", "git_bash"}:
        if not _is_windows():
            raise ValueError(f"{shell_type} 仅适用于 Windows")
        return windows_interpreter(shell_type, directories)
    for directory in directories:
        for candidate in _SHELL_EXECUTABLE_NAMES[shell_type]:
            # Supplying an explicit directory component prevents Windows'
            # shutil.which from silently searching the Web service cwd first.
            resolved = shutil.which(str(directory / candidate), path="")
            if resolved:
                return str(Path(resolved).resolve())
    if shell_type == "pwsh" and _is_windows():
        return windows_interpreter(shell_type, directories)
    return None


def _resolve_shell(
    command: str,
    shell_type: str,
    *,
    environment: dict[str, str],
    cwd: Path,
) -> tuple[str, str]:
    candidates = (
        _auto_shell_priority(command) if shell_type == "auto" else (shell_type,)
    )
    search_path = _environment_value(environment, "PATH")
    comspec = _environment_value(environment, "COMSPEC") or ""
    for candidate in candidates:
        executable = _find_shell_executable(
            candidate,
            search_path=search_path,
            comspec=comspec,
            cwd=cwd,
        )
        if executable:
            return candidate, executable
    if shell_type == "auto":
        raise RuntimeError(
            "当前平台没有可用的命令解释器；已检查: " + ", ".join(candidates)
        )
    if shell_type == "wsl":
        raise ValueError("未找到系统 wsl.exe，请检查 Windows 的 WSL 安装")
    if shell_type == "git_bash":
        raise ValueError("未找到 Git Bash，请将 Git for Windows 的 cmd 或 bin 目录加入 PATH，或配置插件便携运行时")
    raise ValueError(f"指定的命令解释器不可用或不在 PATH 中: {shell_type}")


def _isolate_shell_environment(
    environment: dict[str, str],
    *,
    env_extra: dict[str, str],
    resolved_shell_type: str,
) -> dict[str, str]:
    isolated = environment.copy()
    # Non-login shells must not silently execute startup files inherited from
    # the Web service account.  A caller can still opt in explicitly through
    # env=..., while *_login remains the clear profile-loading mode.
    if resolved_shell_type in {"sh", "bash", "wsl", "git_bash", "zsh", "fish"}:
        _remove_environment_value(isolated, "BASH_ENV")
        _remove_environment_value(isolated, "ENV")
        for name, value in env_extra.items():
            if any(
                _environment_key_matches(name, hook) for hook in ("BASH_ENV", "ENV")
            ):
                _set_environment_value(isolated, name, value)
    return isolated


def _shell_environment(
    env_extra: dict[str, str], *, resolved_shell_type: str
) -> dict[str, str]:
    return _isolate_shell_environment(
        _merged_shell_environment(env_extra),
        env_extra=env_extra,
        resolved_shell_type=resolved_shell_type,
    )


def _failure_hint(command: str, shell_type: str, result: dict[str, Any]) -> str:
    if not _is_windows() or result.get("ok"):
        return ""
    output = str(result.get("output") or "")
    lowered = output.casefold()
    if _WINDOWS_HEAD_PIPE_RE.search(command):
        return (
            "当前为 Windows 环境，head 通常不可用。PowerShell 可使用 "
            "Select-Object -First；按字符截断时可使用 Out-String 后 Substring，"
            "读取文件内容优先使用 file.read_range。"
        )
    if (
        re.search(r"\bget-filehash\b", command, re.IGNORECASE)
        and shell_type in {"auto", "powershell", "pwsh"}
        and any(
            marker in lowered
            for marker in (
                "commandnotfoundexception",
                "is not recognized",
                "not recognized",
                "无法将",
                "识别为 cmdlet",
            )
        )
    ):
        return (
            "当前 PowerShell 无法使用 Get-FileHash。优先调用 file 工具的 hash action；"
            "必须使用系统命令时可运行 certutil -hashfile <path> SHA256。"
        )
    return ""


def _now() -> float:
    return time.time()


def _decode_output(data: bytes, *, shell_type: str = "") -> str:
    try:
        return data.decode("utf-8")
    except UnicodeDecodeError:
        pass
    try:
        preferred = locale.getpreferredencoding(False)
    except Exception:
        preferred = None
    if not preferred or preferred.casefold() in {"utf-8", "utf8"}:
        return data.decode("utf-8", errors="replace")

    def decode_legacy(chunk: bytes) -> str:
        try:
            return chunk.decode(preferred)
        except UnicodeDecodeError:
            return chunk.decode("utf-8", errors="replace")

    if shell_type == "cmd" and _is_windows():
        # CMD and a UTF-8 child can write separate lines to the same pipe.
        lines: list[str] = []
        for line in data.splitlines(keepends=True):
            try:
                lines.append(line.decode("utf-8"))
            except UnicodeDecodeError:
                lines.append(decode_legacy(line))
        return "".join(lines)
    return decode_legacy(data)


def _truncate(value: str) -> tuple[str, bool]:
    if len(value) <= _OUTPUT_MAX_CHARS:
        return value, False
    return value[:_OUTPUT_MAX_CHARS] + "\n…(输出已截断)", True


def _session_key(
    context: dict[str, Any], root: Path, session_id: str
) -> tuple[str, str, str, str]:
    return (
        str(root).casefold(),
        str(context.get("user") or ""),
        str(context.get("source") or ""),
        session_id,
    )


def _cleanup_expired_sessions() -> None:
    deadline = _now() - _SESSION_TTL_SECONDS
    expired = [
        key
        for key, session in _SESSION_CACHE.items()
        if not isinstance(session, dict)
        or float(session.get("last_used", 0)) < deadline
    ]
    for key in expired:
        _SESSION_CACHE.pop(key, None)
    if len(_SESSION_CACHE) > _SESSION_MAX_COUNT:
        oldest = sorted(
            _SESSION_CACHE,
            key=lambda key: float(_SESSION_CACHE[key].get("last_used", 0)),
        )
        for key in oldest[: len(_SESSION_CACHE) - (_SESSION_MAX_COUNT // 2)]:
            _SESSION_CACHE.pop(key, None)


def _get_session(key: tuple[str, str, str, str], root: Path) -> dict[str, Any]:
    with _SESSION_LOCK:
        _cleanup_expired_sessions()
        session = _SESSION_CACHE.get(key)
        if session is None:
            session = {
                "cwd": str(root),
                "env": {},
                "history": [],
                "last_used": _now(),
                "lock": threading.RLock(),
            }
            _SESSION_CACHE[key] = session
        session["last_used"] = _now()
        return session


def _reset_session(key: tuple[str, str, str, str]) -> None:
    with _SESSION_LOCK:
        _SESSION_CACHE.pop(key, None)


def _split_chain(command: str) -> tuple[list[str], list[str]]:
    """拆分仅由框架内置命令组成的简单命令链。"""
    commands: list[str] = []
    operators: list[str] = []
    current: list[str] = []
    single = False
    double = False
    index = 0
    while index < len(command):
        char = command[index]
        if char == "\\" and index + 1 < len(command):
            current.extend((char, command[index + 1]))
            index += 2
            continue
        if char == "'" and not double:
            single = not single
            current.append(char)
            index += 1
            continue
        if char == '"' and not single:
            double = not double
            current.append(char)
            index += 1
            continue
        operator = ""
        if not single and not double:
            if command[index : index + 2] in {"&&", "||"}:
                operator = command[index : index + 2]
            elif char == ";":
                operator = ";"
        if operator:
            segment = "".join(current).strip()
            if not segment:
                raise ValueError("命令链包含空命令")
            commands.append(segment)
            operators.append(operator)
            current.clear()
            index += len(operator)
            continue
        current.append(char)
        index += 1
    if single or double:
        raise ValueError("命令包含未闭合的引号")
    segment = "".join(current).strip()
    if not segment:
        raise ValueError("command 不能为空或不能以链操作符结尾")
    commands.append(segment)
    return commands, operators


def _is_builtin_command(command: str) -> bool:
    parts = command.strip().split(maxsplit=1)
    if not parts or parts[0].casefold() not in _BUILTIN_NAMES:
        return False
    name = parts[0].casefold()
    argument = parts[1].strip() if len(parts) > 1 else ""
    if not argument:
        return True
    # Builtins intentionally cover only literal, single-operation forms.  If
    # shell expansion, a pipe/redirection, a glob or an interpreter option is
    # present, leave the whole command to the selected native interpreter.
    shell_markers = ("|", "<", ">", "&", "`", "$", "%", "*", "?")
    if any(marker in argument for marker in shell_markers):
        return False
    if argument.startswith("-"):
        return False
    if _is_windows() and re.match(r"^/[A-Za-z?](?:\s|$)", argument):
        return False
    if name in {"pwd", "history"}:
        return False
    if name in {"export", "set"} and "=" not in argument:
        return False
    if name == "unset" and not _ENV_KEY_RE.fullmatch(argument):
        return False
    return True


def _powershell_script(command: str, *, modern: bool) -> str:
    safeguards = [
        "$ErrorActionPreference = 'Stop'",
        "Set-StrictMode -Version Latest",
    ]
    if modern:
        safeguards.append("$PSNativeCommandUseErrorActionPreference = $true")
    return "; ".join((*safeguards, command))


def _resolve_cwd(value: str, root: Path) -> Path:
    candidate = Path(value).expanduser() if value else root
    if not candidate.is_absolute():
        candidate = root / candidate
    candidate = candidate.resolve()
    if not candidate.is_dir():
        raise NotADirectoryError(f"工作目录不存在: {candidate}")
    return candidate


def _resolve_path(value: str, cwd: Path) -> Path:
    """解析相对 cwd 的文件系统路径，并兼容成对引号。"""
    text = value.strip()
    if len(text) >= 2 and text[0] == text[-1] and text[0] in {'"', "'"}:
        text = text[1:-1]
    candidate = Path(text).expanduser()
    if not candidate.is_absolute():
        candidate = cwd / candidate
    return candidate.resolve()


def _builtin(command: str, session: dict[str, Any], cwd: Path) -> dict[str, Any] | None:
    parts = command.strip().split(maxsplit=1)
    name = parts[0].casefold()
    argument = parts[1].strip() if len(parts) > 1 else ""

    if name in {"cd", "chdir"}:
        target_text = argument.strip("\"'") if argument else str(Path.home())
        target = Path(target_text).expanduser()
        if not target.is_absolute():
            target = cwd / target
        target = target.resolve()
        if not target.is_dir():
            return {"ok": False, "output": f"cd: 目录不存在: {target}", "exit_code": 1}
        session["cwd"] = str(target)
        return {"ok": True, "output": str(target), "exit_code": 0, "cwd": str(target)}

    if name == "pwd":
        return {"ok": True, "output": str(cwd), "exit_code": 0}

    if name in {"export", "set", "env"}:
        if not argument:
            values = session.get("env", {})
            output = (
                "\n".join(f"{key}={values[key]}" for key in sorted(values)) or "(empty)"
            )
            return {"ok": True, "output": output, "exit_code": 0}
        if "=" not in argument:
            return {"ok": False, "output": f"{name}: 需要 KEY=VALUE", "exit_code": 1}
        key, value = argument.split("=", 1)
        key = key.strip()
        if not _ENV_KEY_RE.fullmatch(key):
            return {"ok": False, "output": f"{name}: 无效变量名: {key}", "exit_code": 1}
        value = value.strip().strip("\"'")
        _set_environment_value(session.setdefault("env", {}), key, value)
        return {"ok": True, "output": f"{key}={value}", "exit_code": 0}

    if name == "unset":
        if not argument or not _ENV_KEY_RE.fullmatch(argument):
            return {"ok": False, "output": "unset: 需要有效变量名", "exit_code": 1}
        _remove_environment_value(session.setdefault("env", {}), argument)
        return {"ok": True, "output": "", "exit_code": 0}

    if name == "history":
        history = session.get("history", [])
        output = "\n".join(
            f"[{index}] {item}" for index, item in enumerate(history[-50:], 1)
        )
        return {"ok": True, "output": output or "(empty)", "exit_code": 0}

    if name in {"cat", "type"}:
        if not argument:
            return {"ok": False, "output": f"{name}: 需要文件路径", "exit_code": 1}
        target = _resolve_path(argument, cwd)
        if not target.is_file():
            return {
                "ok": False,
                "output": f"{name}: 文件不存在: {target}",
                "exit_code": 1,
            }
        try:
            content = target.read_text("utf-8")
        except UnicodeDecodeError:
            content = _decode_output(target.read_bytes())
        output, truncated = _truncate(content)
        return {"ok": True, "output": output, "exit_code": 0, "truncated": truncated}

    if name in {"ls", "dir"}:
        target = _resolve_path(argument, cwd) if argument else cwd
        if not target.is_dir():
            return {
                "ok": False,
                "output": f"{name}: 目录不存在: {target}",
                "exit_code": 1,
            }
        entries = [
            child.name + ("/" if child.is_dir() else "")
            for child in sorted(target.iterdir())
        ]
        output, truncated = _truncate("\n".join(entries) or "(空目录)")
        return {"ok": True, "output": output, "exit_code": 0, "truncated": truncated}

    if name == "mkdir":
        if not argument:
            return {"ok": False, "output": "mkdir: 需要目录路径", "exit_code": 1}
        target = _resolve_path(argument, cwd)
        if target.exists():
            return {
                "ok": False,
                "output": f"mkdir: 路径已存在: {target}",
                "exit_code": 1,
            }
        target.mkdir(parents=True, exist_ok=False)
        return {"ok": True, "output": str(target), "exit_code": 0}

    if name == "echo":
        return {"ok": True, "output": argument, "exit_code": 0}

    if name in {"rm", "del"}:
        if not argument:
            return {"ok": False, "output": f"{name}: 需要文件路径", "exit_code": 1}
        target = _resolve_path(argument, cwd)
        if not target.exists():
            return {
                "ok": False,
                "output": f"{name}: 文件不存在: {target}",
                "exit_code": 1,
            }
        if target.is_dir():
            return {
                "ok": False,
                "output": f"{name}: 目标是目录，请用专用工具或 shell 递归删除: {target}",
                "exit_code": 1,
            }
        target.unlink()
        return {"ok": True, "output": f"已删除: {target}", "exit_code": 0}

    return None



def _execution_invoke(name: str, *args: Any, **kwargs: Any) -> Any:
    from plugins.shell import execution as _execution
    _execution.configure(globals())
    return _execution.invoke(name, *args, **kwargs)

def _execution_wrapper(name: str):
    def wrapper(*args: Any, **kwargs: Any) -> Any:
        return _execution_invoke(name, *args, **kwargs)
    wrapper.__name__ = name
    setattr(wrapper, "__shell_execution_wrapper__", True)
    return wrapper

_process_command = _execution_wrapper("_process_command")
_prepare_process_command = _execution_wrapper("_prepare_process_command")
_process_runtime_dependencies = _execution_wrapper("_process_runtime_dependencies")
_run_process = _execution_wrapper("_run_process")
_start_background = _execution_wrapper("_start_background")
_execute = _execution_wrapper("_execute")



def _process_result(
    result: dict[str, Any],
    *,
    operation: str,
    effective_timeout: float | None = None,
    background: bool = False,
) -> dict[str, Any]:
    from run.tools import JOB_TERMINAL_STATUSES

    value = dict(result)
    value.pop("operation", None)
    value["operation"] = operation
    process_id = value.get("job_id") or value.get("process_id")
    if process_id:
        value["process_id"] = process_id
    status = str(value.get("status") or "")
    if not status:
        if value.get("exit_code") is not None:
            status = "cancelled" if value.get("cancelled") else (
                "timed_out" if value.get("timed_out") else "completed"
            )
        else:
            status = "running"
    value["status"] = status
    terminal = status in JOB_TERMINAL_STATUSES or (
        not background and status in {"completed", "failed", "cancelled", "timed_out"}
        and value.get("exit_code") is not None
    )
    value["terminal"] = bool(terminal)
    value.setdefault("exit_code", None)
    value.setdefault("signal", None)
    value["timed_out"] = bool(value.get("timed_out", status == "timed_out"))
    value["cancelled"] = bool(
        value.get("cancelled", False) or status in {"cancelled", "cancelling"}
        or value.get("cancel_requested") is True
    )
    value["truncated"] = bool(
        value.get("truncated", False) or value.get("output_truncated", False)
    )
    value["next_cursor"] = value.get(
        "next_cursor", value.get("output_cursor") if background else None,
    )
    seconds = effective_timeout
    if seconds is None:
        raw_timeout = value.get("timeout_seconds")
        if isinstance(raw_timeout, (int, float)):
            seconds = float(raw_timeout)
    if seconds is not None:
        value["effective_timeout"] = seconds
        value["effective_timeout_ms"] = int(round(seconds * 1000))
    if not value.get("ok") and not isinstance(value.get("error"), dict):
        value["error"] = {
            "code": "process_failed",
            "message": str(value.get("output") or "进程操作失败"),
            "repair_action": "inspect_process_status_before_retry",
        }
    return value


def _timeout_ms_to_seconds(value: int | None) -> int | None:
    if value is None:
        return None
    if type(value) is not int or value <= 0:
        raise ValueError("timeout_ms 必须是正整数")
    if value % 1000:
        raise ValueError("timeout_ms 必须是 1000 的整数倍")
    return value // 1000


def exec(
    command: str,
    *,
    context: dict[str, Any],
    workdir: str = "",
    timeout_ms: int | None = None,
    background: bool = False,
    label: str = "",
    shell_type: str = "auto",
    env: dict[str, Any] | None = None,
    interactive: bool = False,
    stdin: str = "",
    **kwargs: Any,
) -> dict[str, Any]:
    if not isinstance(command, str) or not command.strip():
        raise ValueError("command 不能为空")
    if interactive and not background:
        raise ValueError("interactive=true 需要同时设置 background=true")
    if background and stdin:
        raise ValueError("后台模式不接受 stdin；交互请使用 interactive=true 后用 process_write")
    timeout_seconds = _timeout_ms_to_seconds(timeout_ms)
    context_timeout = context.get("_shell_default_timeout", context.get("tool_timeout"))
    effective_timeout: float | None
    if timeout_seconds is not None:
        effective_timeout = float(timeout_seconds)
    elif context_timeout is not None:
        effective_timeout = max(1.0, min(float(context_timeout), 3600.0))
    else:
        effective_timeout = None
    result = run(
        command=command,
        working_dir=workdir,
        timeout=timeout_seconds,
        stdin=stdin,
        env=env,
        session_id="",
        reset_session=False,
        shell_type=shell_type,
        chain_timeout_mode="total",
        action="run",
        background=background,
        job_id="",
        show_terminal=False,
        label=label,
        completion_mode="required",
        lifetime="managed",
        no_timeout=False,
        wait=False,
        pty=interactive,
        context=context,
    )
    return _process_result(
        result, operation="exec", effective_timeout=effective_timeout,
        background=background,
    )


def _job_operation(
    operation: str,
    process_id: str,
    *,
    context: dict[str, Any],
    action: str,
    wait: bool = False,
    timeout_ms: int | None = None,
    cursor: int | None = None,
    sequence: int | None = None,
    chars: str = "",
    cols: int | None = None,
    rows: int | None = None,
) -> dict[str, Any]:
    if not isinstance(process_id, str) or not process_id.strip():
        raise ValueError("process_id 不能为空")
    root = Path(context.get("root") or Path.cwd()).resolve()
    user = str(context.get("user") or "").strip()
    if not user:
        raise ValueError("后台作业操作需要工具上下文 user")
    current = read_background_job(root, user, process_id.strip())
    if action == "read" and not current.get("pty"):
        return _read_background_logs(
            operation, process_id.strip(), root=root, user=user,
            context=context, current=current, cursor=cursor or 0, wait=wait,
            timeout_ms=timeout_ms,
        )
    if action in {"write", "resize"} and sequence is None:
        sequence = current.get("next_sequence") or 1
    timeout_seconds = _timeout_ms_to_seconds(timeout_ms)
    result = run(
        command="",
        working_dir="",
        timeout=timeout_seconds,
        stdin=chars if action == "write" else "",
        env=None,
        session_id="",
        reset_session=False,
        shell_type="auto",
        chain_timeout_mode="total",
        action=action,
        background=False,
        job_id=process_id.strip(),
        show_terminal=False,
        label="",
        completion_mode=None,
        lifetime="managed",
        no_timeout=False,
        wait=wait,
        pty=False,
        cursor=cursor,
        sequence=sequence,
        cols=cols,
        rows=rows,
        context=context,
    )
    return _process_result(result, operation=operation)


_CURSOR_BASE = 1_000_000_000


def _read_background_logs(
    operation: str,
    process_id: str,
    *,
    root: Path,
    user: str,
    context: dict[str, Any],
    current: dict[str, Any],
    cursor: int,
    wait: bool,
    timeout_ms: int | None,
) -> dict[str, Any]:
    from run.tools import (
        ToolCancelledError,
        assert_background_job_access,
        job_paths,
        public_background_job,
        reconcile_background_job,
        shell_status_wait_seconds,
    )

    if type(cursor) is not int or cursor < 0:
        raise ValueError("cursor 必须是非负整数")
    source = str(context.get("source") or context.get("caller") or "")
    scope = str(context.get("session_id") or context.get("task_id") or "")
    assert_background_job_access(current, source=source, session_id=scope)
    timeout_seconds = _timeout_ms_to_seconds(timeout_ms)
    deadline = (
        time.monotonic() + shell_status_wait_seconds(timeout_seconds)
        if wait else None
    )
    cancel_event = context.get("cancel_event") if deadline is not None else None
    stdout_offset, stderr_offset = divmod(cursor, _CURSOR_BASE)
    wait_outcome = None
    output = ""
    next_cursor = cursor
    paths = job_paths(root, user, process_id)
    while True:
        if cancel_event is not None and cancel_event.is_set():
            raise ToolCancelledError("工具调用因用户紧急停止而取消")
        chunks: list[str] = []
        for key, offset in (("stdout", stdout_offset), ("stderr", stderr_offset)):
            path = paths[key]
            try:
                data = path.read_bytes()
            except OSError:
                data = b""
            if len(data) > offset:
                chunks.append(data[offset:].decode("utf-8", errors="replace"))
            if key == "stdout":
                stdout_offset = max(offset, len(data))
            else:
                stderr_offset = max(offset, len(data))
        output = "".join(chunks)
        next_cursor = stdout_offset * _CURSOR_BASE + stderr_offset
        if output:
            wait_outcome = "output"
            break
        current = reconcile_background_job(root, user, process_id)
        if deadline is None:
            break
        from run.tools import JOB_TERMINAL_STATUSES

        if current.get("status") in JOB_TERMINAL_STATUSES:
            wait_outcome = "finished"
            break
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            wait_outcome = "timeout"
            break
        interval = min(0.15, remaining)
        if cancel_event is not None:
            if cancel_event.wait(interval):
                raise ToolCancelledError("工具调用因用户紧急停止而取消")
        else:
            time.sleep(interval)
    result: dict[str, Any] = {
        "ok": True,
        "output": output,
        "next_cursor": next_cursor,
        "output_truncated": False,
        **public_background_job(current, root=root),
        **({"wait_outcome": wait_outcome} if wait_outcome is not None else {}),
    }
    return _process_result(result, operation=operation)


def process_read(
    process_id: str,
    *,
    context: dict[str, Any],
    cursor: int = 0,
    wait: bool = False,
    timeout_ms: int = 30_000,
    **kwargs: Any,
) -> dict[str, Any]:
    return _job_operation(
        "process_read", process_id, context=context, action="read",
        wait=wait, timeout_ms=timeout_ms, cursor=cursor,
    )


def process_write(
    process_id: str,
    chars: str,
    *,
    context: dict[str, Any],
    sequence: int | None = None,
    **kwargs: Any,
) -> dict[str, Any]:
    return _job_operation(
        "process_write", process_id, context=context, action="write",
        sequence=sequence, chars=chars,
    )


def process_status(
    process_id: str,
    *,
    context: dict[str, Any],
    wait: bool = False,
    timeout_ms: int = 30_000,
    **kwargs: Any,
) -> dict[str, Any]:
    return _job_operation(
        "process_status", process_id, context=context, action="status",
        wait=wait, timeout_ms=timeout_ms,
    )


def process_cancel(
    process_id: str,
    *,
    context: dict[str, Any],
    **kwargs: Any,
) -> dict[str, Any]:
    return _job_operation(
        "process_cancel", process_id, context=context, action="cancel",
    )


def process_resize(
    process_id: str,
    *,
    context: dict[str, Any],
    cols: int,
    rows: int,
    sequence: int | None = None,
    **kwargs: Any,
) -> dict[str, Any]:
    return _job_operation(
        "process_resize", process_id, context=context, action="resize",
        sequence=sequence, cols=cols, rows=rows,
    )


def run(
    command: str = "",
    working_dir: str = "",
    timeout: int | None = None,
    stdin: str = "",
    env: dict[str, Any] | None = None,
    session_id: str = "",
    reset_session: bool = False,
    shell_type: str = "auto",
    chain_timeout_mode: str = "total",
    action: str = "run",
    background: bool = False,
    job_id: str = "",
    show_terminal: bool = False,
    label: str = "",
    completion_mode: str | None = None,
    lifetime: str = "managed",
    no_timeout: bool = False,
    *,
    wait: bool = False,
    pty: bool = False,
    cursor: int | None = None,
    sequence: int | None = None,
    cols: int | None = None,
    rows: int | None = None,
    context: dict[str, Any],
) -> dict[str, Any]:
    if action not in {"run", "status", "cancel", "read", "write", "resize"}:
        raise ValueError("action 必须是 run/status/cancel/read/write/resize")
    terminal = terminal_options(pty, action, background, lifetime, completion_mode,
                                show_terminal, cols, rows, context)
    if completion_mode is not None and completion_mode not in {"required", "detached"}:
        raise ValueError("completion_mode 必须是 required/detached")
    if lifetime not in {"managed", "independent"}:
        raise ValueError("lifetime 必须是 managed/independent")
    if not isinstance(no_timeout, bool):
        raise ValueError("no_timeout 必须是布尔值")
    if not isinstance(label, str) or len(label) > 160:
        raise ValueError("label 必须是不超过 160 字的字符串")
    if not isinstance(background, bool):
        raise ValueError("background 必须是布尔值")
    if not isinstance(show_terminal, bool):
        raise ValueError("show_terminal 必须是布尔值")
    if shell_type not in _SHELL_TYPES:
        raise ValueError(f"不支持的 shell_type: {shell_type}")
    if chain_timeout_mode not in {"total", "per_command"}:
        raise ValueError(f"不支持的 chain_timeout_mode: {chain_timeout_mode}")
    root = Path(context.get("root") or Path.cwd()).resolve()
    user = str(context.get("user") or "").strip()
    if action != "run":
        if no_timeout or lifetime != "managed":
            raise ValueError("no_timeout 和 lifetime 仅用于启动后台作业")
        if not user:
            raise ValueError("后台作业操作需要工具上下文 user")
        if not isinstance(wait, bool):
            raise ValueError("wait 必须是布尔值")
        return run_job_operation(
            action, root=root, user=user, job_id=job_id, context=context, wait=wait, timeout=timeout,
            cursor=cursor, sequence=sequence, stdin=stdin, cols=cols, rows=rows,
            operate=cancel_background_job if action == "cancel" else reconcile_background_job,
        )
    if not isinstance(command, str) or not command.strip():
        raise ValueError("action=run 时 command 不能为空")
    if background and stdin:
        raise ValueError("后台模式不支持 stdin；交互请先启动 PTY，再用 write")
    if lifetime == "independent" and (not background or completion_mode == "required"):
        raise ValueError("独立作业必须用 background=true，且不能等待完成")
    context_timeout = context.get("_shell_default_timeout", context.get("tool_timeout"))
    if context_timeout is None:
        raise ValueError("tool_timeout 未在上下文中提供，请检查配置链路")
    effective_timeout = shell_run_timeout(
        timeout, context_timeout, background=background, no_timeout=no_timeout,
    )
    if lifetime == "managed" and long_shell_job(effective_timeout) and completion_mode == "detached":
        raise ValueError("托管长作业必须用 completion_mode=required 等待结果")
    context = {**context, "_shell_completion_mode": completion_mode or "required", "_shell_label": label}
    context["_shell_terminal"] = terminal
    cancel_event = context.get("cancel_event")
    key = _session_key(context, root, session_id) if session_id else None
    if reset_session:
        if key is None:
            raise ValueError("reset_session 需要 session_id")
        _reset_session(key)
    session = _get_session(key, root) if key is not None else None

    def invoke() -> dict[str, Any]:
        base_cwd = Path(str(session["cwd"])) if session is not None else root
        directory = working_dir or str(base_cwd)
        if _is_windows() and shell_type in {"wsl", "bash", "bash_login"}:
            directory = bash_working_dir(directory)
        cwd = _resolve_cwd(directory, root)
        environment = dict(session.get("env", {})) if session is not None else {}
        for name, value in (env or {}).items():
            if not _ENV_KEY_RE.fullmatch(str(name)):
                raise ValueError(f"无效环境变量名: {name}")
            _set_environment_value(environment, str(name), str(value))
            if session is not None:
                _set_environment_value(
                    session.setdefault("env", {}), str(name), str(value)
                )
        result = (
            _start_background(
                command.strip(),
                cwd=cwd,
                environment=environment,
                shell_type=shell_type,
                context=context,
                timeout=effective_timeout,
                cancel_event=cancel_event,
                lifetime=lifetime,
                show_terminal=show_terminal,
            )
            if background
            else _execute(
                command.strip(),
                cwd=cwd,
                environment=environment,
                stdin=stdin,
                timeout=cast(float, effective_timeout),
                cancel_event=cancel_event,
                session=session,
                shell_type=shell_type,
                chain_timeout_mode=chain_timeout_mode,
                show_terminal=show_terminal,
                isolated=context.get("_tool_process_isolated") is True,
                own_shell_group=context.get("_shell_owner_group") is True,
                report_command_started=context.get("_report_shell_command_started"),
                report_snapshot=context.get("_report_tool_snapshot"),
            )
        )
        hint = _failure_hint(
            command.strip(), str(result.get("shell_type") or shell_type), result
        )
        if hint:
            result = {**result, "hint": hint}
        if session is not None:
            history = session.setdefault("history", [])
            history.append(command.strip())
            del history[:-_SESSION_HISTORY_LIMIT]
            session["last_used"] = _now()
        return {**result, "session_id": session_id}

    if session is None:
        return invoke()
    with session["lock"]:
        return invoke()
