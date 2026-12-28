"""New task_plan tool contracts and real plan state transitions."""
from __future__ import annotations

import json
from pathlib import Path

import pytest

from plugins.task_plan import tool as plan_tool
from run.tasks import PlanStore, normalize_plan
from run.tools import ToolValidationError, discover_tools, validate_arguments

ROOT = Path(__file__).resolve().parents[2]


def _setup(tmp_path: Path) -> dict:
    (tmp_path / "config").mkdir()
    (tmp_path / "users" / "alice").mkdir(parents=True)
    (tmp_path / "config" / "global_config.yaml").write_text(
        json.dumps({"task_plan": {"auto_retry_on_fix": False}}), encoding="utf-8",
    )
    context = {"root": str(tmp_path), "user": "alice", "source": "test", "session_id": "session-a"}
    plan = normalize_plan(
        title="测试计划", description="验证新计划工具", user="alice",
        source="test", session_id="session-a", status="pending", auto_accept=False,
        steps=[
            {"step_id": f"step_{index}", "title": f"步骤 {index}", "description": "执行",
             "tool_name": None, "tool_arguments": {}, "critical": True}
            for index in (1, 2)
        ],
    )
    created = PlanStore(tmp_path, "alice").create(plan)
    return {"context": context, "plan_id": created["plan_id"]}


def test_task_plan_schemas_are_split_and_require_conditions():
    registry = discover_tools(ROOT, "alice")
    tools = {tool.name: tool for tool in registry.enabled_tools() if tool.plugin == "task_plan"}
    assert set(tools) == {
        "plan_view", "plan_list", "plan_edit", "plan_revise_remaining",
        "plan_step_done", "plan_step_fail", "plan_step_retry",
        "plan_step_reset", "plan_step_skip", "plan_abort",
        "plan_approve", "plan_pause", "plan_resume",
    }
    for tool in tools.values():
        assert "action" not in tool.input_schema["properties"]
        assert tool.input_schema["additionalProperties"] is False
    assert tools["plan_edit"].input_schema["required"] == ["plan_id", "revision"]
    assert tools["plan_step_done"].input_schema["required"] == ["plan_id", "step_id"]
    assert tools["plan_step_fail"].input_schema["required"] == ["plan_id", "step_id", "error"]
    assert tools["plan_view"].annotations.read_only is True
    assert tools["plan_abort"].annotations.destructive is True
    with pytest.raises(ToolValidationError):
        validate_arguments(tools["plan_edit"].input_schema, {"plan_id": "plan_12345678"})
    with pytest.raises(ToolValidationError):
        validate_arguments(tools["plan_step_fail"].input_schema, {"plan_id": "plan_12345678", "step_id": "step_1"})


def test_plan_tools_real_state_transitions(tmp_path):
    data = _setup(tmp_path)
    context, plan_id = data["context"], data["plan_id"]
    listed = plan_tool.plan_list(context=context)
    assert listed["ok"] is True and listed["operation"] == "plan_list" and listed["total"] == 1
    viewed = plan_tool.plan_view(plan_id=plan_id, context=context)
    assert viewed["ok"] is True and viewed["plan"]["plan_id"] == plan_id
    approved = plan_tool.plan_approve(plan_id, context=context)
    assert approved["ok"] is True and approved["plan"]["status"] == "approved"
    done = plan_tool.plan_step_done(plan_id, "step_1", result="完成第一步", context=context)
    assert done["ok"] is True and done["operation"] == "plan_step_done"
    assert done["plan"]["steps"][0]["status"] == "completed"
    assert done["completed"] == 1 and done["total"] == 2 and done["percent"] == 50.0
    assert done["current_step"]["step_id"] == "step_2" and done["blocked_reason"] == ""
    failed = plan_tool.plan_step_fail(plan_id, "step_2", "模拟失败", context=context)
    assert failed["ok"] is True and failed["plan"]["steps"][1]["status"] == "failed"
    edited = plan_tool.plan_edit(
        plan_id, failed["plan"]["revision"], title="新标题", context=context,
    )
    assert edited["ok"] is True and edited["plan"]["title"] == "新标题"
    missing = plan_tool.plan_edit(plan_id, 999, title="过期版本", context=context)
    assert missing["ok"] is False and isinstance(missing["error"], dict)
    assert missing["suggested_action"] == "reload_plan_and_retry"
