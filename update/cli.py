"""Shared command line and transaction entrypoint for the source updater."""

from __future__ import annotations

import argparse
import os
import platform
import subprocess
import sys
import tempfile
import time
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Iterator

from . import wizard
from ._utils import (
    UpdateError,
    command_exists,
    compare_versions,
    format_command,
    green,
    is_interactive,
    read_json,
    redact_text,
    red,
    require_commands,
    run,
    write_json_atomic,
    yellow,
)
from .build import build_web_frontend, refresh_dependencies
from .config_plan import GLOBAL_CONFIG, POLICIES
from .constants import (
    APP_NAME,
    DEFAULT_BRANCH,
    DEFAULT_REPO_URL,
    DEFAULT_REPOSITORY_SLUG,
    MODULES,
    ROOT,
    VERSION_URL_TEMPLATE,
)
from .file_plan import regular_path
from .manifest import (
    ensure_no_downgrade,
    finalize_version_document,
    load_local_version_document,
    load_remote_version_document,
    load_source_version_document,
    print_version_report,
    verify_source_manifest,
    version_for_module,
)
from .migrations import (
    backup_runtime_databases,
    initialize_runtime_state_databases,
    initialize_user_memory_databases,
    migrate_user_skeletons,
)
from .runtime_safety import require_stopped_runtime
from .source import clone_latest, clone_verified, source_revision, verified_revision
from .transaction import RollbackFailed, update_transaction
from .wizard_engine import BASELINE, StageUpdate, UpdatePlan, check_preconditions, prepare_plan


class PlanChanged(UpdateError):
    """The confirmed plan no longer describes the installation."""


@dataclass
class Receipt:
    stage: str = "预检"
    backup: Path | None = None
    database_backup: Path | None = None
    database_init_started: bool = False
    dependencies_started: bool = False
    writes: list[str] | None = None

    def show(self, *, succeeded: bool = False, recovery_failed: bool = False) -> None:
        if not succeeded:
            print(f"  停止阶段：{self.stage}", file=sys.stderr)
            if recovery_failed:
                print("  源码状态：自动恢复失败。不要启动服务或再次更新，先核对备份。", file=sys.stderr)
            else:
                source_result = "已恢复" if self.writes else "未写入"
                print(f"  源码状态：{source_result}", file=sys.stderr)
            config_result = "未写入"
            if GLOBAL_CONFIG in (self.writes or []):
                config_result = "待人工核对" if recovery_failed else "已恢复到更新前"
            print(f"  全局配置：{config_result}", file=sys.stderr)
            if self.dependencies_started:
                print("  依赖环境不自动回滚，重新启动前请核对。", file=sys.stderr)
        if self.backup is not None:
            print(f"  源码备份：{self.backup}")
        if self.database_backup is not None:
            print(f"  数据库快照：{self.database_backup}")
        if not succeeded:
            state = "可能已前向迁移，未自动回滚" if self.database_init_started else "未执行迁移"
            print(f"  数据库状态：{state}", file=sys.stderr)
            if self.writes and not recovery_failed:
                print("  处理建议：保持停机，检查本阶段错误和备份后再试。", file=sys.stderr)


