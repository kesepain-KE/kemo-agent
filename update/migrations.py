"""Post-source-update user skeleton and SQLite initialization steps."""

from __future__ import annotations

from contextlib import closing
from hashlib import sha256
import sqlite3
import stat
from dataclasses import dataclass
from datetime import datetime, timezone
import json
from pathlib import Path
from typing import Any
from uuid import uuid4

from ._utils import UpdateError, green, write_bytes_atomic
from .file_plan import regular_path
from .constants import ROOT


def _user_directories(root: Path) -> list[Path]:
    users_dir = root / "users"
    regular_path(root, users_dir)
    if not users_dir.is_dir():
        return []
    result = []
    for path in sorted(users_dir.iterdir()):
        if path.name.startswith("_"):
            continue
        regular_path(root, path)
        if path.is_dir() and (path / "user_config.yaml").is_file():
            regular_path(root, path / "user_config.yaml")
            result.append(path)
    return result


@dataclass(frozen=True)
class DatabaseBackups:
    root: Path
    directory: Path | None
    dry_run: bool = False
    manifest_digest: str = ""


def _file(root: Path, path: Path) -> bool:
    regular_path(root, path)
    try:
        info = path.lstat()
    except FileNotFoundError:
        return False
    if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
        raise UpdateError(f"不是独立常规文件：{path}")
    return True


def _inventory(root: Path) -> dict[Path, str]:
    from run.infra import storage_paths as slots

    result = {}

    def add(path: Path, kind: str):
        exists = _file(root, path)
        for suffix in ("-wal", "-shm", "-journal"):
            if _file(root, path.with_name(path.name + suffix)) and not exists:
                raise UpdateError(f"SQLite 主文件缺失，仍有边车：{path}")
        if exists:
            result[path] = kind
        if kind == "memory" and _file(root, path.with_name("memory.control")) and not exists:
            raise UpdateError("记忆数据库缺失，禁止跨越独立控制水位")

    for user in _user_directories(root):
        for kind, name in {**slots.USER_DATABASES, **slots.UPDATE_ONLY}.items():
            add(user / name, kind)
        stores = user / slots.PRIVATE_STORES
        regular_path(root, stores)
        if stores.is_dir():
            for task in sorted(stores.iterdir()):
                if slots.SUBAGENT_ID.fullmatch(task.name):
                    regular_path(root, task)
                    add(task / "cards.sqlite3", "subagent")
    add(root / slots.LOG_DATABASE, "logs")
    return result


def runtime_database_paths(root: Path) -> tuple[Path, ...]:
    return tuple(_inventory(root))


def _anchor(root: Path, database: Path, *, snapshot: bool = False) -> bytes:
    from run.memory import check_control_anchor

    marker = database.with_name("memory.control")
    data = marker.read_bytes() if _file(root, marker) else b""
    # Only the standalone, verified backup is immutable. Never ignore a live WAL.
    uri = database.as_uri() + ("?mode=ro&immutable=1" if snapshot else "?mode=ro")
    with closing(sqlite3.connect(uri, uri=True)) as db:
        check_control_anchor(db, database)
    return data


def _describe_private_stores(directory: Path, entries: list[dict[str, Any]]) -> None:
    """Annotate the offline copy only. A review candidate is NOT deletion consent."""
    by_user = {}
    for entry in entries:
        if entry["kind"] == "subagent":
            by_user.setdefault(Path(entry["source"]).parts[1], []).append(entry)
            entry["retention"] = "protected"
    for ledger in entries:
        if ledger["kind"] != "agents":
            continue
        tasks = by_user.get(Path(ledger["source"]).parts[1])
        if not tasks:
            continue
        uri = (directory / ledger["backup"]).as_uri() + "?mode=ro&immutable=1"
        with closing(sqlite3.connect(uri, uri=True)) as db:
            columns = {row[1] for row in db.execute("PRAGMA table_info(agent_tasks)")}
            if not {"id", "record"} <= columns:
                continue  # Older task ledgers have no reliable retirement evidence.
            for task in tasks:
                task_id = Path(task["source"]).parent.name
                row = db.execute("SELECT record FROM agent_tasks WHERE id=?", (task_id,)).fetchone()
                if not row:
                    continue
                try:
                    state = json.loads(row[0])
                except (TypeError, ValueError):
                    continue
                if (isinstance(state, dict) and state.get("id") == task_id and state.get("status") == "completed"
                        and state.get("execution_live") is False and state.get("resumable") is False
                        and state.get("finished_at") and not any(state.get(k) for k in (
                            "background_jobs", "plan", "_plan_persistence", "error", "pending_decisions"))):
                    task["retention"] = "manual_review"


