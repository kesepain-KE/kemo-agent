"""General worker permissions and fake-provider integration; no live models."""

from __future__ import annotations

import json
import shutil
from pathlib import Path

import pytest

from agents._runtime.resources import (
    build_agent_prompt_bundle,
    build_agent_tool_registry,
    effective_knowledge_scopes,
)
from plugins.expand_call.tool import run as expand_call
from plugins.subagent_dispatch.tool import run as dispatch
from provider.schema import ChatResponse, ToolCall
from run.agents import (
    AgentError, AgentInputError, AgentManifestError, AgentOutputError, AgentRunner, AgentScheduler,
    discover_agents,
)
from run.agents import ExternalAgentError, validate_json_schema
from tests.agents.test_subagent_hotplug import ScriptedProvider


REPOSITORY = Path(__file__).resolve().parents[2]
OUTPUT = {
    "status": "completed", "summary": "done", "results": ["processed"],
    "verification": ["checked"], "remaining": [], "artifacts": [],
}
TASK_RESULT = {
    "direction": "agents",
    "candidates": [{
        "title": "示例事件", "event_date": "2026-12-11", "scores": [1, 2],
        "verified": True, "note": None,
    }],
    "sources_checked": ["https://example.com"],
    "failed_sources": [],
}


@pytest.fixture
def workspace(tmp_path):
    for name in (
        "agents", "plugins", "config", "skills", "knowledge/global",
        "knowledge/share", "expand/global", "expand/share", "sense",
    ):
        (tmp_path / name).mkdir(parents=True, exist_ok=True)
    for user in ("alice", "bob"):
        for name in ("agents", "user_skills", "expand", "knowledge", "download"):
            (tmp_path / "users" / user / name).mkdir(parents=True)
        (tmp_path / "users" / user / "user_config.yaml").write_text("{}", "utf-8")
    shutil.copytree(REPOSITORY / "agents/general_worker", tmp_path / "agents/general_worker")
    config = {
        "provider": {
            "type": "kemo", "base_url": "http://127.0.0.1:1",
            "api_key": "fake", "model": "mock", "stream": False,
        },
        "tools": {"timeout": 3},
    }
    (tmp_path / "config/global_config.yaml").write_text(json.dumps(config), "utf-8")
    (tmp_path / "users/alice/user_config.yaml").write_text(json.dumps(config), "utf-8")
    (tmp_path / "skills/register.py").write_text(
        "from pathlib import Path\n"
        "def register(registry):\n"
        "    registry.add_skills('shared', Path(__file__).resolve().parent)\n", "utf-8",
    )
    return tmp_path, config


def plugin(root, name, *, enabled=True):
    directory = root / "plugins" / name
    directory.mkdir()
    tool = {
        "name": name, "description": name, "version": "1",
        "enabled": enabled, "entrypoint": "tool.py:run",
        "input_schema": {"type": "object", "additionalProperties": False},
    }
    (directory / 'SKILL.md').write_text(f'# {name}\n{name}\n\n', 'utf-8')
    (directory / 'plugin.yaml').write_text(json.dumps(tool), 'utf-8')
    (directory / "tool.py").write_text("def run(*, context): return {'ok': True}\n", "utf-8")


def skill(path, marker):
    path.mkdir()
    (path / "SKILL.md").write_text(f"# {marker}\n{marker}\n", "utf-8")


def test_discovery_defaults_and_strict_input(workspace):
    root, _ = workspace
    definition = discover_agents(root, "alice").get("general_worker")
    assert definition in discover_agents(root, "alice").public_agents("main_agent")
    assert definition.model_profile == "default"
    assert definition.executor == "builtin:llm"
    assert definition.execution == "sync"
    assert definition.capabilities.max_tool_iterations == 80
    assert not definition.capabilities.inherit_main_history
    assert not definition.capabilities.inherit_current_request
    validate_json_schema({"task": "read files"}, definition.input_schema)
    assert definition.output_schema == {"type": "object", "additionalProperties": True}
    for result in ({}, TASK_RESULT, OUTPUT):
        validate_json_schema(result, definition.output_schema)
    for result in ([], "text", None):
        with pytest.raises(AgentInputError):
            validate_json_schema(result, definition.output_schema)
    for payload in ({}, {"task": ""}, {"task": "   "}, {"task": "a", "allowed_tools": ["*"]}):
        with pytest.raises(AgentInputError):
            validate_json_schema(payload, definition.input_schema)


