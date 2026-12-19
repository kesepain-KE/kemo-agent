from __future__ import annotations

from pathlib import Path
from unittest.mock import patch

import pytest
import yaml

from run.config import ensure_user, project_root, user_template_dir
import start_web


def test_project_root_points_to_repository_root() -> None:
    root = project_root()
    assert root == Path(__file__).resolve().parents[2]
    assert (root / "version.json").is_file()
    assert (root / "config" / "global_config.yaml").is_file()
    assert user_template_dir(root) == root / "template" / "user"


def test_ensure_user_uses_bundled_template_user(tmp_path: Path) -> None:
    root = tmp_path
    template = root / "template" / "user"
    template.mkdir(parents=True)
    (template / "user_config.yaml").write_text("{}", encoding="utf-8")

    created = ensure_user("alice", root)

    assert created == root / "users" / "alice"
    assert (created / "user_config.yaml").read_text("utf-8") == "{}"


def test_start_web_bootstraps_from_bundled_user_template(tmp_path: Path) -> None:
    template = tmp_path / "template" / "user"
    template.mkdir(parents=True)
    (template / "user_config.yaml").write_text("{}", encoding="utf-8")

    with patch("builtins.input", side_effect=["alice", "2"]):
        assert start_web._check_users(tmp_path) is True

    profile = tmp_path / "users" / "alice"
    assert yaml.safe_load((profile / "user_config.yaml").read_text("utf-8"))["memory"]["profile"] == "work"
    assert "工作模式" in (profile / "user_soul.md").read_text("utf-8")


def test_noninteractive_profile_is_explicit_and_existing_customizations_survive(tmp_path: Path):
    from user_create import create_user
    template = tmp_path / "template" / "user"
    template.mkdir(parents=True)
    (template / "user_config.yaml").write_text("{}", encoding="utf-8")
    with pytest.raises(ValueError, match="--profile"):
        create_user("quiet", tmp_path)
    assert not (tmp_path / "users" / "quiet").exists()
    for mode in ("companion", "work"):
        profile = create_user(mode, tmp_path, profile=mode)
        config = profile / "user_config.yaml"
        soul = profile / "user_soul.md"
        assert yaml.safe_load(config.read_text("utf-8"))["memory"]["profile"] == mode
        config.write_text("memory: {profile: work, important_memory_max_chars: 1234}", "utf-8")
        soul.write_text("自定义人格", "utf-8")
        ensure_user(mode, tmp_path, profile="companion")
        assert yaml.safe_load(config.read_text("utf-8"))["memory"] == {
            "profile": "work", "important_memory_max_chars": 1234}
        assert soul.read_text("utf-8") == "自定义人格"
