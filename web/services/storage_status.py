"""On-demand file lengths and Web process counters, never a database connection."""
from __future__ import annotations

from pathlib import Path
import shutil
import stat
from typing import Any

import psutil

from run.config import _contains_reparse_point, user_dir


def _size(root: Path, path: Path) -> int | None:
    if _contains_reparse_point(path, root):
        raise OSError("路径不可用")
    try:
        info = path.lstat()
    except FileNotFoundError:
        return None
    if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
        raise OSError("不是独立常规文件")
    return info.st_size


def _database(root: Path, key: str, path: Path) -> dict[str, Any]:
    try:
        main = _size(root, path)
        wal = _size(root, path.with_name(path.name + "-wal"))
    except OSError:
        return {"key": key, "state": "unavailable", "main_bytes": None, "wal_bytes": None}
    state = "available" if main is not None else "missing" if wal is None else "unavailable"
    return {"key": key, "state": state, "main_bytes": main, "wal_bytes": wal or 0}


def storage_status(root: Path, user: str) -> dict[str, Any]:
    directory = user_dir(user, root)
    paths = {
        "history": directory / "history/cards.sqlite3",
        "memory": directory / "improve/memory.sqlite3",
        "agents": directory / "runtime/agent_tasks.sqlite3",
        "plans": directory / "task_plan/task_plans.sqlite3",
        "usage": directory / "runtime/token_usage.sqlite3",
        "logs": root / "runtime/logs.sqlite3",
    }
    databases = [_database(root, key, path) for key, path in paths.items()]
    complete = all(item["state"] != "unavailable" for item in databases)
    total = sum((item["main_bytes"] or 0) + item["wal_bytes"] for item in databases) if complete else None
    try:
        free = shutil.disk_usage(root).free
    except OSError:
        free = None
    rss = read = written = started = None
    try:
        process = psutil.Process()
        rss = process.memory_info().rss
        started = process.create_time()
        counters = process.io_counters()
        read, written = counters.read_bytes, counters.write_bytes
    except (psutil.Error, OSError, AttributeError, NotImplementedError):
        pass  # Some platforms have RSS but no per-process I/O counters.
    return {
        "databases": databases, "total_bytes": total, "disk_free_bytes": free,
        "rss_bytes": rss, "read_bytes": read, "write_bytes": written, "process_started_at": started,
    }
