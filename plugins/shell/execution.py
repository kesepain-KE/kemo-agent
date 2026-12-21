"""Process execution pipeline used by the shell tool facade."""

from __future__ import annotations

from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from plugins.shell.tool import (
        Path as Path,
        ProcessRuntimeDependencies as ProcessRuntimeDependencies,
        _builtin as _builtin,
        _decode_output as _decode_output,
        _is_builtin_command as _is_builtin_command,
        _is_windows as _is_windows,
        _isolate_shell_environment as _isolate_shell_environment,
        _merged_shell_environment as _merged_shell_environment,
        _powershell_script as _powershell_script,
        _resolve_shell as _resolve_shell,
        _set_environment_value as _set_environment_value,
        _split_chain as _split_chain,
        _truncate as _truncate,
        cancel_background_job as cancel_background_job,
        cancellable_subprocess_kwargs as cancellable_subprocess_kwargs,
        detached_subprocess_kwargs as detached_subprocess_kwargs,
        hashlib as hashlib,
        os as os,
        hidden_subprocess_kwargs as hidden_subprocess_kwargs,
        prepare_background_job as prepare_background_job,
        process_snapshot as process_snapshot,
        public_background_job as public_background_job,
        read_background_job as read_background_job,
        reconcile_background_job as reconcile_background_job,
        run_process as run_process,
        start_background as start_background,
        subprocess as subprocess,
        sys as sys,
        terminate_process_tree as terminate_process_tree,
        threading as threading,
        time as time,
        update_background_job as update_background_job,
        visible_subprocess_kwargs as visible_subprocess_kwargs,
        write_job_request as write_job_request,
    )

from typing import Any, Callable, cast

def _process_command(
    command: str,
    shell_type: str,
    *,
    environment: dict[str, str],
    cwd: Path,
) -> tuple[str | list[str], bool, str]:
    resolved_shell_type, executable = _resolve_shell(
        command,
        shell_type,
        environment=environment,
        cwd=cwd,
    )
    if resolved_shell_type == "cmd":
        if _is_windows():
            # list2cmdline escapes a quoted command for the C runtime, but
            # cmd.exe parses /c with different rules and sees the backslashes
            # as literal characters.  Build the one Windows command line that
            # cmd owns, with /d disabling per-user AutoRun scripts.
            executable_arg = subprocess.list2cmdline([executable])
            process_command: str | list[str] = (
                f'{executable_arg} /d /s /c "{command}"'
            )
        else:
            process_command = [executable, "/d", "/c", command]
    elif resolved_shell_type == "powershell":
        process_command = [
            executable,
            "-NoProfile",
            "-NonInteractive",
            "-Command",
            _powershell_script(command, modern=False),
        ]
    elif resolved_shell_type == "pwsh":
        process_command = [
            executable,
            "-NoLogo",
            "-NoProfile",
            "-NonInteractive",
            "-Command",
            _powershell_script(command, modern=True),
        ]
    elif resolved_shell_type == "sh":
        process_command = [executable, "-c", command]
    elif resolved_shell_type in {"bash", "bash_login", "wsl", "git_bash"}:
        launch = [executable, "--exec", "bash"] if resolved_shell_type == "wsl" else [executable]
        if (
            resolved_shell_type in {"bash", "bash_login"}
            and _is_windows()
            and (system_root := os.environ.get("SystemRoot"))
        ):
            legacy_launcher = Path(system_root) / "System32" / "bash.exe"
            if Path(executable) == legacy_launcher:
                # The WSL bash.exe shim reparses the payload in the default
                # Linux shell. --exec passes the intact command to Bash.
                launch = [str(legacy_launcher.with_name("wsl.exe")), "--exec", "bash"]
        options = (
            ["-l"] if resolved_shell_type == "bash_login" else ["--noprofile", "--norc"]
        )
        process_command = [*launch, *options, "-c", command]
    elif resolved_shell_type == "zsh":
        process_command = [executable, "-f", "-c", command]
    elif resolved_shell_type == "zsh_login":
        process_command = [executable, "-l", "-c", command]
    elif resolved_shell_type == "fish":
        process_command = [executable, "--no-config", "-c", command]
    elif resolved_shell_type == "fish_login":
        process_command = [executable, "-l", "-c", command]
    else:
        raise AssertionError(f"未处理的命令解释器: {resolved_shell_type}")
    # The selected executable owns the command grammar.  Avoid shell=True so
    # Python never inserts a second implicit shell with platform-dependent
    # quoting, profile loading or process-tree behavior.
    return process_command, False, resolved_shell_type


