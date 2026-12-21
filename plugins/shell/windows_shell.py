"""Windows-specific interpreter discovery. Execution stays in process_runtime."""

from __future__ import annotations

import os
from pathlib import Path
import re


_RUNTIMES = Path(__file__).resolve().parent / "runtimes" / "windows"


def bash_working_dir(value: str) -> str:
    """Translate a drive mount before validating the host-side cwd."""
    mount = re.fullmatch(r"/mnt/([A-Za-z])(?:/(.*))?", value)
    if mount:
        return f"{mount[1].upper()}:/{mount[2] or ''}"
    return value


def windows_interpreter(shell_type: str, directories: tuple[Path, ...]) -> str | None:
    if shell_type == "wsl":
        root = os.environ.get("SystemRoot")
        if not root or not Path(root).is_absolute():
            return None
        launcher = Path(root) / "System32" / "wsl.exe"
        return str(launcher) if launcher.is_file() else None

    if shell_type == "git_bash":
        # Git for Windows normally exposes just Git\cmd on PATH. git-bash.exe
        # is a terminal launcher; bin\bash.exe is the pipe-friendly interpreter.
        for directory in directories:
            if directory.name.casefold() not in {"cmd", "bin"}:
                continue
            candidate = directory.parent / "bin" / "bash.exe"
            if (directory / "git.exe").is_file() and candidate.is_file():
                return str(candidate.resolve())
        runtime = _RUNTIMES / "git" / "bin" / "bash.exe"
    elif shell_type == "pwsh":
        runtime = _RUNTIMES / "pwsh" / "pwsh.exe"
    else:
        return None
    return str(runtime.resolve()) if runtime.is_file() else None
