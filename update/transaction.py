"""Single-instance update transaction with automatic source rollback."""

from __future__ import annotations

import os
import time
from contextlib import contextmanager
from pathlib import Path
from typing import Callable, Iterator

from ._utils import UpdateError, green, write_json_atomic, yellow
from .backup import make_backup, prune_backups, restore_backup
from .constants import ROOT
from .lock import UpdateLock


class RollbackFailed(UpdateError):
    """Recovery is incomplete; neither another update nor startup is safe."""


def _write_maintenance_marker(path: Path) -> None:
    payload = {
        "pid": os.getpid(),
        "started_at": time.time(),
        "reason": "framework_update",
    }
    write_json_atomic(path, payload)


@contextmanager
def update_transaction(
    *,
    root: Path = ROOT,
    dry_run: bool,
    validate: Callable[[], None] | None = None,
    written_paths: list[str] | None = None,
    planned_paths: tuple[str, ...] = (),
) -> Iterator[Path | None]:
    """Protect one update and restore the source tree after any failure.

    The source plan can include specific hybrid definition files otherwise
    excluded from the broad backup. Unrelated runtime files are left alone.
    Database migrations remain forward-only; their SQLite snapshots are
    retained and recovery is explicit, never an automatic downgrade.
    """

    if dry_run:
        backup_dir = make_backup(root=root, dry_run=True)
        yield backup_dir
        return

    marker = root / ".update.maintenance"
    with UpdateLock(root=root):
        if marker.exists():
            raise UpdateError(f"存在未解除的更新维护标记：{marker}。请先核对备份和源码。")
        if validate is not None:
            validate()
        _write_maintenance_marker(marker)
        recovered = True
        backup_dir: Path | None = None
        try:
            backup_dir = make_backup(root=root, dry_run=False, planned_paths=planned_paths)
            yield backup_dir
            try:
                prune_backups(root=root)
            except OSError as exc:
                # Pruning old snapshots is housekeeping, not a reason to roll
                # back a successfully installed release.
                print(yellow(f"旧备份清理跳过: {exc}"))
        except BaseException as original:
            if backup_dir is not None and (written_paths is None or written_paths):
                recovered = False
                try:
                    print(yellow("更新失败，正在从更新前备份自动恢复源码..."))
                    restore_backup(
                        backup_dir=backup_dir, root=root,
                        written_paths=None if written_paths is None else tuple(written_paths),
                    )
                    recovered = True
                    print(green("源码已恢复到更新前状态"))
                except (Exception, KeyboardInterrupt) as rollback_error:
                    raise RollbackFailed(
                        "更新失败，且自动恢复也失败。"
                        f"原始错误: {original}; 恢复错误: {rollback_error}; "
                        f"备份位置: {backup_dir}"
                    ) from original
            raise
        finally:
            if recovered:
                try:
                    marker.unlink(missing_ok=True)
                except OSError as exc:
                    print(yellow(f"无法清理更新维护标记：{exc}"))
