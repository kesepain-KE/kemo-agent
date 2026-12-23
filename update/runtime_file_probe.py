"""Read-only subprocess for native file-handle inspection; never imports runtime."""
from __future__ import annotations

import json
import os
from collections.abc import Iterator
from pathlib import Path
import stat
import sys

import psutil


_DATABASE_SUFFIXES = tuple(
    extension + suffix
    for extension in (".sqlite3", ".sqlite", ".db")
    for suffix in ("", "-wal", "-shm", "-journal")
)


def _process(pid: int, started_at: float) -> psutil.Process:
    process = psutil.Process(pid)
    if process.create_time() != started_at:
        raise ValueError("process identity changed")
    return process


def _installation_databases(directory: Path, depth: int = 0) -> Iterator[str]:
    if depth > 32:
        raise ValueError("incomplete installation inspection")
    with os.scandir(directory) as entries:
        for entry in entries:
            name = entry.name.casefold()
            if name == ".git":
                continue
            # A direct child of users/ can be an account named node_modules.
            if name == "node_modules" and not (depth == 1 and directory.name.casefold() == "users"):
                continue
            info = entry.stat(follow_symlinks=False)
            linked = stat.S_ISLNK(info.st_mode) or (
                getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT
            )
            if stat.S_ISDIR(info.st_mode) and not linked:
                if name == "node_modules":
                    try:
                        (Path(entry.path) / "user_config.yaml").lstat()
                    except FileNotFoundError:
                        continue
                yield from _installation_databases(Path(entry.path), depth + 1)
            elif name.endswith(_DATABASE_SUFFIXES):
                if linked or not stat.S_ISREG(info.st_mode):
                    raise ValueError("unsafe database path")
                yield entry.path


def _windows_database_busy(payload: dict) -> bool:
    import _winapi

    for pid, started_at in payload["processes"]:
        try:
            _process(pid, started_at)
        except (psutil.NoSuchProcess, psutil.ZombieProcess):
            continue
    # Inspect the files we protect, not arbitrary foreign handles. A zero share
    # mode conflicts with readers and writers; never create or change a file.
    for path in _installation_databases(Path(payload["root"])):
        try:
            handle = _winapi.CreateFile(path, _winapi.GENERIC_READ, 0, 0, _winapi.OPEN_EXISTING, 0, 0)
        except OSError as exc:
            if exc.winerror == 32:  # ERROR_SHARING_VIOLATION
                return True
            raise
        _winapi.CloseHandle(handle)
    return False


def find_writer(payload: dict) -> int | None:
    root = Path(payload["root"]).resolve()
    for pid, started_at in payload["processes"]:
        try:
            process = _process(pid, started_at)
            for item in process.open_files():
                path = Path(item.path).resolve()
                if (
                    path.is_relative_to(root)
                    and path.name.casefold().endswith(_DATABASE_SUFFIXES)
                    and process.is_running()
                ):
                    return pid
        except (psutil.NoSuchProcess, psutil.ZombieProcess):
            continue
    return None


if __name__ == "__main__":
    try:
        payload = json.load(sys.stdin)
        if sys.platform == "win32":
            busy = _windows_database_busy(payload)
            print(json.dumps({"writer_pid": None, "database_busy": busy}))
            # In-place upgrades may still have a parent that only reads writer_pid.
            if busy:
                sys.exit(3)
        else:
            print(json.dumps({"writer_pid": find_writer(payload)}))
    except Exception:
        # Never emit arguments, credentials, paths or native diagnostics.
        sys.exit(2)