def backup_runtime_databases(*, root: Path = ROOT, dry_run: bool) -> DatabaseBackups:
    """Finish all SQLite snapshots before initialization, with writers stopped."""
    root = root.resolve()
    paths = _inventory(root)
    if dry_run:
        print(f"[dry-run] 将在初始化前使用 SQLite backup API 备份 {len(paths)} 个现有数据库")
        return DatabaseBackups(root, None, dry_run=True)
    if not paths:
        return DatabaseBackups(root, None)
    stamp = datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S-%f")
    directory = root / "runtime/db_backups" / f"update-{stamp}-{uuid4().hex[:8]}"
    try:
        from run.infra import backup_database

        regular_path(root, directory)
        directory.mkdir(parents=True, mode=0o700)
        entries = []
        for index, (source, kind) in enumerate(paths.items(), 1):
            relative = source.relative_to(root)
            # Flatten long task paths, including SQLite partial and journal suffixes on Windows.
            destination = directory / (f"tasks/{index}.sqlite3" if kind == "subagent" else relative)
            print(f"[SQLite {index}/{len(paths)}] 正在备份 {kind}", flush=True)
            control = _anchor(root, source) if kind == "memory" else b""
            backup_database(source, destination)
            entry: dict[str, Any] = {
                "source": relative.as_posix(), "backup": destination.relative_to(directory).as_posix(),
                "kind": kind, "bytes": destination.stat().st_size,
            }
            if kind == "memory":
                if control:
                    marker = destination.with_name("memory.control")
                    with marker.open("xb") as stream:
                        stream.write(control)
                    entry["control"] = marker.relative_to(directory).as_posix()
                    entry["control_sha256"] = sha256(control).hexdigest()
                if (_anchor(directory, destination, snapshot=True) != control
                        or _anchor(root, source) != control):
                    raise UpdateError("备份期间记忆控制水位发生变化")
            entries.append(entry)
        _describe_private_stores(directory, entries)
        manifest = json.dumps({"status": "complete", "databases": entries}, ensure_ascii=False, indent=2)
        write_bytes_atomic(directory / "manifest.json", manifest.encode("utf-8"))
        print(green(f"更新前 SQLite 备份已完成：{directory}（{len(entries)} 个库）"))
        return DatabaseBackups(root, directory, manifest_digest=sha256(manifest.encode("utf-8")).hexdigest())
    except Exception as exc:
        raise UpdateError(
            f"更新前 SQLite 备份失败，未开始数据库初始化；已生成文件保留于 {directory}；原因：{exc}"
        ) from exc


def _database_backups(
    root: Path, backups: DatabaseBackups | None
) -> DatabaseBackups:
    if backups is None:
        return backup_runtime_databases(root=root, dry_run=False)
    if backups.root != root.resolve():
        raise UpdateError("数据库备份与初始化的安装根不匹配")
    if backups.dry_run:
        raise UpdateError("dry-run 数据库备份不能用于真实初始化")
    if backups.directory is not None:
        manifest = backups.directory / "manifest.json"
        payload = manifest.read_bytes() if _file(root, manifest) else b""
        if not payload or sha256(payload).hexdigest() != backups.manifest_digest:
            raise UpdateError("数据库备份清单不完整或已变化，拒绝初始化")
        data = json.loads(payload)
        if data.get("status") != "complete" or not data.get("databases"):
            raise UpdateError("数据库备份集不完整，拒绝初始化")
        for entry in data["databases"]:
            relative = Path(entry["source"])
            target = Path(entry["backup"])
            if any(p.anchor or ".." in p.parts for p in (relative, target)):
                raise UpdateError("数据库备份清单路径无效")
            saved = backups.directory / target
            if not _file(root, saved) or saved.stat().st_size != entry.get("bytes"):
                raise UpdateError("数据库备份集不完整，拒绝初始化")
            if saved.name == "memory.sqlite3":
                control = _anchor(backups.directory, saved, snapshot=True)
                live = root / relative
                if (not _file(root, live) or _anchor(root, live) != control or
                        (sha256(control).hexdigest() if control else None) != entry.get("control_sha256")):
                    raise UpdateError("记忆控制水位已变化，拒绝复用旧备份")
    return backups


def _recovery_hint(backups: DatabaseBackups | None) -> str:
    if backups is None or backups.directory is None:
        return ""
    return (
        f"；更新前数据库备份：{backups.directory}。恢复前停止所有框架进程，"
        "保留现有数据库及 WAL/SHM，按 manifest.json 对应路径使用 SQLite backup API 恢复；"
        "记忆库须与现有最新 memory.control 一致，禁止回退控制水位。源码自动回滚不等于数据库已经恢复。单库恢复命令示例见 "
        "knowledge/global/runtime/storage-and-persistence.md 的“手工恢复单库”"
    )