def test_general_worker_accepts_task_defined_structured_output(workspace):
    root, config = workspace
    provider = ScriptedProvider([ChatResponse(text="", tool_calls=[
        ToolCall("submit", "submit_structured_output", TASK_RESULT),
    ])])
    runner = AgentRunner(root, "alice", config=config, provider_factory=lambda _: provider)

    result = runner.run(
        "general_worker", {"task": "返回 direction 和 candidates 对象数组"},
        structured_output_tool=True,
    )

    assert result.data == TASK_RESULT
    assert result.metadata["structured_output_transport"] == "tool"
    [request] = provider.requests
    assert request.tools is not None
    [tool] = request.tools
    assert tool["function"]["name"] == "submit_structured_output"
    assert tool["function"]["strict"] is False
    assert tool["function"]["parameters"] == runner.registry.get("general_worker").output_schema
    assert "这六个字段是默认建议，不是必填项" in request.messages[0]["content"]


def test_general_worker_rejects_multiple_structured_submissions(workspace):
    root, config = workspace
    provider = ScriptedProvider([ChatResponse(text="", tool_calls=[
        ToolCall(f"submit-{i}", "submit_structured_output", TASK_RESULT) for i in range(2)
    ])])
    runner = AgentRunner(root, "alice", config=config, provider_factory=lambda _: provider)

    with pytest.raises(AgentOutputError, match="必须且只能调用一次"):
        runner.run("general_worker", {"task": "返回候选"}, structured_output_tool=True)

    assert len(provider.requests) == 1


def test_open_task_plan_uses_nonstrict_transport_but_validates_business_output(workspace):
    root, config = workspace
    shutil.copytree(REPOSITORY / "agents/task_plan", root / "agents/task_plan")
    provider = ScriptedProvider([ChatResponse(text="", tool_calls=[
        ToolCall("submit", "submit_structured_output", {"action": "edit", "steps": []}),
    ])])
    runner = AgentRunner(root, "alice", config=config, provider_factory=lambda _: provider)

    with pytest.raises(AgentOutputError, match="action 与请求不一致"):
        runner.run("task_plan", {"action": "create", "goal": "核对此计划"}, structured_output_tool=True)
    [request] = provider.requests
    assert request.tools is not None
    [tool] = request.tools
    assert tool["function"]["name"] == "submit_structured_output"
    assert tool["function"]["strict"] is False


@pytest.mark.parametrize(("text", "message"), [
    ('[{"title":"候选"}]', "必须是 JSON 对象"),
    ('{"score":NaN}', "非有限数值"),
    ('{"score":1e999}', "非有限数值"),
    ('{"direction":"agents"} {"other":true}', "包含额外结构"),
    ('{"direction":"agents"} null', "多个 JSON 值"),
    ('{"direction":"agents"} "未闭合', "包含额外结构"),
    ('```json\n{"direction":"agents"}', "代码围栏未配对"),
])
def test_general_worker_bounds_invalid_text_output_repair(workspace, text, message):
    root, config = workspace
    provider = ScriptedProvider([ChatResponse(text=text), ChatResponse(text=text)])
    runner = AgentRunner(root, "alice", config=config, provider_factory=lambda _: provider)

    with pytest.raises(AgentOutputError, match=message) as caught:
        runner.run("general_worker", {"task": "返回候选"})

    assert caught.value.raw_text == text
    assert len(provider.requests) == 2
    assert "框架最终输出纠错" in provider.requests[1].messages[-1]["content"]
    assert not provider.requests[1].tools


