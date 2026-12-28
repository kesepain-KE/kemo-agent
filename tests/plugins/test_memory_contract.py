"""New memory tool contracts: search/list/get/add/update/archive/forget/maintain."""
from __future__ import annotations

import tempfile
from pathlib import Path

import pytest

from run.tools import ToolValidationError, discover_tools, execute_tool, validate_arguments

ROOT = Path(__file__).resolve().parents[2]


@pytest.fixture()
def memory(tmp_path):
    (tmp_path / "config").mkdir()
    (tmp_path / "users" / "alice").mkdir(parents=True)
    (tmp_path / "config" / "global_config.yaml").write_text("{}", encoding="utf-8")
    (tmp_path / "users" / "alice" / "user_config.yaml").write_text("{}", encoding="utf-8")
    registry = discover_tools(ROOT, "alice")
    context = {
        "root": str(tmp_path), "user": "alice", "source": "cli",
        "session_id": "memory-contract", "memory_intent_current": True,
        "memory_snapshots": {},
    }

    def call(name: str, **arguments):
        tool = registry.get(name)
        validate_arguments(tool.input_schema, arguments)
        return execute_tool(tool, arguments, context=context, timeout=15)

    return call, registry


def test_memory_new_schemas_and_validation(memory):
    _, registry = memory
    advertised = {tool.name: tool for tool in registry.enabled_tools() if tool.plugin == "memory_manage"}
    assert set(advertised) == {
        "memory_search", "memory_list", "memory_get", "memory_add",
        "memory_update", "memory_archive", "memory_forget", "memory_maintain",
    }
    for tool in advertised.values():
        assert "action" not in tool.input_schema["properties"]
        assert tool.input_schema["additionalProperties"] is False
    assert advertised["memory_get"].annotations.read_only is True
    assert advertised["memory_forget"].annotations.destructive is True
    with pytest.raises(ToolValidationError):
        validate_arguments(advertised["memory_search"].input_schema, {})
    with pytest.raises(ToolValidationError):
        validate_arguments(advertised["memory_add"].input_schema, {"content": "x"})
    with pytest.raises(ToolValidationError):
        validate_arguments(
            advertised["memory_get"].input_schema, {"relation": "neighbors"},
        )


def test_memory_crud_search_list_get_and_archive_vs_forget(memory):
    call, _ = memory
    added = call(
        "memory_add", memory_ref="seven_days:editor.md",
        content="User prefers Vim and concise replies.", memory_type="A",
    )
    assert added["ok"] is True and added["operation"] == "memory_add"
    assert added["memory_ref"] == "seven_days:editor.md"
    initial = call("memory_get", memory_ref="seven_days:editor.md")
    identifier = initial.get("id")
    revision = initial.get("revision")
    assert isinstance(identifier, str) and isinstance(revision, int)

    found = call("memory_search", query="Vim", tier="seven_days", fields="content")
    assert found["ok"] is True and found["operation"] == "memory_search"
    assert found["matches"] and found["matches"][0]["memory_ref"] == "seven_days:editor.md"
    listed = call("memory_list", tier="seven_days")
    assert listed["ok"] is True and listed["entries"][0]["memory_ref"] == "seven_days:editor.md"
    got = call("memory_get", memory_ref="seven_days:editor.md")
    assert got["ok"] is True and "Vim" in got["content"]

    updated = call(
        "memory_update", memory_ref="seven_days:editor.md",
        content="User prefers Neovim.", id=identifier, revision=revision,
    )
    assert updated["ok"] is True and updated["operation"] == "memory_update"
    after_update = call("memory_get", memory_ref="seven_days:editor.md")
    revision = after_update.get("revision", revision + 1)
    identifier = after_update.get("id", identifier)

    archived = call(
        "memory_archive", memory_ref="seven_days:editor.md",
        id=identifier, revision=revision,
    )
    assert archived["ok"] is True and archived["archived"] is True
    assert archived["forgotten"] is False and archived["operation"] == "memory_archive"

    added2 = call(
        "memory_add", memory_ref="seven_days:forget.md",
        content="Temporary secret to forget.", memory_type="A",
    )
    second = call("memory_get", memory_ref="seven_days:forget.md")
    forgotten = call(
        "memory_forget", memory_ref="seven_days:forget.md",
        id=second["id"], revision=second["revision"],
    )
    assert forgotten["ok"] is True and forgotten["operation"] == "memory_forget"
    assert forgotten["forgotten"] is True and forgotten["archived"] is False


def test_memory_maintain_and_search_all_fields(memory):
    call, _ = memory
    call("memory_add", memory_ref="seven_days:alpha.md", content="Alpha topic about build.", memory_type="A")
    call("memory_add", memory_ref="seven_days:beta.md", content="Beta topic about release.", memory_type="A")
    combined = call("memory_search", query="Alpha", tier="seven_days", fields="all")
    assert combined["ok"] is True and combined["matches"]
    maintained = call("memory_maintain", changes=[{
        "op": "classify", "memory_ref": "seven_days:alpha.md",
        "tags": ["构建", "项目甲", "本地环境", "验证", "工作流", "回归测试"],
        "importance": "medium",
    }])
    assert maintained["ok"] is True and maintained["operation"] == "memory_maintain"
    assert maintained["results"][0]["status"] == "applied"
