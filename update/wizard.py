"""Terminal presentation for the source updater."""

from __future__ import annotations

from collections import Counter
from pathlib import Path

from ._utils import redact_text
from .config_plan import POLICIES
from .constants import MODULES
from .wizard_engine import NOT_SNAPSHOTTED, StageUpdate, UpdatePlan


class Cancelled(Exception):
    """The operator left the wizard before authorizing a write."""


def _read(prompt: str) -> str:
    try:
        value = input(prompt).strip()
    except EOFError:
        raise Cancelled from None
    if value.casefold() in {"q", "quit", "exit"}:
        raise Cancelled
    return value


def choose(prompt: str, options: dict[str, str], *, default: str) -> str:
    while True:
        print(prompt)
        for key, text in options.items():
            print(f"  [{key}] {text}" + ("（回车）" if key == default else ""))
        answer = _read("> ").casefold() or default
        if answer == "back" and "b" in options:
            answer = "b"
        if answer in options:
            return answer
        print("请输入列出的选项，或输入 q 退出。")


def _days(value: int) -> str:
    return "不限期" if value == 0 else f"{value} 天"


def show_plan(plan: UpdatePlan) -> None:
    count = Counter(change.action for change in plan.files.changes.values())
    print(f"\n更新计划：{plan.current} → {plan.target}")
    print(f"  安装目录：{plan.root}")
    print(f"  已校验源码：{plan.revision}")
    print("  板块：" + "、".join(MODULES[name][0] for name in plan.modules))
    print("  受管文件：" + "，".join(f"{label} {count[label]} 项" for label in ("新增", "更新", "删除")))
    print(f"  本地受管文件修改：{len(plan.local_changes)} 项；缺少基线：{len(plan.unknown_baseline)} 项")
    if plan.config is not None:
        cfg = plan.config
        diff = Counter(action for action, _ in cfg.changes)
        print(f"  全局配置：{POLICIES[cfg.policy]}（{cfg.policy}），"
              f"新增 {diff['新增']} 项，修改 {diff['修改']} 项，删除 {diff['删除']} 项")
        if cfg.retention is not None:
            before, after = cfg.retention
            print(f"  日志保留期（配置及缺省值）：{_days(before)} → {_days(after)}")
            print("  实际服务若设置 KEMO_LOG_RETENTION_DAYS，以服务环境中的有效值为准。")
            if cfg.shortens_retention:
                print("  注意：保留期缩短；下一次日志写入可能清理过期的 Cron 和消息日志。")
        for issue in cfg.problems:
            print(f"  配置阻断：{issue}")
    steps = []
    if plan.build_web:
        install = "ci" if (plan.source / "web/frontend/package-lock.json").is_file() else "install"
        steps.append(f"npm {install} + npm run build")
    if plan.refresh_deps:
        steps.append("刷新 Python 依赖")
    print("  构建与依赖：" + ("；".join(steps) if steps else "不执行"))
    print("  源码备份：.backups/（含被改写的系统 Cron/内置拓展定义）；数据库快照：" + (
        "、".join(plan.databases) if plan.databases else "无现有库需要快照"
    ))
    print("  不进入快照：" + "；".join(NOT_SNAPSHOTTED))
    print("  如需恢复上述数据，请在更新前另行备份。")
    print("  更新不会自动回滚数据库迁移或启动服务。")
    if plan.build_web or plan.refresh_deps:
        print("  依赖环境不自动回滚。")


def show_changes(plan: UpdatePlan) -> None:
    for action in ("新增", "更新", "删除"):
        for change in sorted(plan.files.changes.values(), key=lambda item: item.path):
            if change.action == action:
                print(f"  {action}：{redact_text(change.path)}")
    for label, paths in (("本地改动", plan.local_changes), ("无基线", plan.unknown_baseline)):
        for path in paths:
            print(f"  {label}：{redact_text(path)}")


def show_config(plan: UpdatePlan) -> None:
    if plan.config is None or not plan.config.changes:
        print("  没有计划中的配置键变化。")
        return
    print("  配置差异（仅显示键，不显示值）：")
    for action, name in plan.config.changes:
        print(f"  {action}：{name}")


def show_stage(stage: StageUpdate) -> None:
    label = f"[{stage.index}/6] {stage.title}"
    status = {"running": "开始", "succeeded": "完成", "failed": "未完成", "skipped": "跳过"}
    elapsed = ""
    if stage.started_at is not None and stage.finished_at is not None:
        elapsed = f"（{stage.finished_at - stage.started_at:.1f} 秒）"
    print(f"{label}：{status[stage.status]}{elapsed}")


def confirm_danger(plan: UpdatePlan, *, allow_overwrite: bool, allow_shortening: bool) -> None:
    if plan.config is not None and plan.config.policy == "replace" and plan.config.before is not None:
        print("全量替换会丢弃本地配置值，旧文件会进入源码备份。")
        show_config(plan)
        if _read("请输入 REPLACE 确认：") != "REPLACE":
            raise Cancelled
    if plan.local_changes or plan.unknown_baseline:
        print("下列本地文件会先备份，再覆盖或删除：")
        for name in (*plan.local_changes, *plan.unknown_baseline):
            print(f"  {redact_text(name)}")
        if not allow_overwrite and _read("请输入 OVERWRITE 确认：") != "OVERWRITE":
            raise Cancelled
    if plan.config is not None and plan.config.shortens_retention and not allow_shortening:
        print("缩短日志保留期后，下一次写入可能删除过期记录。")
        if _read("请输入 SHORTEN 确认：") != "SHORTEN":
            raise Cancelled


def start_choice(root: Path) -> int | None:
    print(f"服务尚未启动。请按原方式启动；源码版常用命令：python \"{root / 'start_web.py'}\"")
    try:
        choice = choose("启动选项", {"1": "稍后启动", "2": "用已有助手启动本机 Web（已知原端口）"}, default="1")
        if choice == "2":
            value = _read("确认原来使用 start_web.py 直接启动；请输入原端口：")
            if value.isdecimal() and 1 <= int(value) <= 65535:
                return int(value)
            print("端口无效；请按原方式手动启动。")
    except (Cancelled, KeyboardInterrupt):
        pass
    return None
