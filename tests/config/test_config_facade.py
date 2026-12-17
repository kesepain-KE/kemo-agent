"""Configuration ownership, parsing and lazy name resolution contracts."""
import copy
from pathlib import Path
import subprocess
import sys

import pytest

from run import config


def test_optional_names_are_resolved_by_owner_without_eager_prompts():
    code = """
import sys
import run.config as config
loaded = set(sys.modules)
assert not hasattr(config, "not_a_kemo_config_key")
assert not {n for n in set(sys.modules) - loaded if n.startswith("run.config.")}
from run.config import web_language
assert web_language.__module__ == "run.config.web_ui"
assert not {"run.config.prompt", "run.config.prompt_sources", "run.config.user_skeleton"} & sys.modules.keys()
"""
    subprocess.run([sys.executable, "-B", "-c", code], cwd=Path(__file__).resolve().parents[2], check=True)


def test_prompt_functions_are_not_shadowed_by_earlier_modules(monkeypatch):
    from run.config import prompt, web_ui

    monkeypatch.setattr(web_ui, "build_system_prompt", object(), raising=False)
    assert config.build_system_prompt is prompt.build_system_prompt


@pytest.mark.parametrize("override, expected", [({}, True), ({"important_prompt_injection": False}, False)])
def test_user_owned_sections_and_global_limits_do_not_bleed(override, expected):
    global_config = {
        "provider": {"model": "must-not-be-inherited"}, "plugins": {"permissions": ["write"]},
        "memory": {"prompt_injection": False, "important_prompt_injection": False},
        "cron": {"history_retention_days": 2}, "task_plan": {"auto_accept_on_timeout": True},
        "tools": {"timeout": 55, "labels": ["base"]},
    }
    user = {"memory": {"prompt_injection": True, **override},
            "cron": {"history_retention_days": 999}, "tools": {"timeout": 77}}
    before = copy.deepcopy((global_config, user))
    merged = config.merge_user_config(global_config, user)
    assert not {"provider", "plugins"} & merged.keys()
    assert "auto_accept_on_timeout" not in merged["task_plan"]
    assert merged["memory"]["prompt_injection"] is False
    assert merged["memory"]["important_prompt_injection"] is expected
    assert merged["cron"]["history_retention_days"] == 2
    assert merged["tools"]["timeout"] == 77
    merged["tools"]["labels"].append("new")
    assert (global_config, user) == before
    with pytest.raises(config.ConfigError, match="仅支持全局配置"):
        config.merge_user_config({}, {"media_assets": {"local_path_roots": {}}})


def test_parsing_and_merge_exports_and_error_types(tmp_path):
    from run.config import merge, parsing

    assert parsing.ConfigError is config.ConfigError
    assert config.merge_user_config is merge.merge_user_config
    assert config.read_yaml_object is parsing.read_yaml_object
    path = tmp_path / "test.yaml"
    assert config.read_yaml_object(path, allow_empty=True) == {}
    path.write_text("key: 1\nkey: 2\n", "utf-8")
    with pytest.raises(config.ConfigError, match="不能重复"):
        config.read_yaml_object(path)
    assert config.memory_prompt_injection({}) is True
    assert config.cron_history_retention_days({}) == 7
