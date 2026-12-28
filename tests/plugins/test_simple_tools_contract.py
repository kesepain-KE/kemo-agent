"""New simple-tool contracts: attach_media, time, expand_call, store, todo, decision, wait."""
from __future__ import annotations

import threading
from pathlib import Path

import pytest

from plugins.attach_media import tool as attach_tool
from plugins.expand_call import tool as expand_tool
from plugins.get_current_time import tool as time_tool
from plugins.store_manage import tool as store_tool
from plugins.todo import tool as todo_tool
from plugins.user_decision import tool as decision_tool
from plugins.wait_for_condition import tool as wait_tool
from run.tools import (
    ToolValidationError, discover_tools, execute_tool, validate_arguments,
)
from tests.media_input_support import enqueue, make_host, make_root
from tests.cards.test_runtime import root  # noqa: F401

ROOT = Path(__file__).resolve().parents[2]


def test_simple_tool_manifests_and_annotations():
    registry = discover_tools(ROOT, "alice")
    attach = registry.get("attach_media")
    assert attach.operation == "attach_media" and attach.contract_version == "1.0"
    assert "oneOf" in attach.input_schema
    assert attach.annotations.dedup_policy == "reexecute"
    time_tool_def = registry.get("get_current_time")
    assert time_tool_def.operation == "get_current_time"
    assert time_tool_def.annotations.read_only is True
    expand = registry.get("expand_call")
    assert expand.operation == "expand_call" and expand.annotations.dedup_policy == "reexecute"
    wait_def = registry.get("wait_for_condition")
    assert wait_def.operation == "wait_for_condition"
    assert wait_def.annotations.batch_coupled is True
    assert wait_def.annotations.read_only is True
    decision = registry.get("user_decision")
    assert decision.annotations.decision_tool is True
    assert decision.annotations.wait_query is True
    assert decision.annotations.wait_action == "get"
    assert decision.annotations.wait_timeout_unit == "s"
    assert decision.annotations.wait_default == 30
    assert decision.annotations.wait_max == 60
    assert decision.annotations.batch_coupled is True
    todo_def = registry.get("todo")
    assert todo_def.annotations.todo_batch_family == "todo"
    assert todo_def.annotations.batch_coupled is True
    store = registry.get("store_manage")
    assert store.annotations.dedup_policy == "block"


def test_attach_media_mutual_exclusion_and_attachments(tmp_path):
    registry = discover_tools(ROOT, "alice")
    schema = registry.get("attach_media").input_schema
    with pytest.raises(ToolValidationError):
        validate_arguments(schema, {})
    with pytest.raises(ToolValidationError):
        validate_arguments(schema, {"paths": ["a"], "asset_ids": ["asset_a"]})
    validate_arguments(schema, {"paths": ["a"]})
    validate_arguments(schema, {"asset_ids": ["asset_a"]})
    config, image = make_root(tmp_path)
    host = make_host(tmp_path, config)
    receipt = enqueue(host, {"paths": [str(image)]})
    assert receipt["attachments"] == [{
        "asset_id": receipt["asset_ids"][0],
        "mime_type": "image/png",
        "size": image.stat().st_size,
        "checksum": receipt["assets"][0]["checksum_sha256"],
        "purpose": "native_main_input",
    }]
    assert attach_tool.run(paths=[str(image)], context={})["operation"] == "attach_media"


def test_get_current_time_unified_result():
    default = time_tool.run()
    assert default["operation"] == "get_current_time"
    assert default["timezone"] == "Asia/Shanghai"
    assert default["format"] == "iso" and default["value"] == default["local"]
    tokyo = time_tool.run(target_timezone="Asia/Tokyo", format="time")
    assert tokyo["timezone"] == "Asia/Tokyo" and tokyo["format"] == "time"
    assert tokyo["value"] == tokyo["target"]