def test_wildcard_plugins_follow_user_policy_disable_and_hotplug(workspace):
    root, config = workspace
    for name in ("first", "second", "subagent_dispatch"):
        plugin(root, name)
    plugin(root, "disabled", enabled=False)
    definition = discover_agents(root).get("general_worker")
    assert set(build_agent_tool_registry(root, "alice", definition, config).tools) == {"first", "second"}
    config["plugins"] = {"whitelist": ["first", "subagent_dispatch"]}
    assert set(build_agent_tool_registry(root, "alice", definition, config).tools) == {"first"}
    plugin(root, "new_plugin")
    config["plugins"] = {"whitelist": []}
    assert set(build_agent_tool_registry(root, "alice", definition, config).tools) == {
        "first", "second", "new_plugin",
    }


def test_skills_paths_user_isolation_and_knowledge_policy(workspace):
    root, config = workspace
    skill(root / "skills/allowed", "SHARED_ALLOWED")
    skill(root / "skills/denied", "SHARED_DENIED")
    skill(root / "users/alice/user_skills/private", "ALICE_PRIVATE")
    skill(root / "users/bob/user_skills/private", "BOB_PRIVATE")
    for scope, directory in (
        ("global", root / "knowledge" / "global"), ("shared", root / "knowledge" / "share"),
        ("user", root / "users/alice/knowledge"),
    ):
        (directory / "index.md").write_text(f"# {scope.upper()}_KNOWLEDGE\n", "utf-8")
    config["skills"] = {"shared_whitelist": ["allowed"]}
    definition = discover_agents(root).get("general_worker")
    bundle = build_agent_prompt_bundle(root, "alice", definition, config)
    assert "SHARED_ALLOWED" in bundle.text
    assert "SHARED_DENIED" not in bundle.text
    assert "ALICE_PRIVATE" in bundle.text
    assert "BOB_PRIVATE" not in bundle.text
    assert "users/alice/user_skills/private/SKILL.md" in bundle.text
    assert "skills/allowed/SKILL.md" in bundle.text
    assert set(bundle.diagnostics["knowledge_scopes"]) == {"global", "shared", "user"}
    assert "GLOBAL_KNOWLEDGE" not in bundle.text
    assert "SHARED_KNOWLEDGE" not in bundle.text
    assert "USER_KNOWLEDGE" not in bundle.text
    config["knowledge"] = {"use_global": False, "use_shared": False}
    restricted = build_agent_prompt_bundle(root, "alice", definition, config)
    assert restricted.diagnostics["knowledge_scopes"] == ["user"]
    assert effective_knowledge_scopes(definition, config) == ("user",)
    assert "GLOBAL_KNOWLEDGE" not in restricted.text
    assert "SHARED_KNOWLEDGE" not in restricted.text
    assert "USER_KNOWLEDGE" not in restricted.text


def test_no_expand_or_perception_injection_even_when_main_enables_it(workspace, monkeypatch):
    root, config = workspace
    from run.config import PromptSourceRegistry

    def forbidden(*args, **kwargs):
        pytest.fail("Subagent must not select Expand or perception injection")

    monkeypatch.setattr(PromptSourceRegistry, "select_expand", forbidden)
    monkeypatch.setattr(PromptSourceRegistry, "select_perception", forbidden)
    config["expand"] = {"prompt_injection": True}
    config["perception"] = {"prompt_injection": True}
    bundle = build_agent_prompt_bundle(
        root, "alice", discover_agents(root).get("general_worker"), config,
    )
    assert not {"expand", "expand_data", "perception"} & set(bundle.section_order)


def test_string_pattern_validation_reports_bad_input_and_bad_schema():
    validate_json_schema("a", {"type": "string", "pattern": "\\S"})
    with pytest.raises(AgentInputError, match="不符合 pattern"):
        validate_json_schema(" ", {"type": "string", "pattern": "\\S"})
    with pytest.raises(AgentInputError, match="Schema pattern 无效"):
        validate_json_schema("a", {"type": "string", "pattern": "["})