def _print_platform_warning(*, require_git: bool = True) -> None:
    """Print platform guidance without blocking read-only version checks.

    ``--check`` against the default repository only reads the public manifest
    and does not need Git.  Keeping that path independent from an optional
    local Git installation makes health checks usable on a fresh deployment.
    Update operations still pass ``require_git=True`` and fail early with a
    clear message when cloning cannot be performed.
    """

    if platform.system().lower() != "windows":
        return
    if not command_exists("git"):
        if require_git:
            print(yellow("[warning] Windows 上未检测到 git 命令"))
            print(yellow("  请安装 Git for Windows。"))
            raise SystemExit(1)
        print(yellow("[info] Windows 模式 - 版本检查不需要 git，已跳过。"))
        return
    print(yellow("[info] Windows 模式 - 确保 git 命令可从当前终端访问。"))


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Kemo Agent 源码更新向导")
    parser.add_argument("action", nargs="?", choices=("update",), help=argparse.SUPPRESS)
    parser.add_argument(
        "--module", choices=["all", *MODULES], default="all", help="更新板块，默认 all"
    )
    parser.add_argument("--check", action="store_true", help="仅检查本地和远程版本")
    parser.add_argument("--force", action="store_true", help="版本相同时强制重新安装")
    parser.add_argument(
        "--yes", "-y", action="store_true", help="非交互执行；未指定时采用增量保留"
    )
    parser.add_argument("--dry-run", action="store_true", help="仅展示计划的操作，不实际修改")
    parser.add_argument(
        "--skip-web-build",
        action="store_true",
        help="仅允许 dry-run；正式更新必须完成 Web 构建",
    )
    parser.add_argument(
        "--skip-deps",
        action="store_true",
        help="仅允许 dry-run；正式更新必须完成 Python 依赖刷新",
    )
    policies = parser.add_mutually_exclusive_group()
    policies.add_argument("--config-policy", choices=tuple(POLICIES), help="全局配置处理方式")
    policies.add_argument(
        "--replace-global-config",
        dest="config_policy", action="store_const", const="replace",
        help="兼容别名：--config-policy replace",
    )
    parser.add_argument("--overwrite-modified", action="store_true", help="允许备份后覆盖或删除本地修改、无基线的受管文件")
    parser.add_argument("--allow-shorter-log-retention", action="store_true", help="明确允许缩短日志保留期")
    parser.add_argument("--target-root", type=Path, help="从当前已核验的新版 Git 检出更新另一独立源码安装（绝对路径）")
    parser.add_argument("--repo-url", help="Git 仓库 URL")
    parser.add_argument("--branch", help="Git 分支")
    parser.add_argument(
        "--remote-version-url", default="", help="远程 version.json URL 覆盖"
    )
    args = parser.parse_args(sys.argv[1:] if argv is None else argv)
    if args.target_root is not None and (
        args.module != "all" or args.repo_url is not None or args.branch is not None or args.remote_version_url
    ):
        parser.error("--target-root 仅支持全量更新，不能指定远程来源。")
    if args.repo_url is None:
        args.repo_url = DEFAULT_REPO_URL
    if args.branch is None:
        args.branch = DEFAULT_BRANCH
    return args


def _default_remote_url(args: argparse.Namespace) -> str:
    return args.remote_version_url or VERSION_URL_TEMPLATE.format(branch=args.branch)


def _normalized_repo_url(value: str) -> str:
    text = value.strip().replace("\\", "/").rstrip("/").lower()
    if text.endswith(".git"):
        text = text[:-4]
    return text


def _is_default_repository(value: str) -> bool:
    normalized = _normalized_repo_url(value)
    slug = DEFAULT_REPOSITORY_SLUG.lower()
    return normalized == _normalized_repo_url(DEFAULT_REPO_URL) or normalized.endswith(
        "/" + slug
    ) or normalized.endswith(":" + slug)


def _load_remote_for_run(
    args: argparse.Namespace,
    *,
    temporary_root: Path,
) -> tuple[dict, Path | None]:
    """Load one source snapshot and its manifest.

    A custom repository cannot safely use the default GitHub raw manifest, so
    it is cloned first and its own version.json becomes the source of truth.
    For the default repository we fetch the manifest early for a cheap version
    check, then verify it again against the exact clone before writing.
    """

    if args.target_root is not None:
        source = clone_verified(ROOT, temporary_root)
        return load_source_version_document(source), source
    if not _is_default_repository(args.repo_url) and not args.remote_version_url:
        require_commands(["git"])
        source = clone_latest(args.repo_url, args.branch, temporary_root)
        return load_source_version_document(source), source
    return load_remote_version_document(_default_remote_url(args)), None


def _source_install(root: Path) -> None:
    record = root / ".kemo-install.json"
    regular_path(root, record)
    if not record.exists():
        return
    kind = str(read_json(record).get("install_kind") or "")
    guidance = {
        "npm": "请通过 npm 更新已安装的 Kemo 包。",
        "docker": "请使用原 Docker Compose 项目更新镜像并保留数据卷。",
    }.get(kind, f'请在安装目录使用独立部署入口：python "{root / "deploy/deploy.py"}" update')
    raise UpdateError(f"检测到部署安装，源码向导不会接管。{guidance}")


