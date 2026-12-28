"""Contract foundation: descriptors, normalization, approval, results and batch parity."""
from __future__ import annotations

import json
from pathlib import Path

import pytest

from provider.protocol.models import ToolCallItem
from run.conversation.batch_policy import batch_can_admit_independently
from run.tools import (
    ToolDefinition,
    discover_tools,
    partition_tool_call_batch,
    tool_result_payload,
    validate_arguments,
)
from run.tools.approval import (
    ApprovalDecision,
    ApprovalHook,
    ApprovalRequirement,
    NoopApprovalHook,
    check_tool_approval,
    build_tool_proposal,
)
from run.tools.contracts import ToolErrorInfo, ToolResult
from run.tools.normalize import normalize_arguments

ROOT = Path(__file__).resolve().parents[2]


def call(name: str, arguments: dict, call_id: str = "call_1") -> ToolCallItem:
    return ToolCallItem(
        id=call_id, call_id="callid_" + call_id, name=name, arguments=arguments,
    )


def test_model_catalog_exposes_new_tools_without_legacy_action_schemas():
    registry = discover_tools(ROOT, "alice")
    advertised = {tool.name: tool for tool in registry.enabled_tools()}
    assert "read_file" in advertised and "apply_patch" in advertised
    assert "exec" in advertised and "process_status" in advertised
    assert "http_request" in advertised and "read_url" in advertised
    for legacy_name in ("file", "shell", "network"):
        assert legacy_name not in advertised
        assert legacy_name in registry.tools
        assert registry.tools[legacy_name].advertised is False
    for name in ("read_file", "write_file", "apply_patch", "exec", "http_request", "read_url"):
        schema = advertised[name].input_schema
        assert "action" not in schema.get("properties", {})
        assert schema.get("additionalProperties") is False
    assert advertised["exec"].input_schema["required"] == ["command"]
    assert set(advertised["move_path"].input_schema["required"]) == {"path", "dst_path"}
    assert advertised["read_file"].contract_version == "1.0"


def test_legacy_same_name_tool_resolves_by_arguments_without_advertising_action():
    registry = discover_tools(ROOT, "alice")
    legacy = registry.resolve("file", {"action": "read", "path": "x.txt"})
    assert legacy.name == "file" and legacy.legacy and not legacy.advertised
    # The retired name stays hidden and still validates against its old schema.
    assert registry.resolve("file", {"path": "x.txt"}).legacy
    schema = {tool.name: tool.input_schema for tool in registry.enabled_tools()}
    assert "file" not in schema
    for name in ("read_file", "write_file", "apply_patch", "exec", "http_request", "read_url"):
        assert "action" not in schema[name].get("properties", {})


def test_normalization_injects_new_defaults_and_legacy_coercion_is_scoped():
    registry = discover_tools(ROOT, "alice")
    read_file = registry.get("read_file")
    normalized = normalize_arguments(read_file, {"path": "a.txt"})
    assert normalized["max_lines"] == 500
    assert normalized["max_bytes"] == 52428800

    legacy_shell = registry.get("shell")
    status = normalize_arguments(
        legacy_shell, {"action": "status", "job_id": "job_1", "wait": "true", "timeout": "60"},
    )
    assert status["timeout"] == 60 and status["wait"] is True
    call_item = call(
        "subagent_dispatch", {"action": "call", "agent": "x", "timeout": "60"},
    )
    schemas = {tool.name: tool.input_schema for tool in registry.enabled_tools()}
    error = partition_tool_call_batch(
        [call_item], schemas, registry_tools=registry.tools,
    )[2]
    assert error is not None  # action=call must not inherit status-only timeout coercion


def test_partition_accepts_legacy_hidden_calls_but_validates_new_schemas():
    registry = discover_tools(ROOT, "alice")
    advertised = {tool.name: tool.input_schema for tool in registry.enabled_tools()}
    valid, invalid, error = partition_tool_call_batch(
        [call("read_file", {"path": "a.txt"}), call("exec", {"background": True})],
        advertised, registry_tools=registry.tools,
    )
    assert len(valid) == 1 and len(invalid) == 1 and error is not None
    assert invalid[0].name == "exec"
    legacy_valid, legacy_invalid, legacy_error = partition_tool_call_batch(
        [call("file", {"action": "read", "path": "a.txt"})],
        advertised, registry_tools=registry.tools,
    )
    assert len(legacy_valid) == 1 and not legacy_invalid and legacy_error is None


def test_independent_batch_policy_reads_annotations():
    registry = discover_tools(ROOT, "alice")
    good = call("read_file", {"path": "a.txt"})
    assert batch_can_admit_independently([good], registry.tools)
    assert not batch_can_admit_independently(
        [call("write_file", {"path": "a.txt", "content": "x"})], registry.tools,
    )
    assert not batch_can_admit_independently(
        [call("exec", {"command": "echo hi"})], registry.tools,
    )


def test_tool_result_envelope_and_standard_error():
    result = ToolResult.failure(
        "stale_file", "文件已变化", repair_action="reread_then_retry",
        field_path="expected_sha256",
    )
    payload = result.to_payload()
    assert payload["ok"] is False and payload["error"]["code"] == "stale_file"
    assert payload["error"]["repair_action"] == "reread_then_retry"
    assert payload["error"]["field_path"] == "expected_sha256"
    assert payload["diff"] is None and payload["artifacts"] == []

    legacy_payload = tool_result_payload(
        "exec", {"ok": False, "exit_code": 3, "timed_out": False, "cancelled": False},
        root=ROOT, user="alice",
    )
    assert legacy_payload["error"]["category"] == "shell_command_exit"


def test_approval_hook_is_proposal_based_and_noop_allows_without_side_effects(tmp_path):
    registry = discover_tools(ROOT, "alice")
    definition = registry.get("http_request")
    proposal = build_tool_proposal(
        "http_request",
        {"method": "POST", "url": "https://example.test/?token=secret", "body": "hello"},
        {"source": "web", "session_id": "s"},
        definition=definition,
    )
    assert proposal.tool == "http_request" and proposal.operation == "http_request"
    assert "secret" not in proposal.display
    assert proposal.arguments_hash
    assert isinstance(NoopApprovalHook(), ApprovalHook) or hasattr(NoopApprovalHook(), "inspect")
    requirement = NoopApprovalHook().inspect(proposal)
    assert requirement == ApprovalRequirement("allow", requirement.reason)
    assert check_tool_approval(
        "http_request", {"method": "GET", "url": "https://example.test/"},
        {}, definition=definition,
    ) == ApprovalDecision("allow", "")
