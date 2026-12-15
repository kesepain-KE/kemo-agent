"""Backup and restore primitives for updater transactions."""

from __future__ import annotations

import shutil
import time
from pathlib import Path

from ._utils import UpdateError, _is_excluded, _parse_excludes, green, sync_directory, walk_tree, yellow
from .constants import (
    BACKUP_EXCLUDES,
    BACKUP_ABSENT_FILE_MARKERS,
    BACKUP_INCLUDED_FILES,
    BACKUP_KEEP,
    ROLLBACK_MANAGED_FILES,
    ROLLBACK_MANAGED_PATHS,
    ROOT,
)
from .file_plan import regular_path
from .plugins import runtime_excludes


def _extra_files(excludes: tuple[str, ...], planned_paths: tuple[str, ...]) -> set[str]:
    patterns = _parse_excludes(excludes)
    return set(BACKUP_INCLUDED_FILES).union(name for name in planned_paths if _is_excluded(name, *patterns))


def backup_source_size(root: Path, *, planned_paths: tuple[str, ...] = ()) -> int:
    excludes = (*BACKUP_EXCLUDES, *runtime_excludes(root))
    total = sum(path.stat().st_size for _, paths in walk_tree(root, excludes) for path in paths)
    return total + sum((root / name).stat().st_size for name in _extra_files(excludes, planned_paths)
                       if (root / name).is_file())


def make_backup(
    *, root: Path = ROOT, dry_run: bool = False, planned_paths: tuple[str, ...] = (),
) -> Path | None:
    timestamp = time.strftime("%Y%m%d-%H%M%S") + f"-{time.time_ns() % 1_000_000:06d}"
    backup_dir = root / ".backups" / f"update-{timestamp}"
    if dry_run:
        print(f"[dry-run] 将创建备份: {backup_dir}")
        return None
    excludes = (*BACKUP_EXCLUDES, *runtime_excludes(root))
    backup_dir.mkdir(parents=True, exist_ok=False)
    try:
        sync_directory(root, backup_dir, delete=False, excludes=excludes)
        for relative in sorted(_extra_files(excludes, planned_paths)):
            source = root / relative
            regular_path(root, source)
            if source.is_file():
                target = backup_dir / relative
                target.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(source, target, follow_symlinks=False)
            elif relative in BACKUP_ABSENT_FILE_MARKERS:
                marker = backup_dir / BACKUP_ABSENT_FILE_MARKERS[relative]
                marker.parent.mkdir(parents=True, exist_ok=True)
                marker.touch()
    except Exception:
        # An incomplete backup must never be presented as recoverable.
        shutil.rmtree(backup_dir, ignore_errors=True)
        raise
    print(green(f"备份已创建: {backup_dir}"))
    return backup_dir


def prune_backups(*, root: Path = ROOT) -> None:
    backups_root = root / ".backups"
    if not backups_root.is_dir():
        return
    backups = sorted(
        [
            path
            for path in backups_root.iterdir()
            if path.is_dir() and path.name.startswith("update-")
        ],
        key=lambda path: path.stat().st_mtime_ns,
        reverse=True,
    )
    for old in backups[BACKUP_KEEP:]:
        shutil.rmtree(old, ignore_errors=True)
        print(yellow(f"已移除旧备份: {old}"))


def restore_backup(
    *, backup_dir: Path, root: Path = ROOT, written_paths: tuple[str, ...] | None = None,
) -> None:
    """Restore source files while preserving deployment-owned runtime data."""

    if not backup_dir.is_dir():
        raise FileNotFoundError(f"备份不存在: {backup_dir}")
    if written_paths is not None:
        from web.web_build import OUTPUTS
        for name in reversed(dict.fromkeys(written_paths)):
            source, target = backup_dir / name, root / name
            regular_path(root, target)
            if name in OUTPUTS:
                if source.is_dir():
                    sync_directory(source, target, delete=True)
                elif target.is_dir():
                    if not target.resolve().is_relative_to(root.resolve()):
                        raise UpdateError(f"不能删除安装目录外的构建产物：{target}")
                    shutil.rmtree(target)
            elif name.endswith("/"):
                target.mkdir(parents=True, exist_ok=True)
            elif source.is_file():
                target.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(source, target, follow_symlinks=False)
            else:
                target.unlink(missing_ok=True)
        return
    excludes = (
        *BACKUP_EXCLUDES,
        *runtime_excludes(root, snapshot=backup_dir),
        *runtime_excludes(backup_dir),
    )
    # First restore every file present in the snapshot.  Deletion is restricted
    # to known release-managed directories so an unrelated local root path can
    # never be removed merely because backups intentionally exclude it.
    sync_directory(
        backup_dir,
        root,
        delete=False,
        excludes=excludes,
    )
    for relative in BACKUP_INCLUDED_FILES:
        source = backup_dir / relative
        target = root / relative
        if source.is_file():
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(source, target, follow_symlinks=False)
        elif (
            backup_dir / BACKUP_ABSENT_FILE_MARKERS[relative]
        ).is_file():
            target.unlink(missing_ok=True)
    for relative in ROLLBACK_MANAGED_FILES:
        source = backup_dir / relative
        target = root / relative
        if source.exists() or not target.is_file():
            continue
        target.unlink()
    for relative in ROLLBACK_MANAGED_PATHS:
        if relative + "/" in excludes:
            continue
        source = backup_dir / relative
        target = root / relative
        if not source.is_dir() or not target.is_dir():
            continue
        # The deletion pass runs from this subdirectory, so root-relative
        # exclusions must be rebased; basename rules still apply everywhere.
        prefix = relative + "/"
        nested_excludes = tuple(
            item[len(prefix):] if item.startswith(prefix) else item
            for item in excludes
            if item.startswith(prefix) or "/" not in item.rstrip("/")
        )
        sync_directory(
            source,
            target,
            delete=True,
            excludes=nested_excludes,
        )
