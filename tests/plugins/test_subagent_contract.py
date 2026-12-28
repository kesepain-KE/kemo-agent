"""New subagent tool contracts and handler error/result shapes."""
from __future__ import annotations

import tempfile
from pathlib import Path

import pytest

from plugins.subagent_dispatch import tool as subagent_tool
from run.tools import ToolValidationError, discover_tools, execute_tool, validate_arguments

ROOT = Path(__file__).resolve().parents[2]


def _root(tmp_path: Path) -> Path:
    (tmp_path / "config").mkdir()
    (tmp_path / "users" / "alice").mkdir(parents=True)
    (tmp_path / "config" / "global_config.yaml").write_text("{}", encoding="utf-8")
    (tmp_path / "users" / "alice" / "user_config.yaml").write_text("{}", encoding="utf-8")
    return tmp_path


def test_subagent_schemas_are_split_and_strict():
    registry = discover_tools(ROOT, "alice")
    tools = {tool.name: tool for tool in registry.enabled_tools() if tool.plugin == "subagent_dispatch"}
    assert set(tools) == {
        "agent_spawn", "agent_define", "agent_list", "agent_status",
        "agent_result", "agent_guide", "agent_resume", "agent_cancel",
        "agent_split",
    }
    for tool in tools.values():
        assert "action" not in tool.input_schema["properties"]
        assert tool.input_schema["additionalProperties"] is False
        assert tool.annotations.live_thread_dependency is True
        assert tool.annotations.batch_coupled is True
    assert tools["agent_list"].annotations.read_only is True
    assert tools["agent_cancel"].annotations.destructive is True
    assert tools["agent_status"].annotations.wait_query is True
    assert tools["agent_status"].input_schema["required"] == ["task_id"]
    assert tools["agent_spawn"].input_schema["required"] == ["agent", "input"]
    with pytest.raises(ToolValidationError):
        validate_arguments(tools["agent_spawn"].input_schema, {"agent": "general_worker"})
    with pytest.raises(ToolValidationError):
        validate_arguments(tools["agent_guide"].input_schema, {"task_id": "t1"})
    with pytest.raises(ToolValidationError):
        validate_arguments(tools["agent_split"].input_schema, {"task_id": "t1", "tasks": []})


def test_agent_list_and_status_real_handler_paths(tmp_path):
    root = _root(tmp_path)
    context = {"root": str(root), "user": "alice", "source": "cli", "session_id": "subagent-contract"}
    listed = subagent_tool.agent_list(context=context)
    assert listed["ok"] is True and listed["operation"] == "agent_list"
    assert isinstance(listed["agents"], list)
    status = subagent_tool.agent_status("0012", context=context)
    assert status["ok"] is False and status["operation"] == "agent_status"
    assert status["error"]["code"] == "agent_task_not_found"
    assert status["terminal"] is False and status["result_ready"] is False
    assert "stop_reason" in status and "process_terminated" in status


def test_agent_cancel_unknown_task_returns_structured_failure(tmp_path):
    root = _root(tmp_path)
    context = {"root": str(root), "user": "alice", "source": "cli", "session_id": "subagent-contract"}
    cancelled = subagent_tool.agent_cancel("0012", context=context)
    assert cancelled["ok"] is False and cancelled["operation"] == "agent_cancel"
    assert cancelled["error"]["code"] == "agent_task_not_found"
