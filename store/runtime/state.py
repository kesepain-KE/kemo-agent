"""Instance-owned persistence. The AgentScheduler ledger owns execution facts."""

from __future__ import annotations

import json
import os
import sqlite3
import stat
import sys
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path

import yaml

from web.services._io import atomic_write

from .contracts import StoreError, dumps, now
from . import bindings

SOURCE = "store"
ACTIVE = ("preparing", "installing", "verifying", "deploying")
PREVIEW_SECONDS = 600
MAX_PREVIEWS = 4
_UNSAFE_STORAGE = "市场凭据目录或文件的访问权限不安全，未继续操作"

_SCHEMA = """
CREATE TABLE IF NOT EXISTS sources (user TEXT, id TEXT, value TEXT NOT NULL, PRIMARY KEY(user,id));
CREATE TABLE IF NOT EXISTS source_defaults (user TEXT PRIMARY KEY, version INTEGER NOT NULL DEFAULT 1);
CREATE TABLE IF NOT EXISTS favorites (user TEXT, source TEXT, package TEXT, PRIMARY KEY(user,source,package));
CREATE TABLE IF NOT EXISTS settings (user TEXT PRIMARY KEY, agent TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS previews (id TEXT PRIMARY KEY, user TEXT NOT NULL, expires TEXT NOT NULL, value TEXT NOT NULL);
CREATE INDEX IF NOT EXISTS preview_user ON previews(user,expires);
CREATE TABLE IF NOT EXISTS bindings (
    id TEXT PRIMARY KEY, user TEXT NOT NULL, source TEXT NOT NULL, package TEXT NOT NULL, value TEXT NOT NULL,
    UNIQUE(user,source,package)
);
CREATE TABLE IF NOT EXISTS tasks (
    seq INTEGER PRIMARY KEY, id TEXT UNIQUE NOT NULL, user TEXT NOT NULL, request TEXT NOT NULL,
    status TEXT NOT NULL, value TEXT NOT NULL, agent_task TEXT UNIQUE, UNIQUE(user,request)
);
CREATE INDEX IF NOT EXISTS task_queue ON tasks(status,seq);
CREATE INDEX IF NOT EXISTS task_user ON tasks(user,seq);
CREATE TABLE IF NOT EXISTS metrics (name TEXT PRIMARY KEY, value TEXT NOT NULL);
"""


def session(user: str) -> str:
    return f"store-{user}"


def guarded(root: Path, relative: str) -> Path:
    """Contain every host path, including paths that do not yet exist."""
    path = root
    for part in relative.split("/"):
        if part in {"", ".", ".."} or "\\" in part or ":" in part:
            raise StoreError("target_conflict", "目标路径不在市场允许范围")
        path = path / part
        try:
            info = path.lstat()
        except FileNotFoundError:
            continue
        # Windows Python versions that cannot report hard-link counts return 0.
        # Treat only that unknown value as unavailable; known multi-link files
        # remain rejected on every platform.
        unknown_links = os.name == "nt" and info.st_nlink == 0
        if (stat.S_ISLNK(info.st_mode) or getattr(info, "st_file_attributes", 0) & 0x400
                or (not stat.S_ISDIR(info.st_mode)
                    and (not stat.S_ISREG(info.st_mode) or (info.st_nlink != 1 and not unknown_links)))):
            raise StoreError("target_conflict", "目标路径包含链接或特殊文件")
    return path


def private_directory(path: Path, *, require_windows_acl=True) -> None:
    if os.name == "nt" and require_windows_acl and sys.version_info[:2] < (3, 13):
        raise StoreError("secure_storage_unavailable", "Windows 下保存市场密钥需要 Python 3.13 或更新版本")
    try:
        path.mkdir(mode=0o700, exist_ok=True)
    except OSError as exc:
        raise StoreError("secure_storage_unavailable", _UNSAFE_STORAGE, 409) from exc
    if os.name != "nt" or require_windows_acl:
        check_private(path)


def check_private(path: Path, *, directory=True) -> None:
    try:
        info = path.lstat()
        kind = stat.S_ISDIR if directory else stat.S_ISREG
        if (not kind(info.st_mode) or getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT
                or (not directory and info.st_nlink != 1)):
            raise StoreError("secure_storage_unavailable", _UNSAFE_STORAGE, 409)
        if os.name == "nt":
            from ._windows_acl import is_private
            allowed = is_private(path, directory=directory)
        else:
            allowed = info.st_uid == os.getuid() and (not directory or not info.st_mode & 0o077)
    except OSError as exc:
        raise StoreError("secure_storage_unavailable", _UNSAFE_STORAGE, 409) from exc
    if not allowed:
        raise StoreError("secure_storage_unavailable", _UNSAFE_STORAGE, 409)


