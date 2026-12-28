"""New creator tool contracts: split schemas, write-mode conditions and real skill lifecycle."""
from __future__ import annotations

from pathlib import Path

import pytest

from plugins.expand_creater import tool as expand_tool
from plugins.sense_creater import tool as sense_tool
from plugins.skill_creater import tool as skill_tool
from run.tools import ToolValidationError, discover_tools, validate_arguments

ROOT = Path(__file__).resolve().parents[2]


def test_creator_schemas_split_and_conditionally_require_fields():
    registry = discover_tools(ROOT, "alice")
    expand = {t.name: t for t in registry.enabled_tools() if t.plugin == "expand_creater"}
    sense = {t.name: t for t in registry.enabled_tools() if t.plugin == "sense_creater"}
    skill = {t.name: t for t in registry.enabled_tools() if t.plugin == "skill_creater"}
    assert set(expand) == {"expand_list", "expand_create", "expand_validate"}
    assert set(sense) == {"sense_list", "sense_create", "sense_validate"}
    assert set(skill) == {
        "skill_list", "skill_get", "skill_validate", "skill_create",
        "skill_update", "skill_delete",
    }
    for tools in (expand, sense, skill):
        for tool in tools.values():
            assert "action" not in tool.input_schema["properties"]
            assert tool.input_schema["additionalProperties"] is False
    assert expand["expand_list"].annotations.read_only is True
    assert expand["expand_create"].annotations.read_only is False
    assert sense["sense_list"].annotations.dedup_policy == "reexecute"
    assert skill["skill_list"].annotations.read_only is True
    assert skill["skill_delete"].annotations.destructive is True
    with pytest.raises(ToolValidationError):
        validate_arguments(expand["expand_create"].input_schema, {"scope": "user", "name": "demo"})
    with pytest.raises(ToolValidationError):
        validate_arguments(sense["sense_create"].input_schema, {"name": "demo"})
    with pytest.raises(ToolValidationError):
        validate_arguments(skill["skill_create"].input_schema, {
            "scope": "user_create", "name": "demo", "content": "# x",
            "title": "t", "description": "d", "instruction": "i",
        })
    with pytest.raises(ToolValidationError):
        validate_arguments(skill["skill_create"].input_schema, {
            "scope": "user_create", "name": "demo", "title": "t",
            "description": "d", "instruction": "i", "tool_schema": {"type": "object"},
        })
    validate_arguments(skill["skill_create"].input_schema, {
        "scope": "user_create", "name": "demo", "content": "# x",
    })
    validate_arguments(skill["skill_create"].input_schema, {
        "scope": "user_create", "name": "demo", "title": "t",
        "description": "d", "instruction": "i",
    })


def test_skill_tools_real_lifecycle(tmp_path):
    context = {"root": str(tmp_path), "user": "alice"}
    created = skill_tool.skill_create(
        "user_create", "demo-skill", content="# demo\n\n步骤\n", context=context,
    )
    assert created["ok"] is True and created["operation"] == "skill_create"
    listed = skill_tool.skill_list("user_create", context=context)
    assert listed["ok"] is True and listed["operation"] == "skill_list"
    got = skill_tool.skill_get("user_create", "demo-skill", context=context)
    assert got["ok"] is True and "# demo" in got["content"]
    updated = skill_tool.skill_update(
        "user_create", "demo-skill", title="demo", description="描述",
        instruction="步骤正文", context=context,
    )
    assert updated["ok"] is True and updated["operation"] == "skill_update"
    validated = skill_tool.skill_validate("user_create", "demo-skill", context=context)
    assert validated["ok"] is True and validated["operation"] == "skill_validate"
    deleted = skill_tool.skill_delete("user_create", "demo-skill", context=context)
    assert deleted["ok"] is True and deleted["deleted"] is True
    missing = skill_tool.skill_get("user_create", "demo-skill", context=context)
    assert missing["ok"] is False and missing["error"]["code"] == "not_found"


def test_expand_and_sense_handlers_list_and_validate(tmp_path):
    context = {"root": str(tmp_path), "user": "alice"}
    listed = expand_tool.expand_list("user", context=context)
    assert listed["ok"] is True and listed["operation"] == "expand_list"
    validated = expand_tool.expand_validate("user", "missing", context=context)
    assert validated["ok"] is False and validated["operation"] == "expand_validate"
    assert validated["valid"] is False
    senses = sense_tool.sense_list(context=context)
    assert senses["ok"] is True and senses["operation"] == "sense_list"
    sense_valid = sense_tool.sense_validate("missing", context=context)
    assert sense_valid["ok"] is False and sense_valid["operation"] == "sense_validate"
