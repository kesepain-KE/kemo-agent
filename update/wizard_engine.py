"""Build and revalidate the source updater's read-only plan."""

from __future__ import annotations

import os
import shutil
import subprocess
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

from ._utils import UpdateError, _resolve_npm_command, console_subprocess_kwargs, read_json
from .backup import backup_source_size
from .config_plan import ConfigPlan, GLOBAL_CONFIG, plan_config
from .dispatcher import run_modules
from .file_plan import FilePlan, regular_path
from .migrations import runtime_database_paths


BASELINE = ".kemo-source-update.json"
NOT_SNAPSHOTTED = (
    "store/data/（市场库及市场用户安装数据、问卷配置和凭据）",
    "users/（用户文件及子智能体账本，所列 SQLite 快照除外）",
    "runtime/（普通文本日志和其他运行文件，日志 SQLite 快照除外）",
    "knowledge/share/（共享资料）",
    "kemo.yaml、config/message_config.json（实例凭据与消息账号映射）",
)


@dataclass(frozen=True)
class StageUpdate:
    index: int
    title: str
    status: Literal["running", "succeeded", "failed", "skipped"]
    started_at: float | None = None
    finished_at: float | None = None


@dataclass
class UpdatePlan:
    root: Path
    source: Path
    revision: str
    current: str
    target: str
    modules: tuple[str, ...]
    files: FilePlan
    config: ConfigPlan | None
    databases: tuple[str, ...]
    build_web: bool
    refresh_deps: bool
    local_changes: tuple[str, ...]
    unknown_baseline: tuple[str, ...]
    baseline: dict[str, str]

    def equivalent(self, other: UpdatePlan) -> bool:
        return (
            self.revision == other.revision
            and self.config == other.config
            and self.databases == other.databases
            and self.files.changes == other.files.changes
            and self.files.empty_dirs == other.files.empty_dirs
            and self.local_changes == other.local_changes
            and self.unknown_baseline == other.unknown_baseline
            and self.baseline == other.baseline
        )


def _git_names(root: Path, args: list[str]) -> list[str]:
    result = subprocess.run(
        ["git", "--no-optional-locks", "-C", str(root), *args],
        capture_output=True, **console_subprocess_kwargs(),
    )
    if result.returncode:
        raise UpdateError("无法读取本地 Git 基线；请检查安装目录的 Git 状态后重试。")
    return result.stdout.decode("utf-8").split("\0")


def _check_local_changes(files: FilePlan) -> tuple[tuple[str, ...], tuple[str, ...], dict[str, str]]:
    path = files.root / BASELINE
    regular_path(files.root, path)
    before = read_json(path) if path.is_file() else {}
    if any(not isinstance(value, str) or len(value) != 64 for value in before.values()):
        raise UpdateError(f"本地源码基线无效：{path}")
    by_path = {os.path.normcase(name): name for name in before}
    candidates = [c for c in files.changes.values() if c.path not in files.merged]
    tracked: set[str] | None = None
    dirty: set[str] = set()
    if any(os.path.normcase(c.path) not in by_path for c in candidates) and (files.root / ".git").exists():
        tracked = {os.path.normcase(name) for name in _git_names(files.root, ["ls-files", "--cached", "-z"]) if name}
        dirty = {os.path.normcase(s[3:]) for s in _git_names(
            files.root, ["status", "--porcelain=v1", "-z", "--no-renames", "--untracked-files=no"],
        ) if s}
    local, unknown = [], []
    for change in candidates:
        name = change.path
        key = os.path.normcase(name)
        if key in by_path:
            if change.before != before[by_path[key]]:
                local.append(name)
        elif key in dirty:
            local.append(name)
        elif change.before is None:
            continue
        elif tracked is None:
            unknown.append(name)
        elif key not in tracked:
            local.append(name)
    baseline = before.copy()
    for name in files.changes.keys() | files.known.keys():
        previous = by_path.get(os.path.normcase(name))
        if previous is not None:
            baseline.pop(previous)
    return tuple(sorted(local)), tuple(sorted(unknown)), {**baseline, **files.known}


def prepare_plan(
    root: Path, source: Path, *, revision: str, current: str, target: str,
    modules: tuple[str, ...], policy: str, build_web: bool, refresh_deps: bool,
    source_core: str, local_core: str,
) -> UpdatePlan:
    files = FilePlan(root)
    config = plan_config(source, root, policy, source_version=source_core, local_version=local_core) if "core" in modules else None
    results = run_modules(list(modules), source, root, dry_run=True, assume_yes=True, plan=files)
    for result in results:
        if result["status"] in {"partial", "failed"}:
            details = "；".join(str(value) for value in result.get("warnings", ()))
            raise UpdateError(f"{result['module']} 板块无法生成完整计划：{details}")
    local, unknown, baseline = _check_local_changes(files)
    if config is not None and config.content is not None:
        files.write(root / GLOBAL_CONFIG, config.content)
    databases = tuple(p.relative_to(root).as_posix() for p in runtime_database_paths(root)) if "core" in modules else ()
    return UpdatePlan(
        root, source, revision, current, target, modules, files, config, databases,
        build_web, refresh_deps, local, unknown, baseline,
    )


def check_preconditions(plan: UpdatePlan) -> None:
    for name in (".update.maintenance", ".update.lock", ".backups"):
        regular_path(plan.root, plan.root / name)
    if (plan.root / ".update.maintenance").exists():
        raise UpdateError("存在未解除的更新维护标记，请先核对上次更新及其备份。")
    if plan.config is not None and plan.config.problems:
        raise UpdateError("；".join(plan.config.problems))
    if plan.build_web:
        dist = plan.root / "web/frontend/dist"
        regular_path(plan.root, dist)
        if dist.exists() and not dist.is_dir():
            raise UpdateError(f"Web 构建产物路径不是目录：{dist}")
        if not (plan.source / "web/frontend/package.json").is_file():
            raise UpdateError("目标源码缺少 Web 前端构建配置。")
        if not (plan.source / "web/frontend/package-lock.json").is_file():
            raise UpdateError("目标源码缺少 Web 前端 package-lock.json。")
        if not _resolve_npm_command():
            raise UpdateError("未找到 npm，无法构建 Web 前端；请先安装 Node.js/npm。")
    if plan.refresh_deps and not (plan.source / "requirements.txt").is_file():
        raise UpdateError("目标源码缺少 requirements.txt，不能刷新 Python 依赖。")
    snapshot_bytes = sum(
        file.stat().st_size
        for name in plan.databases
        for file in (plan.root / name, plan.root / (name + "-wal"))
        if file.is_file()
    )
    minimum = backup_source_size(plan.root, planned_paths=tuple(plan.files.changes)) + snapshot_bytes
    free = shutil.disk_usage(plan.root).free
    if free < minimum:
        raise UpdateError(f"磁盘空间不足以创建更新备份：至少需要 {minimum:,} 字节，剩余 {free:,} 字节。")
