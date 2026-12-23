"""Remote source acquisition and identity checks."""

from __future__ import annotations

from pathlib import Path

from ._utils import UpdateError, redact_text, run


def verified_revision(checkout: Path) -> str:
    """Require the updater and its payload to come from the same clean checkout."""
    if not (checkout / ".git").exists():
        raise UpdateError("--target-root 须从独立、已核验的新版 Git 源码根目录运行。")
    revision = source_revision(checkout)
    status = run(
        ["git", "--no-optional-locks", "status", "--porcelain", "--untracked-files=normal"],
        cwd=checkout, capture=True,
    )
    if status.stdout:
        raise UpdateError("新版源码目录存在本地变更，请使用独立、干净的 Git 检出。")
    return revision


def clone_verified(checkout: Path, work_dir: Path) -> Path:
    revision = verified_revision(checkout)
    target = work_dir / "source"
    # Never plan from live files (including ignored runtime data) or fetch a moving branch.
    run(["git", "clone", "--no-local", "--depth", "1", "--no-tags", "--",
         str(checkout), str(target)], cwd=work_dir, capture=True)
    if verified_revision(target) != revision:
        raise UpdateError("新版源码提交号已变化，请重新核验后再执行。")
    return target


def clone_latest(repo_url: str, branch: str, work_dir: Path) -> Path:
    target = work_dir / "source"
    # Capture Git diagnostics so a credential embedded in a custom remote URL
    # cannot be echoed directly by Git before the CLI has a chance to redact it.
    run(
        ["git", "clone", "--depth", "1", "--branch", branch, repo_url, str(target)],
        capture=True,
    )
    return target


def source_revision(source_root: Path) -> str:
    try:
        result = run(
            ["git", "rev-parse", "HEAD"],
            cwd=source_root,
            capture=True,
        )
    except Exception as exc:
        raise UpdateError(f"无法读取克隆源码提交号: {redact_text(exc)}") from exc
    revision = str(result.stdout or "").strip()
    if not revision:
        raise UpdateError("克隆源码没有可识别的 Git 提交号")
    return revision
