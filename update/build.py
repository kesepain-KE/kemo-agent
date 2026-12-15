"""Dependency refresh and frontend build operations."""

from __future__ import annotations

import sys
from pathlib import Path

from ._utils import UpdateError, _resolve_npm_command, green, run, yellow
from .constants import ROOT


def build_web_frontend(*, root: Path = ROOT, dry_run: bool) -> None:
    web_dir = root / "web" / "frontend"
    package_json = web_dir / "package.json"
    if not package_json.is_file():
        raise UpdateError(f"未找到前端构建配置: {package_json}")
    if not (web_dir / "package-lock.json").is_file():
        raise UpdateError("前端缺少 package-lock.json，不能执行 npm ci")
    if dry_run:
        print(
            f"[dry-run] 将在 {web_dir} 执行 "
            "npm ci && npm run build"
        )
        return
    npm_command = _resolve_npm_command()
    if not npm_command:
        raise UpdateError(
            "未找到 npm，无法重新构建已更新的 Web 前端。"
            "请安装 Node.js，然后重新执行更新。"
        )
    print(green("正在构建 Web 前端..."))
    run([npm_command, "ci"], cwd=web_dir)
    run([npm_command, "run", "build"], cwd=web_dir)
    from web.web_build import verify
    try:
        verify(root)
    except (OSError, ValueError) as exc:
        raise UpdateError(f"Web 构建产物校验失败：{exc}") from exc
    print(green("Web 前端已构建"))


def refresh_dependencies(*, root: Path = ROOT, dry_run: bool) -> None:
    requirements = root / "requirements.txt"
    if not requirements.is_file():
        print(yellow("未找到 requirements.txt，跳过依赖刷新"))
        return
    if dry_run:
        print("[dry-run] 将执行 pip install -r requirements.txt")
        return
    print(green("正在刷新 Python 依赖..."))
    run([sys.executable, "-m", "pip", "install", "-r", str(requirements)])
    print(green("依赖已刷新"))