def _target_install(path: Path) -> Path:
    if not path.is_absolute() or not path.is_dir():
        raise UpdateError("--target-root 必须是已存在的源码安装目录的绝对路径。")
    target = path.resolve(strict=True)
    if any(
        folder.parent.name.casefold() == ".backups" and folder.name.casefold().startswith("update-")
        for folder in (target, *target.parents)
    ):
        raise UpdateError("不能将更新备份或其子目录作为目标安装；请先在独立目录恢复安装。")
    if target.is_relative_to(ROOT) or ROOT.is_relative_to(target):
        raise UpdateError("新版源码与目标安装目录不能相同或互相嵌套。")
    _source_install(target)
    for name in ("version.json", "update.py", "start_web.py", "update/cli.py"):
        regular_path(target, target / name)
        if not (target / name).is_file():
            raise UpdateError(f"目标不是完整的 Kemo 源码安装：缺少 {name}。")
    if read_json(target / "version.json").get("name") != APP_NAME:
        raise UpdateError("目标不是 Kemo 源码安装。")
    return target


def _preflight(root: Path, interactive: bool) -> None:
    marker = root / ".update.maintenance"
    regular_path(root, marker)
    if marker.exists():
        raise UpdateError("存在未解除的更新维护标记，请先核对上次更新及其备份。")
    while True:
        try:
            require_stopped_runtime(root=root)
            return
        except UpdateError as exc:
            if not interactive:
                raise
            print(yellow(redact_text(exc)))
            if wizard.choose("向导不会自动关闭进程", {"1": "退出", "2": "手动停止后重新检查"}, default="1") == "1":
                raise wizard.Cancelled from None


@contextmanager
def _stage(receipt: Receipt, index: int, title: str) -> Iterator[None]:
    receipt.stage = title
    started = time.monotonic()
    wizard.show_stage(StageUpdate(index, title, "running", started))
    try:
        yield
    except BaseException:
        wizard.show_stage(StageUpdate(index, title, "failed", started, time.monotonic()))
        raise
    else:
        wizard.show_stage(StageUpdate(index, title, "succeeded", started, time.monotonic()))


def _execute(
    plan: UpdatePlan, local: dict, remote: dict, module: str, receipt: Receipt,
    validate: Callable[[], None],
) -> None:
    root = plan.root
    written: list[str] = []
    receipt.writes = written
    with ExitStack() as stack:
        with _stage(receipt, 1, "加锁复核和源码备份"):
            receipt.backup = stack.enter_context(update_transaction(
                root=root, dry_run=False, validate=validate, written_paths=written,
                planned_paths=tuple(plan.files.changes),
            ))
        with _stage(receipt, 2, "按计划写入源码和配置"):
            plan.files.apply(written)
        if plan.build_web:
            with _stage(receipt, 3, "构建 Web 前端"):
                receipt.dependencies_started = True
                from web.web_build import OUTPUTS
                written.extend(OUTPUTS)
                build_web_frontend(root=root, dry_run=False)
        else:
            wizard.show_stage(StageUpdate(3, "构建 Web 前端", "skipped"))
        if plan.refresh_deps:
            with _stage(receipt, 4, "刷新 Python 依赖"):
                receipt.dependencies_started = True
                refresh_dependencies(root=root, dry_run=False)
        else:
            wizard.show_stage(StageUpdate(4, "刷新 Python 依赖", "skipped"))
        if "core" in plan.modules:
            with _stage(receipt, 5, "备份并初始化数据库"):
                require_stopped_runtime(root=root)
                backups = backup_runtime_databases(root=root, dry_run=False)
                receipt.database_backup = backups.directory
                migrate_user_skeletons(root=root, dry_run=False)
                receipt.database_init_started = True
                initialize_user_memory_databases(root=root, dry_run=False, backups=backups)
                initialize_runtime_state_databases(root=root, dry_run=False, backups=backups)
        else:
            wizard.show_stage(StageUpdate(5, "备份并初始化数据库", "skipped"))
        with _stage(receipt, 6, "提交版本与本地源码基线"):
            written.append(BASELINE)
            write_json_atomic(root / BASELINE, plan.baseline)
            written.append("version.json")
            finalize_version_document(local, remote, module, dry_run=False, root=root)


