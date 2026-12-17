"""Path ordering and offline directory enumeration for file-space search."""
from __future__ import annotations

import os
from pathlib import Path
import platform
import re
import struct
import subprocess

from run.infra.process_utils import hidden_subprocess_kwargs


_NUMBER_PART = re.compile(r"(\d+)")


def natural_path_key(value: str | Path) -> tuple[tuple[int, object], ...]:
    """Return a case-insensitive natural key for a complete relative path."""

    rendered = value.as_posix() if isinstance(value, Path) else str(value).replace("\\", "/")
    parts: list[tuple[int, object]] = []
    for part in _NUMBER_PART.split(rendered.casefold()):
        if not part:
            continue
        parts.append((0, int(part)) if part.isdigit() else (1, part))
    return tuple(parts)


class FileSearchError(RuntimeError):
    pass


def _fd_binary() -> Path:
    system = platform.system().lower()
    machine = platform.machine().lower()
    arch = {"amd64": "x64", "x86_64": "x64", "aarch64": "arm64"}.get(machine, machine)
    if system == "windows" and struct.calcsize("P") == 4:
        arch = "x86"
    name = "fd.exe" if system == "windows" else "fd"
    return Path(__file__).resolve().with_name("fd_assets") / f"{system}-{arch}" / name


def enumerate_search_paths(directory: Path, *, max_entries: int, max_depth: int) -> tuple[list[str], bool]:
    """Return relative file and directory paths, and whether the result is partial."""
    if not directory.is_dir():
        return [], False
    binary = _fd_binary()
    args = [
        str(binary), "--base-directory", str(directory.absolute()),
        "--type=file", "--type=directory", "--no-follow", "--no-ignore",
        "--exclude=__pycache__", "--show-errors", "--threads=4",
        "--strip-cwd-prefix=always", "--path-separator=/", "--color=never", "--print0",
        f"--max-results={max_entries + 1}", f"--max-depth={max_depth}", "--", "",
    ]
    env = {key: os.environ[key] for key in ("SYSTEMROOT",) if key in os.environ}
    try:
        result = subprocess.run(
            args, cwd=binary.parent, env=env, stdin=subprocess.DEVNULL, capture_output=True,
            check=True, timeout=8, **hidden_subprocess_kwargs(),
        )
    except subprocess.TimeoutExpired as exc:
        raise FileSearchError("文件搜索超时，请重试") from exc
    except (OSError, subprocess.CalledProcessError) as exc:
        raise FileSearchError("内置文件搜索组件未能运行") from exc

    raw = result.stdout.split(b"\0")[:-1]
    partial = len(raw) > max_entries or bool(result.stderr)
    paths = []
    for path in raw[:max_entries]:
        try:
            paths.append(path.decode("utf-8").removesuffix("/"))
        except UnicodeDecodeError:
            partial = True
    return paths, partial
