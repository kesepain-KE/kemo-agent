"""Reliable public dispatch without importing unrelated tools."""
import subprocess
import sys
from pathlib import Path

import pytest

import run.tools as tools


def test_tool_lazy_lookup_is_explicit_and_cold():
    code = """
import sys
import run.tools as tools
loaded = set(sys.modules)
assert not hasattr(tools, "not_a_kemo_tool")
assert not {n for n in set(sys.modules) - loaded if n.startswith("run.tools.")}
assert 'run.tools.runtime' not in sys.modules
from run.tools import tool_result_payload
assert 'run.tools.runtime' not in sys.modules
assert tool_result_payload.__module__ == 'run.tools.result_contracts'
"""
    subprocess.run([sys.executable, "-B", "-c", code], cwd=Path(__file__).resolve().parents[2], check=True)


def test_same_name_in_other_module_does_not_shadow_contract(monkeypatch):
    from run.tools import result_contracts, runtime
    monkeypatch.setattr(runtime, "tool_result_payload", object(), raising=False)
    assert tools.tool_result_payload is result_contracts.tool_result_payload


def test_registry_arguments_and_watchdog_keep_public_identity():
    from run.tools import arguments, registry

    assert tools.ToolDefinition is registry.ToolDefinition
    assert tools.apply_runtime_tool_policy is registry.apply_runtime_tool_policy
    assert tools.validate_arguments is arguments.validate_arguments
    assert tools.resolve_tool_timeout is arguments.resolve_tool_timeout
    with pytest.raises(tools.ToolValidationError, match="必须是正数"):
        tools.resolve_tool_timeout(
            tools.ToolDefinition("shell", "", {}, "1", True, "tool.py:run", "plugins", Path(".")),
            {}, default_timeout=float("nan"),
        )
    with pytest.raises(tools.ToolValidationError, match="缺少必填参数"):
        tools.validate_arguments({"required": ["query"]}, {})


def test_validate_arguments_enforces_full_json_schema_recursively():
    schema = {
        "type": "object",
        "properties": {
            "mode": {"type": "string", "enum": ["name", "content"]},
            "name": {
                "type": "string",
                "pattern": "^[a-z]+$",
                "minLength": 2,
                "maxLength": 5,
            },
            "items": {
                "type": "array",
                "items": {
                    "type": "object",
                    "properties": {
                        "count": {"type": "integer", "minimum": 1},
                    },
                    "required": ["count"],
                    "additionalProperties": False,
                },
            },
        },
        "required": ["mode"],
        "additionalProperties": False,
    }
    tools.validate_arguments(
        schema,
        {"mode": "name", "name": "abc", "items": [{"count": 2}]},
    )
    cases = (
        ({"mode": "other"}, "mode", "enum"),
        ({"mode": "name", "name": "Ab"}, "name", "pattern"),
        ({"mode": "name", "name": "a"}, "name", "length"),
        ({"mode": "name", "name": "abcdef"}, "name", "length"),
        ({"mode": "name", "items": [{}]}, "items[0].count", "required"),
        ({"mode": "name", "items": [{"count": 0}]}, "items[0].count", "minimum"),
        (
            {"mode": "name", "items": [{"count": 1, "extra": True}]},
            "items[0].extra",
            "additional_properties",
        ),
    )
    for arguments, field, kind in cases:
        with pytest.raises(tools.ToolValidationError) as raised:
            tools.validate_arguments(schema, arguments)
        assert raised.value.field == field
        assert raised.value.kind == kind
        assert field in str(raised.value)
