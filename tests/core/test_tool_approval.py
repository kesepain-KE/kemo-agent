from pathlib import Path

import pytest

from run.tools import ToolDefinition, ToolError, execute_tool
from run.tools.approval import (
    ApprovalDecision,
    approval_context,
    check_tool_approval,
    describe_tool_call,
)


def definition(name: str, *, permission: str = "write", execution_mode: str = "thread") -> ToolDefinition:
    return ToolDefinition(
        name=name,
        description="test tool",
        input_schema={"type": "object"},
        version="1",
        enabled=True,
        entrypoint="tool.py:run",
        source="test",
        directory=Path("."),
        permission=permission,
        execution_mode=execution_mode,
        _callable=lambda **_: {"ok": True},
    )


def test_describe_tool_call_covers_side_effect_tools_and_redacts_long_values():
    samples = {
        "shell": {"action": "run", "command": "echo hello", "token": "secret"},
        "file": {"action": "write", "path": "notes/a.txt", "content": "x" * 500},
        "external_message": {"action": "send_message", "platform": "demo", "target": "chat-1", "message": "hello"},
        "network": {"action": "get", "url": "https://example.test/?token=secret"},
        "expand_call": {"scope": "user", "module": "demo", "command": "run", "params": {"secret": "x"}},
        "memory_manage": {"action": "query", "tier": "permanent", "query": "审批"},
        "task_time": {"action": "create", "title": "daily report", "time": "09:00"},
        "subagent_dispatch": {"action": "call", "agent": "general_worker", "input": {"task": "inspect"}},
    }

    for name, arguments in samples.items():
        text = describe_tool_call(name, arguments, definition=definition(name))
        assert name in text
        assert "secret" not in text
        assert "[已省略" in text or len(text) <= 600


def test_approval_context_is_model_readable_and_pure():
    value = approval_context(
        "task_time",
        {"action": "create", "title": "daily", "time": "09:00"},
        {
            "source": "background:cron:task-1",
            "session_id": "session-1",
            "integration_id": "integration-1",
            "task_plan_id": "plan-1",
            "retry_recovery": True,
        },
        definition=definition("task_time", permission="write", execution_mode="process"),
    )

    assert value["tool_name"] == "task_time"
    assert value["permission"] == "write"
    assert value["execution_mode"] == "process"
    assert value["action"] == "create"
    assert value["target"]["title"] == "daily"
    assert value["source"] == "background:cron:task-1"
    assert value["unattended"] is True
    assert value["session_id"] == "session-1"
    assert value["integration_id"] == "integration-1"
    assert value["task_plan_id"] == "plan-1"
    assert value["retry_recovery"] is True


def test_default_approval_is_always_allow_without_execution_side_effects():
    assert check_tool_approval("shell", {"command": "echo ok"}, {}) == ApprovalDecision("allow")


def test_execute_tool_reaches_the_shared_approval_call_point_for_three_callers(tmp_path, monkeypatch):
    seen = []

    def spy(tool_name, arguments, context, *, definition):
        seen.append((tool_name, context.get("source"), definition.permission))
        return ApprovalDecision("allow")

    monkeypatch.setattr("run.tools.approval.check_tool_approval", spy)
    tool = definition("probe")
    for source in ("web", "subagent", "background:cron:task-1"):
        assert execute_tool(
            tool,
            {},
            context={"root": str(tmp_path), "user": "alice", "source": source},
            timeout=1,
        ) == {"ok": True}

    assert seen == [
        ("probe", "web", "write"),
        ("probe", "subagent", "write"),
        ("probe", "background:cron:task-1", "write"),
    ]


def test_approval_exception_is_rejected_with_existing_tool_error(monkeypatch):
    monkeypatch.setattr(
        "run.tools.approval.check_tool_approval",
        lambda *args, **kwargs: (_ for _ in ()).throw(RuntimeError("unavailable")),
    )
    with pytest.raises(ToolError, match="TOOL_APPROVAL_ERROR"):
        execute_tool(definition("probe"), {}, context={}, timeout=1)
