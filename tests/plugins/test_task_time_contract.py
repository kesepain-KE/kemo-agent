"""New task_time tool contracts, schema conditions and real schedule lifecycle."""
from __future__ import annotations

from pathlib import Path

import pytest

from plugins.task_time import tool as time_tool
from run.tools import ToolValidationError, discover_tools, validate_arguments

ROOT = Path(__file__).resolve().parents[2]


def _context(tmp_path: Path) -> dict:
    (tmp_path / "users" / "alice").mkdir(parents=True, exist_ok=True)
    return {"root": str(tmp_path), "user": "alice", "source": "test"}


def test_schedule_schemas_split_and_mutual_exclusions():
    registry = discover_tools(ROOT, "alice")
    tools = {tool.name: tool for tool in registry.enabled_tools() if tool.plugin == "task_time"}
    assert set(tools) == {
        "schedule_list", "schedule_get", "schedule_history",
        "schedule_create", "schedule_update", "schedule_delete",
    }
    for tool in tools.values():
        assert "action" not in tool.input_schema["properties"]
        assert tool.input_schema["additionalProperties"] is False
    create = tools["schedule_create"].input_schema
    update = tools["schedule_update"].input_schema
    assert create["required"] == ["title", "prompt"]
    assert "retry" in create["properties"]
    assert "clear_timeout" not in create["properties"]
    assert create["properties"]["timeout"]["type"] == "object"
    assert update["properties"]["timeout"]["type"] == "object"
    assert "no_timeout" not in update["properties"] and "clear_timeout" not in update["properties"]
    assert tools["schedule_create"].annotations.time_plan_write == "create"
    assert tools["schedule_update"].annotations.time_plan_write == "update"
    assert tools["schedule_delete"].annotations.time_plan_write == "delete"
    with pytest.raises(ToolValidationError):
        validate_arguments(create, {
            "title": "x", "prompt": "y",
            "timeout": {"seconds": 10, "no_timeout": True},
        })
    with pytest.raises(ToolValidationError):
        validate_arguments(
            update,
            {"task_id": "cron_12345678", "timeout": {"seconds": 10, "clear_timeout": True}},
        )
    with pytest.raises(ToolValidationError):
        validate_arguments(
            update,
            {"task_id": "cron_12345678", "max_runs": 2, "clear_max_runs": True},
        )
    validate_arguments(create, {"title": "x", "prompt": "y", "timeout": {"seconds": 60}})
    validate_arguments(create, {"title": "x", "prompt": "y", "timeout": {"no_timeout": True}})
    validate_arguments(update, {"task_id": "cron_12345678", "timeout": {"clear_timeout": True}})


def test_schedule_tools_real_lifecycle(tmp_path):
    context = _context(tmp_path)
    created = time_tool.schedule_create(
        "每日报告", "生成每日报告", type="daily", time="09:00", context=context,
    )
    assert created["ok"] is True and created["operation"] == "schedule_create"
    task_id = created["task"]["task_id"]
    listed = time_tool.schedule_list(query="报告", context=context)
    assert listed["ok"] is True and listed["total"] == 1
    got = time_tool.schedule_get(task_id, context=context)
    assert got["ok"] is True and got["task"]["task_id"] == task_id
    assert got["next_run_at"] == got["task"]["next_run_at"]
    assert got["status"] == got["task"]["status"] == "enabled"
    assert got["last_run"] == got["task"]["last_run"] == ""
    assert "last_error" in got and "last_error" in got["task"]
    history = time_tool.schedule_history(task_id, context=context)
    assert history["ok"] is True and history["operation"] == "schedule_history"
    updated = time_tool.schedule_update(
        task_id, title="每日报告（新）", status="paused",
        retry={"max_retries": 1, "initial_seconds": 30, "max_seconds": 120, "on_timeout": False},
        context=context,
    )
    assert updated["ok"] is True and updated["task"]["status"] == "paused"
    assert updated["task"]["retry_max_retries"] == 1
    deleted = time_tool.schedule_delete(task_id, context=context)
    assert deleted["ok"] is True and deleted["deleted"] is True
    missing = time_tool.schedule_get(task_id, context=context)
    assert missing["ok"] is False and missing["error"]["code"] == "schedule_not_found"