def _confirm(plan: UpdatePlan, args: argparse.Namespace, interactive: bool) -> str:
    wizard.show_plan(plan)
    try:
        check_preconditions(plan)
    except UpdateError:
        if not interactive or args.config_policy or plan.config is None or not plan.config.problems:
            raise
        return wizard.choose(
            "当前策略无法执行",
            {"1": "退出", "p": "选择其他配置策略", "v": "查看配置差异"},
            default="1",
        )
    if args.dry_run:
        wizard.show_changes(plan)
        wizard.show_config(plan)
        return "dry"
    if not interactive:
        if (plan.local_changes or plan.unknown_baseline) and not args.overwrite_modified:
            raise UpdateError("将覆盖本地修改或无基线文件；先运行 --dry-run 核对，"
                              "确认后显式添加 --overwrite-modified。")
        if plan.config is not None and plan.config.shortens_retention and not args.allow_shorter_log_retention:
            raise UpdateError("日志保留期将缩短；请使用 --config-policy preserve，"
                              "或核对影响后显式添加 --allow-shorter-log-retention。")
        return "apply"
    options = {"apply": "确认并开始更新", "f": "查看完整文件清单"}
    if plan.config is not None:
        options["v"] = "查看配置差异"
        if not args.config_policy:
            options["p"] = "更改配置策略"
    options["q"] = "退出"
    default = "q" if (
        plan.local_changes or plan.unknown_baseline
        or plan.config is not None and (plan.config.shortens_retention or plan.config.policy == "replace")
    ) else "apply"
    return wizard.choose("确认这份计划", options, default=default)


def _start_after_update(root: Path, interactive: bool) -> None:
    if not interactive:
        print(f'服务尚未启动。请按原方式启动：python "{root / "start_web.py"}"')
        return
    port = wizard.start_choice(root)
    if port is None:
        return
    try:
        _preflight(root, interactive=False)
        helper = root / "restart.py"
        regular_path(root, helper)
        run([sys.executable, str(helper), f"--port={port}"], cwd=root)
        print(f"启动助手报告端口 {port} 已监听；业务状态请在 Web 中确认。")
    except (UpdateError, OSError, subprocess.CalledProcessError, KeyboardInterrupt) as exc:
        print(yellow(f"更新已经完成；启动助手未确认成功：{redact_text(exc)}"), file=sys.stderr)