def test_json_schema_validation_enforces_numeric_and_composition_keywords():
    schema = {
        "type": "object",
        "properties": {
            "count": {"type": "integer", "minimum": 1},
            "choice": {
                "anyOf": [
                    {"type": "string", "const": "a"},
                    {"type": "integer", "minimum": 2},
                ]
            },
            "items": {
                "type": "array",
                "items": {
                    "type": "object",
                    "allOf": [
                        {
                            "required": ["name"],
                            "properties": {"name": {"type": "string"}},
                        },
                        {
                            "required": ["value"],
                            "properties": {
                                "value": {"type": "integer", "maximum": 5}
                            },
                        },
                    ],
                },
            },
        },
        "required": ["count", "choice", "items"],
    }
    validate_json_schema(
        {"count": 1, "choice": "a", "items": [{"name": "x", "value": 5}]},
        schema,
    )
    cases = (
        (
            {"count": 0, "choice": "a", "items": []},
            "$.count",
            "enum",
            "不能小于 1",
        ),
        (
            {"count": 1, "choice": "c", "items": []},
            "$.choice",
            "one_of",
            "不符合 anyOf 约束",
        ),
        (
            {"count": 1, "choice": "a", "items": [{"name": "x"}]},
            "$.items[0]",
            "missing",
            "缺少字段：value",
        ),
        (
            {"count": 1, "choice": "a", "items": [{"name": "x", "value": 6}]},
            "$.items[0].value",
            "enum",
            "不能大于 5",
        ),
    )
    for value, field_path, reason, message in cases:
        with pytest.raises(AgentInputError, match=message) as caught:
            validate_json_schema(value, schema)
        assert caught.value.field_path == field_path
        assert caught.value.reason == reason


def test_json_schema_validation_preserves_legacy_one_of_contract():
    schema = {"type": "object", "oneOf": [{"required": ["a"]}, {"required": ["b"]}]}
    with pytest.raises(
        AgentInputError, match="必须且只能匹配 oneOf 中的一个结构"
    ) as caught:
        validate_json_schema({}, schema)
    assert caught.value.field_path == "$"
    assert caught.value.reason == "one_of"


@pytest.mark.parametrize("action", ["list", "call", "create", "status", "read_result", "cancel"])
def test_dispatch_refuses_trusted_child_context_before_any_side_effect(action):
    with pytest.raises(AgentError, match="不能创建、调度或管理"):
        dispatch(action, context={"caller": "subagent"})


def test_expand_allows_normal_command_but_rejects_declared_agent_bridge(workspace, monkeypatch):
    root, _ = workspace
    directory = root / "users/alice/expand/demo"
    directory.mkdir()
    (directory / "module.yaml").write_text(json.dumps({
        'name': 'demo',
        'explain': 'demo',
        'input_open': False,
        'input_file': 'input_data.md',
        'health': '正常',
        'update_script': 'data_update.py',
        'control_open': True,
        'control_script': 'start_expand.py',
        'control_entry': 'expand_control.md',
        'kind': 'expand',
    }), "utf-8")
    (directory / "data_update.py").write_text("def update(): return True\n", "utf-8")
    (directory / "expand_control.md").write_text("normal and agent_call", "utf-8")
    (directory / "start_expand.py").write_text("def execute(command, params): return {}\n", "utf-8")
    path = directory / "agent_bridge.json"
    path.write_text(json.dumps({"schema_version": 1, "agents": [{
        "name": "remote", "description": "remote", "command": "agent_call",
    }]}), "utf-8")
    calls = []

    def invoke(**kwargs):
        calls.append(kwargs)
        return {"result": {"ok": True}, "artifacts": []}

    monkeypatch.setattr("plugins.expand_call.tool.invoke_expand", invoke)
    context = {"root": str(root), "user": "alice", "caller": "subagent", "tool_timeout": 3}
    assert expand_call("user", "demo", "normal", context=context)["result"]["ok"]
    with pytest.raises(ExternalAgentError, match="不能通过拓展调度"):
        expand_call("user", "demo", "agent_call", context=context)
    assert len(calls) == 1
    # Main agent remains authorized to use an external binding.
    expand_call("user", "demo", "agent_call", context={**context, "caller": "main_agent"})
    assert len(calls) == 2
    path.write_text("not json", "utf-8")
    with pytest.raises(ExternalAgentError, match="JSON"):
        expand_call("user", "demo", "agent_call", context=context)
    assert len(calls) == 2


