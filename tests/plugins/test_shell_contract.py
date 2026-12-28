"""New shell exec/process_* contracts backed by the existing execution engine."""
from __future__ import annotations

import sys
from pathlib import Path

import pytest

from run.tools import ToolValidationError, discover_tools, execute_tool, validate_arguments

ROOT = Path(__file__).resolve().parents[2]


@pytest.fixture()
def tools(tmp_path):
    (tmp_path / "users" / "alice").mkdir(parents=True)
    registry = discover_tools(ROOT, "alice")
    context = {
        "root": str(tmp_path), "user": "alice", "source": "cli",
        "session_id": "shell-contract", "tool_timeout": 30,
    }

    def run(name: str, **arguments):
        tool = registry.get(name)
        validate_arguments(tool.input_schema, arguments)
        return execute_tool(tool, arguments, context=context, timeout=30)

    return run, tmp_path


def test_exec_schema_conditions_and_foreground_result(tools):
    run, _ = tools
    schema = discover_tools(ROOT, "alice").get("exec").input_schema
    with pytest.raises(ToolValidationError):
        validate_arguments(schema, {})
    with pytest.raises(ToolValidationError):
        validate_arguments(schema, {"command": "echo x", "interactive": True})
    with pytest.raises(ToolValidationError):
        validate_arguments(schema, {"command": "echo x", "background": True, "stdin": "x"})
    with pytest.raises(ToolValidationError):
        validate_arguments(schema, {"command": "echo x", "timeout_ms": 1500})
    result = run("exec", command="echo contract-ok")
    assert result["ok"] is True and result["exit_code"] == 0
    assert result["terminal"] is True and result["status"] == "completed"
    assert "contract-ok" in result["output"]
    assert result["operation"] == "exec"
    failed = run("exec", command="exit 7")
    assert failed["ok"] is False and failed["exit_code"] == 7
    assert failed["terminal"] is True and failed["status"] == "completed"


def test_exec_timeout_is_command_failure_with_effective_timeout(tools):
    run, _ = tools
    command = f'"{sys.executable}" -c "import time; time.sleep(3)"'
    result = run("exec", command=command, timeout_ms=1000)
    assert result["ok"] is False and result["timed_out"] is True
    assert result["terminal"] is True and result["effective_timeout_ms"] == 1000


def test_background_exec_process_status_read_cancel(tools):
    run, _ = tools
    command = f'"{sys.executable}" -c "import time; print(\'start\', flush=True); time.sleep(10)"'
    started = run("exec", command=command, background=True, label="contract")
    assert started["ok"] is True and started["process_id"]
    assert started["terminal"] is False and started["status"] in {"starting", "running"}
    pid = started["process_id"]
    read = run("process_read", process_id=pid, wait=True, timeout_ms=1000)
    assert read["ok"] is True and "start" in read["output"]
    assert isinstance(read["next_cursor"], int) and read["next_cursor"] > 0
    status = run("process_status", process_id=pid)
    assert status["ok"] is True and status["process_id"] == pid and status["terminal"] is False
    cancelled = run("process_cancel", process_id=pid)
    assert cancelled["ok"] is True
    final = run("process_status", process_id=pid, wait=True, timeout_ms=1000)
    assert final["ok"] is True and final["terminal"] is True
    assert final["status"] == "cancelled" and final["cancelled"] is True
    with pytest.raises(ToolValidationError):
        validate_arguments(discover_tools(ROOT, "alice").get("process_status").input_schema, {})
