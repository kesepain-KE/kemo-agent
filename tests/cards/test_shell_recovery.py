"""Reproduce the failure boundary without executing model commands."""
from __future__ import annotations

from pathlib import Path

import pytest

from provider.protocol.diagnostics import safe_invalid_tool_details
from run.tools import discover_tools, tool_argument_repair_hint, validate_tool_call_batch
from tests.cards.test_runtime import call, definition, response, root, run  # noqa: F401


SCHEMA = {"type": "object", "properties": {
    "command": {"type": "string"}, "timeout": {"type": "integer", "minimum": 1, "maximum": 86400},
    "background": {"type": "boolean"},
}, "required": ["command"], "additionalProperties": False}


def test_unknown_tool_is_not_a_json_syntax_error():
    value = {"reason": "invalid_tool_arguments", "details": {"invalid_tool_calls": [{
        "name": "shell", "validation_error": {"kind": "unknown_tool", "unsafe": "secret-token"},
    }]}}
    once = safe_invalid_tool_details(value)
    assert once["invalid_tool_calls"][0]["validation_error"] == {"kind": "unknown_tool"}
    assert "secret-token" not in str(once)
    assert safe_invalid_tool_details(once) == once
    hint = tool_argument_repair_hint({"incomplete_details": once}, {})
    assert "shell" in hint and "未提供" in hint and "JSON" not in hint


@pytest.mark.parametrize("value", ["60秒", " 60", "1.5", "01", "0", "86401", True, "-1"])
def test_shell_timeout_does_not_guess_or_bypass_limits(value):
    item = call("shell", command="offline", timeout=value)
    assert validate_tool_call_batch([item], {"shell": SCHEMA})


def test_shell_timeout_normalized_once_without_switch_coercion(root):
    shell = discover_tools(Path(__file__).resolve().parents[2], "alice").get("shell")
    requests = []

    class Provider:
        def create(self, request):
            requests.append(request)
            if len(requests) == 1:
                return response(request, "", [call("shell", command="echo shell-check", timeout="60")])
            return response(request)

    events = list(run(root, Provider(), tools=[shell]))
    assert events[-1].metadata["status"] == "completed"
    assert len([e for e in events if e.type == "tool_call_start"]) == 1
    receipts = [e for e in events if e.type == "tool_call_result" and not e.metadata.get("execution_live")]
    assert len(requests) == 2 and len(receipts) == 1
    assert receipts[0].arguments == {"command": "echo shell-check", "timeout": 60}
    assert receipts[0].result["ok"] and "shell-check" in receipts[0].result["result"]["output"]
    assert validate_tool_call_batch([call("shell", command="offline", background="true")], {"shell": SCHEMA})
    assert validate_tool_call_batch([call("other", command="offline", timeout="60")], {"other": SCHEMA})


def test_mixed_batch_explains_unavailable_tool_and_executes_nothing(root):
    invoked, requests = [], []
    work = definition(root, lambda **kw: (invoked.append(kw) or {"ok": True}))

    class Provider:
        def create(self, request):
            requests.append(request)
            if len(requests) == 1:
                return response(request, "", [call(), call("shell", "callid_b", command="offline")])
            return response(request)

    events = list(run(root, Provider(), tools=[work]))
    assert events[-1].metadata["status"] == "completed"
    assert len(requests) == 2 and not invoked
    assert "未提供" in requests[-1].system_prompt and "JSON 解析失败" not in requests[-1].system_prompt


def test_native_replay_preserves_raw_identity_and_gives_field_hint():
    item = call("shell", command="offline", timeout="60")
    item.arguments_raw = '{"command":"offline","timeout":"60"}'
    error = validate_tool_call_batch([item], {"shell": SCHEMA}, native_replay=True)
    assert error and item.arguments["timeout"] == "60"
    hint = tool_argument_repair_hint(error, {"shell": SCHEMA})
    assert "timeout" in hint and "整数" in hint and "offline" not in hint
    item.arguments_raw = '{"command":"offline","timeout":'
    assert validate_tool_call_batch([item], {"shell": SCHEMA})


def test_disabled_tool_does_not_request_escape_repairs_on_exhaustion(root):
    requests = []

    class Provider:
        def create(self, request):
            requests.append(request)
            return response(request, "", [call("shell", f"callid_{len(requests)}", command="offline")])

    events = list(run(root, Provider(), tools=[definition(root, lambda **kw: {"ok": True})]))
    assert len(requests) == 5
    assert all("未提供工具 shell" in r.system_prompt for r in requests[1:])
    assert not any(e.type == "tool_call_start" for e in events)
    error = events[-1].error
    assert error and error["code"] == "invalid_tool_arguments"
    assert "未提供工具 shell" in error["message"] and "JSON 解析失败" not in error["message"]
