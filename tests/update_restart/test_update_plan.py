"""Configuration policies are decided before any file leaves its original state."""

from pathlib import Path

import pytest
import yaml

from update.config_plan import GLOBAL_CONFIG, plan_config


def config_file(root: Path, data: str) -> Path:
    path = root / GLOBAL_CONFIG
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(data, encoding="utf-8")
    return path


def test_incremental_config_only_adds_missing_keys_and_keeps_lists(tmp_path):
    source, root = tmp_path / "source", tmp_path / "installed"
    config_file(source, """schema_version: 1
web:
  port: 1357
  retries: 3
plugins: [one, two]
stream: true
""")
    local = config_file(root, """schema_version: 1
web:
  port: 1457
plugins: [local]
local_only: 1
credentials:
  private-local-label: 'local secret value'
""")
    original = local.read_bytes()
    plan = plan_config(source, root, "add-missing", source_version="2.2.1", local_version="2.2.0")

    assert not plan.problems
    assert plan.content is not None
    assert plan.changes == (("新增", "stream"), ("新增", "web.retries"))
    assert yaml.safe_load(plan.content) == {
        **yaml.safe_load(original), "web": {"port": 1457, "retries": 3}, "stream": True,
    }
    assert local.read_bytes() == original
    replace = plan_config(source, root, "replace", source_version="2.2.1", local_version="2.2.0")
    assert ("删除", "credentials") in replace.changes
    assert "private-local-label" not in repr(replace)
    assert "local secret value" not in repr(replace)


@pytest.mark.parametrize("schema", [1, 2])
def test_schema_change_blocks_preserve_but_type_conflict_only_blocks_merge(tmp_path, schema):
    source, root = tmp_path / "source", tmp_path / "installed"
    config_file(source, f"schema_version: {schema}\nweb:\n  port: 1357\n")
    original = config_file(root, "schema_version: 1\nweb:\n  port: '1457'\n").read_bytes()

    def choose(policy: str):
        return plan_config(source, root, policy, source_version="2.2.1", local_version="2.2.0")

    assert any("web.port" in problem for problem in choose("add-missing").problems)
    preserve = choose("preserve")
    assert preserve.content is None
    assert bool(preserve.problems) == (schema != 1)
    assert choose("replace").problems == ()
    assert (root / GLOBAL_CONFIG).read_bytes() == original