def write_secret(path: Path, data: bytes) -> None:
    check_private(path.parent)

    def check_temporary(tmp: Path):
        if os.name != "nt":
            tmp.chmod(0o600)
        check_private(tmp, directory=False)

    atomic_write(path, data, check_temporary=check_temporary)


def private_yaml(path: Path, values: dict, *, secret: bool) -> None:
    data = yaml.safe_dump(values, allow_unicode=True).encode("utf-8")
    if secret:
        write_secret(path, data)
    else:
        atomic_write(path, data)
        if os.name != "nt":
            path.chmod(0o600)


class State:
    def __init__(self, root: Path):
        self.root = root.resolve()

    @property
    def directory(self):
        return guarded(self.root, "store/data")

    @contextmanager
    def db(self, *, write=False):
        folder = self.directory
        folder.mkdir(parents=True, exist_ok=True)
        path = guarded(folder, "market.sqlite3")
        guarded(folder, "market.sqlite3-journal")
        db = sqlite3.connect(path, timeout=15, isolation_level=None)
        try:
            db.row_factory = sqlite3.Row
            db.execute("PRAGMA foreign_keys=ON")
            # sqlite3 serializes remote workers; these definitions are idempotent.
            tables = {row["name"] for row in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
            if not {"metrics", "source_defaults"} <= tables:
                db.executescript(_SCHEMA)
            bindings.migrate(db, self.root, path)
            db.execute("BEGIN IMMEDIATE" if write else "BEGIN")
            yield db
            db.commit()
        except BaseException:
            db.rollback()
            raise
        finally:
            db.close()

    def preview(self, db, user, token, *, action=None):
        row = db.execute(
            "SELECT value FROM previews WHERE id=? AND user=? AND expires>?", (token, user, now())
        ).fetchone()
        value = json.loads(row["value"]) if row else None
        if not value or (action and action != value["action"]):
            raise StoreError("preview_expired", "预览已失效，请重新预览并确认", 409)
        return value

    def save_preview(self, user, token, value):
        expires = (datetime.now(timezone.utc) + timedelta(seconds=PREVIEW_SECONDS)).isoformat()
        with self.db(write=True) as db:
            db.execute("DELETE FROM previews WHERE expires<=?", (now(),))
            if db.execute("SELECT count(*) FROM previews WHERE user=?", (user,)).fetchone()[0] >= MAX_PREVIEWS:
                raise StoreError("preview_limit", "待确认预览过多，请稍后重试", 409)
            db.execute("INSERT INTO previews VALUES (?,?,?,?)", (token, user, expires, dumps(value)))
        return expires

    @staticmethod
    def task(row):
        return {**json.loads(row["value"]), "user": row["user"], "store_task_id": row["id"],
                "status": row["status"], "agent_task_id": row["agent_task"]} if row else None

    @staticmethod
    def save_task(db, task):
        data = {k: v for k, v in task.items() if k not in {"status", "store_task_id", "user", "agent_task_id"}}
        db.execute("UPDATE tasks SET status=?, value=? WHERE id=?", (task["status"], dumps(data), task["store_task_id"]))

    def bound(self, user, task_id, source, session_id):
        if source != SOURCE or session_id != session(user) or not task_id or not (self.directory / "market.sqlite3").is_file():
            return None
        with self.db() as db:
            return self.task(db.execute("SELECT * FROM tasks WHERE user=? AND agent_task=?", (user, task_id)).fetchone())

    def queue_active(self):
        if not (self.directory / "market.sqlite3").is_file():
            return False
        with self.db() as db:
            return db.execute("SELECT 1 FROM tasks WHERE status IN ('queued','preparing','installing','verifying','deploying') LIMIT 1").fetchone() is not None


def bind_execution(root, user, store_task_id, agent_task_id, digest, agent):
    state = State(root)
    with state.db(write=True) as db:
        row = state.task(db.execute(
            "SELECT * FROM tasks WHERE user=? AND id=?", (user, store_task_id)
        ).fetchone())
        if (not row or row["status"] not in {"preparing", "deploying"} or row["agent_task_id"] or row.get("cancel_requested")
                or row["agent_digest"] != digest or row["agent_name"] != agent):
            raise StoreError("agent_unavailable", "市场任务不允许绑定此执行", 409)
        db.execute("UPDATE tasks SET agent_task=? WHERE id=?", (agent_task_id, store_task_id))