def main(argv: list[str] | None = None, *, root: Path = ROOT) -> int:
    args = parse_args(argv)
    root = root.resolve()
    receipt = Receipt()
    try:
        if args.target_root is not None:
            root = _target_install(args.target_root)
            print(f"新版源码：{ROOT}\n目标安装：{root}")
        else:
            _source_install(root)
        target_stat = root.stat() if args.target_root is not None else None

        def verify_target() -> None:
            if target_stat is not None and (
                _target_install(args.target_root) != root or not os.path.samestat(target_stat, root.stat())
            ):
                raise UpdateError("目标安装目录已变化，请重新核验。")

        interactive = not args.yes and not args.check and not args.dry_run and is_interactive()
        if not (interactive or args.yes or args.check or args.dry_run):
            raise UpdateError("当前没有交互终端；使用 --dry-run 预览，或明确使用 --yes 更新。")

        needs_git = args.target_root is not None or not args.check or (
            not _is_default_repository(args.repo_url) and not args.remote_version_url
        )
        _print_platform_warning(require_git=needs_git)
        modules = tuple(MODULES) if args.module == "all" else (args.module,)
        if not args.check and not args.dry_run and (
            ("web" in modules and args.skip_web_build) or ("core" in modules and args.skip_deps)
        ):
            raise UpdateError("正式更新不能跳过 Web 构建或 Python 依赖刷新；跳过选项仅用于 --dry-run。")
        if args.config_policy is not None and "core" not in modules and not args.check:
            raise UpdateError("全局配置策略只适用于包含 core 的更新。")
        regular_path(root, root / "version.json")
        local = load_local_version_document(root=root)
        if interactive:
            print(f"\nKemo Agent 更新向导 | 当前版本 {version_for_module(local, args.module)}")
            print(f"安装目录：{root}\n正在检查可用版本；回车采用推荐项，q 退出。")
        if needs_git:
            require_commands(["git"])
        with tempfile.TemporaryDirectory(prefix="kemo-agent-update-") as temporary:
            remote, source = _load_remote_for_run(args, temporary_root=Path(temporary))
            if args.check:
                print_version_report(local, remote, args.module)
                return 0
            ensure_no_downgrade(local, remote, args.module)
            target = version_for_module(remote, args.module)
            names = ("all", *modules) if args.module == "all" else modules
            same = all(compare_versions(version_for_module(local, name), version_for_module(remote, name)) == 0
                       for name in names)
            if same and not args.force:
                if not interactive:
                    print(f"当前已经是目标版本 {target}；预览或重新安装需显式使用 --force。")
                    return 0
                if wizard.choose(f"当前已经是目标版本 {target}", {"1": "退出", "2": "重新安装"}, default="1") == "1":
                    return 0
            if not args.dry_run:
                _preflight(root, interactive)
            if source is None:
                source = clone_latest(args.repo_url, args.branch, Path(temporary))
            source = source.resolve()
            verify_source_manifest(remote, load_source_version_document(source))
            revision = source_revision(source)
            policy = args.config_policy or "add-missing"

            def make_plan() -> UpdatePlan:
                return prepare_plan(
                    root, source, revision=revision, current=version_for_module(local, args.module), target=target,
                    modules=modules, policy=policy, build_web="web" in modules and not args.skip_web_build,
                    refresh_deps="core" in modules and not args.skip_deps,
                    source_core=version_for_module(remote, "core"), local_core=version_for_module(local, "core"),
                )

            plan = make_plan()
            while True:
                choice = _confirm(plan, args, interactive)
                if choice == "dry":
                    print("仅预览；没有修改安装目录。")
                    return 0
                if choice in {"1", "q"}:
                    raise wizard.Cancelled
                if choice == "p":
                    options = {key: value for key, value in POLICIES.items()}
                    options["b"] = "返回计划"
                    selected = wizard.choose("全局配置处理方式", options, default=policy)
                    if selected != "b":
                        policy = selected
                        plan = make_plan()
                    continue
                if choice == "f":
                    wizard.show_changes(plan)
                    continue
                if choice == "v":
                    wizard.show_config(plan)
                    continue
                if interactive:
                    wizard.confirm_danger(plan, allow_overwrite=args.overwrite_modified,
                                          allow_shortening=args.allow_shorter_log_retention)

                def validate() -> None:
                    if args.target_root is not None:
                        verify_target()
                        if verified_revision(ROOT) != revision:
                            raise UpdateError("目标安装或新版源码已变化，请重新核验。")
                    else:
                        _source_install(root)
                    require_stopped_runtime(root=root)
                    if source_revision(source) != revision:
                        raise UpdateError("下载源码的提交号已变化，请重新执行检查。")
                    verify_source_manifest(remote, load_source_version_document(source))
                    if load_local_version_document(root=root) != local:
                        raise UpdateError("本地版本已发生变化；请重新运行向导。")
                    fresh = make_plan()
                    if not plan.equivalent(fresh):
                        raise PlanChanged("本地文件或配置已变化，已停止旧计划，未创建备份。")
                    check_preconditions(fresh)

                try:
                    verify_target()
                    _execute(plan, local, remote, args.module, receipt, validate)
                except PlanChanged as exc:
                    if not interactive:
                        raise
                    print(yellow(str(exc)))
                    plan = make_plan()
                    continue
                break

        print(green(f"更新完成：{plan.current} → {plan.target}"))
        if plan.config is not None:
            print(f"  全局配置：{POLICIES[plan.config.policy]}，{len(plan.config.changes)} 个键发生变化")
        receipt.show(succeeded=True)
        _start_after_update(root, interactive)
        return 0
    except wizard.Cancelled:
        print("已退出向导，未修改安装文件。")
        return 0
    except subprocess.CalledProcessError as exc:
        print(red(f"命令失败（退出码 {exc.returncode}）：{format_command(exc.cmd)}"), file=sys.stderr)
        if exc.stdout:
            print(redact_text(exc.stdout), file=sys.stderr)
        if exc.stderr:
            print(redact_text(exc.stderr), file=sys.stderr)
        receipt.show()
        return 1
    except RollbackFailed as exc:
        print(red(redact_text(exc)), file=sys.stderr)
        receipt.show(recovery_failed=True)
        return 3
    except UpdateError as exc:
        print(red(redact_text(exc)), file=sys.stderr)
        receipt.show()
        return 1
    except OSError as exc:
        print(red(f"文件系统操作失败: {redact_text(exc)}"), file=sys.stderr)
        receipt.show()
        return 1
    except KeyboardInterrupt:
        print()
        print(yellow("更新已中断。"))
        receipt.show()
        return 130