def test_real_file_tool_roundtrip_and_no_history_inheritance(workspace):
    root, config = workspace
    shutil.copytree(REPOSITORY / "plugins/file", root / "plugins/file")
    target = root / "users/alice/download/report.txt"
    provider = ScriptedProvider([
        ChatResponse(text="", tool_calls=[
            ToolCall("write", "file", {"action": "write", "path": str(target), "content": "verified"}),
        ]),
        ChatResponse(text="", tool_calls=[
            ToolCall("read", "file", {"action": "read", "path": str(target)}),
        ]),
        ChatResponse(text=json.dumps({
            **OUTPUT, "artifacts": [{
                "scope": "download", "relative_path": "report.txt", "name": "report.txt",
            }],
        }), model="mock"),
    ])
    result = AgentRunner(
        root, "alice", config=config, provider_factory=lambda _: provider,
    ).run("general_worker", {"task": "Write and read report", "context": "explicit-only"})
    assert target.read_text("utf-8") == "verified"
    assert result.data["artifacts"][0]["relative_path"] == "report.txt"
    assert [item["status"] for item in result.metadata["tool_calls"]] == ["completed", "completed"]
    assert len(provider.requests) == 3
    assert "explicit-only" in provider.requests[0].messages[-1]["content"]


@pytest.mark.parametrize("details", [
    {"constraints": "只读检查", "acceptance_criteria": "给出结论和代码位置"},
    {"constraints": ["只读检查"], "acceptance_criteria": ["给出结论", "附代码位置"]},
])
def test_background_dispatch_accepts_sync_worker_and_returns_result(workspace, monkeypatch, details):
    root, config = workspace
    provider = ScriptedProvider([ChatResponse(text=json.dumps(OUTPUT), model="mock")])
    runner = AgentRunner(root, "alice", config=config, provider_factory=lambda _: provider)
    scheduler = AgentScheduler(runner)
    monkeypatch.setattr("plugins.subagent_dispatch.tool.get_agent_scheduler", lambda *a, **kw: scheduler)
    context = {"root": str(root), "user": "alice", "source": "web", "session_id": "test"}
    payload = {"task": "check", **details}
    try:
        response = dispatch(
            "call", agent="general_worker", wait=False, input=payload, context=context,
        )
        assert response["status"] in {"queued", "running"} and response["detached"]
        result = scheduler.wait(response["task_id"], timeout=5, source="web", session_id="test")
        assert result.data == OUTPUT
        snapshot = scheduler.get(response["task_id"], source="web", session_id="test")
        assert snapshot["status"] == "completed"
        assert json.loads(provider.requests[0].messages[-1]["content"]) == payload
    finally:
        scheduler.close()


@pytest.mark.parametrize("field", ["user_knowledge", "global_knowledge", "shared_knowledge"])
def test_new_boolean_permissions_reject_non_boolean(workspace, field):
    root, _ = workspace
    path = root / "agents/general_worker/agent-config.json"
    raw = json.loads(path.read_text("utf-8"))
    raw[field] = "true"
    path.write_text(json.dumps(raw), "utf-8")
    with pytest.raises(AgentManifestError, match="布尔值"):
        discover_agents(root)