def migrate_user_skeletons(*, root: Path = ROOT, dry_run: bool) -> None:
    candidates = _user_directories(root)
    if not candidates:
        return
    try:
        from run.config import (
            ensure_user_skeleton,
            inspect_user_skeleton,
        )

        if dry_run:
            missing_count = 0
            blocked: list[str] = []
            for user_dir in candidates:
                missing, issues = inspect_user_skeleton(user_dir)
                missing_count += len(missing)
                blocked.extend(f"{user_dir.name}/{item}" for item in issues)
            print(
                f"[dry-run] 将检查 {len(candidates)} 个用户，"
                f"补齐 {missing_count} 项目录骨架"
            )
            if blocked:
                print("[dry-run] 跳过不安全或无效路径：" + ", ".join(blocked))
            return

        created_count = 0
        blocked: list[str] = []
        for user_dir in candidates:
            issues: list[str] = []
            created_count += len(ensure_user_skeleton(user_dir, issues=issues))
            blocked.extend(f"{user_dir.name}/{item}" for item in issues)
        print(
            green(
                f"用户目录骨架已补齐: {len(candidates)} 个用户，"
                f"新增 {created_count} 项目录"
            )
        )
        if blocked:
            print("警告: 跳过不安全或无效路径：" + ", ".join(blocked))
    except Exception as exc:
        raise UpdateError(f"用户目录骨架补齐失败：{exc}") from exc


def initialize_user_memory_databases(
    *, root: Path = ROOT, dry_run: bool, backups: DatabaseBackups | None = None
) -> None:
    """Initialize the SQLite memory store without importing legacy files."""

    candidates = _user_directories(root)
    if not candidates:
        return
    if dry_run:
        print(f"[dry-run] 将初始化 {len(candidates)} 个用户的 SQLite 记忆库")
        return
    try:
        backups = _database_backups(root, backups)
        from run.memory import connection

        for path in candidates:
            with connection(root, path.name):
                pass
        print(green(f"用户 SQLite 记忆库已就绪: {len(candidates)} 个用户"))
    except Exception as exc:
        raise UpdateError(f"用户 SQLite 记忆库初始化失败：{exc}{_recovery_hint(backups)}") from exc


def initialize_runtime_state_databases(
    *, root: Path = ROOT, dry_run: bool, backups: DatabaseBackups | None = None
) -> None:
    """Relocate CardStream if needed, then initialize current SQLite stores."""

    users = _user_directories(root)
    if dry_run:
        print(f"[dry-run] 将初始化 {len(users)} 个用户的运行状态数据库")
        return
    try:
        backups = _database_backups(root, backups)
        from message.state import ProcessedMessageStore
        from run.history import connection
        from run.infra import LogStore
        from run.tasks import PlanStore

        for user_path in users:
            _relocate_card_database(root, user_path)
            with connection(root, user_path.name):
                pass
            ProcessedMessageStore(root, user_path.name).recover_interrupted()
            PlanStore(root, user_path.name).list_plans()
        LogStore(root).list_cron("__system__", limit=1)
        print(green("运行状态 SQLite 数据库已就绪"))
    except UpdateError:
        raise
    except Exception as exc:
        raise UpdateError(f"运行状态 SQLite 初始化失败：{exc}{_recovery_hint(backups)}") from exc


def _relocate_card_database(root: Path, user_path: Path) -> None:
    """Move the previous CardStream location during a stopped, backed-up update."""
    from plugins._creator_security import reject_link_components

    source = user_path / "cards.sqlite3"
    if not source.exists():
        return
    destination = user_path / "history" / "cards.sqlite3"
    reject_link_components(root.resolve(), source, label="CardStream 迁移源")
    reject_link_components(root.resolve(), destination, label="CardStream 迁移目标")
    if not source.is_file() or source.stat().st_nlink > 1:
        raise UpdateError(f"CardStream 迁移源必须是非链接普通文件：{source}")
    if destination.exists():
        raise UpdateError(f"CardStream 新旧位置同时存在数据库，拒绝覆盖：{source}；{destination}")
    with closing(sqlite3.connect(source, timeout=5.0)) as database:
        if database.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()[0] != 0:
            raise UpdateError(f"CardStream WAL 仍被占用，未移动数据库：{source}")
    destination.parent.mkdir(parents=True, exist_ok=True)
    source.rename(destination)
