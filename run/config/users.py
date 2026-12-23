"""用户目录发现、验证和引导帮助程序。"""

from __future__ import annotations

import json
import re
import shutil
from pathlib import Path

from .user_skeleton import ensure_user_skeleton


class UserDataError(RuntimeError):
    """User data cannot be located or prepared."""


_USER_RE = re.compile(r"^[^\\/:*?\"<>|\x00-\x1f.][^\\/:*?\"<>|\x00-\x1f]{0,63}$")


def validate_user_name(user: str) -> str:
    name = user.strip()
    if not name or not _USER_RE.fullmatch(name) or name in {"_template", ".", ".."}:
        raise UserDataError(f"非法用户名称：{user!r}")
    return name


def user_dir(user: str, root: Path) -> Path:
    name = validate_user_name(user)
    path = root / "users" / name
    if not path.is_dir():
        raise UserDataError(f"用户不存在：{name}")
    return path


def list_users(root: Path) -> list[str]:
    directory = root / "users"
    if not directory.is_dir():
        return []
    return sorted(
        item.name
        for item in directory.iterdir()
        if item.is_dir() and not item.name.startswith("_")
    )


def user_template_dir(root: Path) -> Path:
    """Return the canonical bundled user template directory.

    ``template/user`` is the source-controlled template used by setup and
    user creation.  The old ``users/_template`` location is accepted only as
    a deployment compatibility fallback for installations created before the
    template layout was normalized.
    """

    base = root.resolve()
    canonical = base / "template" / "user"
    if canonical.is_dir():
        return canonical
    legacy = base / "users" / "_template"
    if legacy.is_dir():
        return legacy
    return canonical


def ensure_user(user: str, root: Path, *, profile: str | None = None) -> Path:
    name = validate_user_name(user)
    destination = root / "users" / name
    if destination.exists():
        if not destination.is_dir():
            raise UserDataError(f"用户路径不是目录：{destination}")
        issues: list[str] = []
        ensure_user_skeleton(destination, issues=issues)
        if issues:
            raise UserDataError(
                f"用户目录骨架存在无法安全补齐的路径：{destination}/"
                + ", ".join(issues)
            )
        return destination
    template = user_template_dir(root)
    if not template.is_dir():
        raise UserDataError(f"用户模板不存在：{template}")
    if profile is not None and profile not in {"companion", "work"}:
        raise UserDataError("记忆模式只能是 companion 或 work")
    shutil.copytree(template, destination)
    if profile is not None:
        import yaml
        path = destination / "user_config.yaml"
        raw = yaml.safe_load(path.read_text("utf-8")) if path.is_file() else {}
        config = raw or {}
        config.setdefault("memory", {})["profile"] = profile
        path.write_text(yaml.safe_dump(config, allow_unicode=True, sort_keys=False), "utf-8")
        if profile == "work":
            (destination / "user_soul.md").write_text(
                "# 个人智能 · 工作模式\n\n"
                "我是你的个人智能 Kemo。工作时，我先弄清你想做到哪一步，再按约定推进。"
                "你想聊日常或开个玩笑，我也会自然接话。\n\n"
                "只把跨会话仍有用的工作事实写进长期记忆。"
                "闲聊、情绪和对关系的猜测不写进工作档案。\n",
                "utf-8",
            )
    issues = []
    ensure_user_skeleton(destination, issues=issues)
    if issues:
        raise UserDataError(
            f"用户目录骨架存在无法安全补齐的路径：{destination}/"
            + ", ".join(issues)
        )
    return destination


def write_json_if_empty(path: Path, default: object) -> None:
    if path.exists() and path.stat().st_size > 0:
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(default, ensure_ascii=False, indent=2) + "\n", "utf-8")