def _prepare_process_command(
    command: str,
    shell_type: str,
    *,
    env_extra: dict[str, str],
    cwd: Path,
) -> tuple[str | list[str], bool, str, dict[str, str]]:
    """Resolve one interpreter from the same environment the child receives."""

    merged_environment = _merged_shell_environment(env_extra)
    process_command, use_shell, resolved_shell_type = _process_command(
        command,
        shell_type,
        environment=merged_environment,
        cwd=cwd,
    )
    environment = _isolate_shell_environment(
        merged_environment,
        env_extra=env_extra,
        resolved_shell_type=resolved_shell_type,
    )
    if (
        _is_windows()
        and (system_root := os.environ.get("SystemRoot"))
        and isinstance(process_command, list)
        and Path(process_command[0]) == Path(system_root) / "System32" / "wsl.exe"
    ):
        # WSL diagnostics and Bash output share the same stderr pipe.
        _set_environment_value(environment, "WSL_UTF8", "1")
    return process_command, use_shell, resolved_shell_type, environment


def _process_runtime_dependencies() -> ProcessRuntimeDependencies:
    return ProcessRuntimeDependencies(
        prepare_process_command=_prepare_process_command,
        subprocess=subprocess,
        time=time,
        hashlib=hashlib,
        sys=sys,
        decode_output=_decode_output,
        truncate=_truncate,
        visible_subprocess_kwargs=visible_subprocess_kwargs,
        hidden_subprocess_kwargs=hidden_subprocess_kwargs,
        cancellable_subprocess_kwargs=cancellable_subprocess_kwargs,
        detached_subprocess_kwargs=detached_subprocess_kwargs,
        terminate_process_tree=terminate_process_tree,
        process_snapshot=process_snapshot,
        prepare_background_job=prepare_background_job,
        write_job_request=write_job_request,
        update_background_job=update_background_job,
        read_background_job=read_background_job,
        cancel_background_job=cancel_background_job,
        reconcile_background_job=reconcile_background_job,
        public_background_job=public_background_job,
    )


def _run_process(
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
) -> dict[str, Any]:
    return run_process(
        command, cwd=cwd, env_extra=env_extra, stdin=stdin, timeout=timeout,
        is_cancelled=is_cancelled, shell_type=shell_type, show_terminal=show_terminal,
        isolated=isolated, own_shell_group=own_shell_group,
        report_command_started=report_command_started, report_snapshot=report_snapshot,
        deps=_process_runtime_dependencies(),
    )


def _start_background(
    command: str,
    *,
    cwd: Path,
    environment: dict[str, str],
    shell_type: str,
    context: dict[str, Any],
    timeout: float | None,
    cancel_event: threading.Event | None,
    lifetime: str = "managed",
    show_terminal: bool = False,
) -> dict[str, Any]:
    return start_background(
        command, cwd=cwd, environment=environment, shell_type=shell_type,
        context=context, timeout=timeout, cancel_event=cancel_event, lifetime=lifetime,
        show_terminal=show_terminal, deps=_process_runtime_dependencies(),
        source_root=Path(__file__).resolve().parents[2],
    )