def test_store_manage_conditions_and_error_contract(tmp_path):
    schema = discover_tools(ROOT, "alice").get("store_manage").input_schema
    with pytest.raises(ToolValidationError):
        validate_arguments(schema, {"action": "setup_progress"})
    with pytest.raises(ToolValidationError):
        validate_arguments(schema, {"action": "complete_setup", "setup_stage": "healthcheck"})
    with pytest.raises(ToolValidationError):
        validate_arguments(schema, {"action": "inspect", "setup_stage": "healthcheck"})
    with pytest.raises(ToolValidationError):
        validate_arguments(schema, {"action": "apply", "evidence_ref": "x"})
    validate_arguments(schema, {"action": "complete_setup", "setup_stage": "healthcheck", "setup_status": "deployed"})
    result = store_tool.run("inspect", context={"root": str(tmp_path), "user": "alice"})
    assert result["ok"] is False and result["operation"] == "store_manage"
    assert result["error"]["code"] and result["code"]


def test_todo_conditions_and_structured_unavailable(tmp_path):
    schema = discover_tools(ROOT, "alice").get("todo").input_schema
    with pytest.raises(ToolValidationError):
        validate_arguments(schema, {"action": "create"})
    with pytest.raises(ToolValidationError):
        validate_arguments(schema, {"action": "apply"})
    with pytest.raises(ToolValidationError):
        validate_arguments(schema, {"action": "get", "changes": []})
    with pytest.raises(ToolValidationError):
        validate_arguments(schema, {"action": "end"})
    validate_arguments(schema, {"action": "end", "reason": "停止"})
    validate_arguments(schema, {"action": "get", "offset": 0})
    unavailable = todo_tool.run(action="get", context={})
    assert unavailable["ok"] is False and unavailable["operation"] == "todo"
    assert unavailable["error"]["code"] == "todo_unavailable"


def test_user_decision_conditions_and_outcome(root):
    from run.cards import CardStore, IntegrationStore
    from run.tools.user_decisions import DecisionStore
    from tests.cards.test_user_decisions import QUESTION, enable, stored_question

    schema = discover_tools(ROOT, "alice").get("user_decision").input_schema
    with pytest.raises(ToolValidationError):
        validate_arguments(schema, {"action": "ask", "title": "t", "question": "q"})
    with pytest.raises(ToolValidationError):
        validate_arguments(schema, {"action": "get"})
    with pytest.raises(ToolValidationError):
        validate_arguments(schema, {"action": "close", "decision_id": "d"})
    with pytest.raises(ToolValidationError):
        validate_arguments(schema, {"action": "get", "decision_id": "d", "mode": "wait"})

    enable(root)
    store, integration, decision_id = stored_question(root, mode="async")
    context = {
        "root": str(store.root), "user": store.user,
        "source": integration.source, "session_id": integration.session_id,
        "integration_id": integration.id,
    }
    pending = decision_tool.run("get", decision_id=decision_id, context=context)
    assert pending["operation"] == "user_decision" and pending["outcome"] == "unanswered"
    DecisionStore(store).settle("web", "s1", decision_id, status="answered", option_id="pg")
    answered = decision_tool.run("get", decision_id=decision_id, context=context)
    assert answered["outcome"] == "answered"
    assert answered["answer"]["option_id"] == "pg"


def test_wait_for_condition_conditions_and_normal_timeout(tmp_path):
    schema = discover_tools(ROOT, "alice").get("wait_for_condition").input_schema
    with pytest.raises(ToolValidationError):
        validate_arguments(schema, {"condition": "process_exit", "timeout": 1})
    with pytest.raises(ToolValidationError):
        validate_arguments(schema, {"condition": "path_exists", "timeout": 1})
    with pytest.raises(ToolValidationError):
        validate_arguments(schema, {"condition": "tcp_open", "timeout": 1, "host": "127.0.0.1"})
    with pytest.raises(ToolValidationError):
        validate_arguments(schema, {"condition": "job_exit", "timeout": 1})
    context = {
        "root": str(tmp_path), "user": "alice", "source": "test",
        "session_id": "wait-contract", "cancel_event": threading.Event(),
    }
    result = wait_tool.run("path_missing", 1, check_interval=0.1, path="missing.txt", context=context)
    assert result["ok"] is True and result["operation"] == "wait_for_condition"
    assert result["matched"] is True and result["timeout"] is False
    assert result["observed"]["snapshot"]["exists"] is False
    assert result["elapsed"] >= 0 and result["elapsed_seconds"] == result["elapsed"]
    timed_out = wait_tool.run("path_exists", 1, check_interval=0.5, path="never.txt", context=context)
    assert timed_out["ok"] is True and timed_out["status"] == "timeout"
    assert timed_out["matched"] is False and timed_out["timeout"] is True