def _execute(
    command: str,
    *,
    cwd: Path,
    environment: dict[str, str],
    stdin: str,
    timeout: float,
    cancel_event: Any,
    session: dict[str, Any] | None,
    shell_type: str = "auto",
    chain_timeout_mode: str = "total",
    show_terminal: bool = False,
    isolated: bool = False,
    own_shell_group: bool = False,
    report_command_started: Callable[[dict[str, Any]], None] | None = None,
    report_snapshot: Callable[[dict[str, Any]], None] | None = None,
) -> dict[str, Any]:
    commands: list[str] = []
    operators: list[str] = []
    if shell_type == "auto":
        try:
            commands, operators = _split_chain(command)
        except ValueError:
            # Native interpreters own their full grammar. A framework parser must
            # not reject valid PowerShell/Bash constructs merely because it cannot
            # understand their quoting or escaping rules.
            commands = []

    if not commands or not all(_is_builtin_command(segment) for segment in commands):
        is_cancelled = getattr(cancel_event, "is_set", None)
        result = _run_process(
            command,
            cwd=cwd,
            env_extra=environment,
            stdin=stdin,
            timeout=timeout,
            is_cancelled=cast(Callable[[], bool], is_cancelled) if callable(is_cancelled) else None,
            shell_type=shell_type,
            show_terminal=show_terminal,
            isolated=isolated,
            own_shell_group=own_shell_group,
            report_command_started=report_command_started,
            report_snapshot=report_snapshot,
        )
        return {**result, "cwd": str(cwd)}

    is_cancelled = getattr(cancel_event, "is_set", None)
    deadline = time.monotonic() + timeout if chain_timeout_mode == "total" else None
    results: list[dict[str, Any]] = []
    current_cwd = cwd
    last: dict[str, Any] | None = None
    runtime_state = (
        session
        if session is not None
        else {"cwd": str(cwd), "env": environment, "history": []}
    )

    for index, segment in enumerate(commands):
        if callable(is_cancelled) and is_cancelled():
            last = {
                "ok": False,
                "output": "命令因用户紧急停止而取消",
                "exit_code": -1,
                "cancelled": True,
            }
            results.append({"command": segment, **last})
            break
        if index:
            operator = operators[index - 1]
            if (operator == "&&" and last is not None and not last["ok"]) or (
                operator == "||" and last is not None and last["ok"]
            ):
                results.append(
                    {"command": segment, "skipped": True, "operator": operator}
                )
                continue
        remaining = timeout if deadline is None else deadline - time.monotonic()
        if remaining <= 0:
            last = {
                "ok": False,
                "output": f"命令链超时 ({timeout:g}s)",
                "exit_code": -1,
                "timed_out": True,
            }
        else:
            builtin = _builtin(segment, runtime_state, current_cwd)
            assert builtin is not None
            last = builtin
            current_cwd = Path(str(builtin.get("cwd") or current_cwd))
            for name, value in runtime_state.get("env", {}).items():
                _set_environment_value(environment, name, value)
        results.append({"command": segment, **last})

    assert last is not None
    if len(commands) == 1:
        return {**last, "cwd": str(current_cwd), "shell_type": "builtin"}
    rendered = []
    for index, result in enumerate(results, 1):
        if result.get("skipped"):
            rendered.append(
                f"[{index}] skipped ({result['operator']}): {result['command']}"
            )
        else:
            rendered.append(
                f"[{index}] {result['command']}\n{result.get('output', '')}"
            )
    output, truncated = _truncate("\n\n".join(rendered))
    return {
        "ok": bool(last["ok"]),
        "output": output,
        "exit_code": int(last.get("exit_code", 0)),
        "timed_out": bool(last.get("timed_out", False)),
        "truncated": truncated,
        "chain": results,
        "cwd": str(current_cwd),
        "shell_type": "builtin",
    }


_OWNED = {name for name in (
    "_process_command", "_prepare_process_command", "_process_runtime_dependencies",
    "_run_process", "_start_background", "_execute",
)}
_IMPLEMENTATIONS = {name: globals()[name] for name in _OWNED}

def configure(context: dict[str, Any]) -> None:
    """Bind facade dependencies while retaining local implementation functions."""
    for name, value in context.items():
        if name.startswith("__"):
            continue
        if name in _OWNED and getattr(value, "__shell_execution_wrapper__", False):
            globals()[name] = _IMPLEMENTATIONS[name]
        else:
            globals()[name] = value

def invoke(name: str, *args: Any, **kwargs: Any) -> Any:
    return _IMPLEMENTATIONS[name](*args, **kwargs)
