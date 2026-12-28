from __future__ import annotations

import json
from unittest.mock import Mock

import pytest

from message.identity import IdentityBinding, IdentityResolver
from message.plugin import FileMessageTransport, MessagePluginConfig, MessagePluginError
from message.router import MessageRouter
from message.transport import MockTransport, TransportPolicy, TransportRegistrationError, TransportRegistry
from run.infra import LogStore
from run.infra.runtime_diagnostics import runtime_event_snapshot
from run.tools import ToolRegistry
from tests.message.test_message_runtime import _done_events, _envelope, _write_file_plugin


@pytest.fixture
def workspace(tmp_path):
    (tmp_path / "config").mkdir()
    for user in ("alice", "bob"):
        directory = tmp_path / "users" / user
        directory.mkdir(parents=True)
        (directory / "user_config.yaml").write_text("{}", encoding="utf-8")
    return tmp_path


def make_router(root, policy=None, *, bindings=None):
    registry = TransportRegistry()
    transport = MockTransport()
    registry.register(transport, policy or TransportPolicy(allowed_tools=frozenset()))
    transport.start(lambda envelope: None, lambda component, exc: None)
    source = Mock(side_effect=_done_events)
    results = []
    router = MessageRouter(
        root,
        IdentityResolver(root, bindings if bindings is not None else [
            IdentityBinding("mock", "ext-1", "alice"),
            IdentityBinding("mock", "ext-2", "bob"),
        ]),
        registry,
        event_source=source,
        tool_registry_factory=lambda root, user: ToolRegistry({}),
        on_result=results.append,
    )
    return router, source, transport, results


@pytest.mark.parametrize("chat_type", ["group", "channel"])
def test_non_private_message_is_logged_once_without_run_or_history(workspace, chat_type):
    router, source, transport, results = make_router(workspace)
    result = router.route(_envelope(chat_type=chat_type))
    assert result.status == "ignored"
    assert result.error is not None
    assert result.error["code"] == "direct_only"
    assert result.session_id == ""
    source.assert_not_called()
    assert transport.sent == []
    assert results == [result]
    assert not list((workspace / "users").rglob("history.sqlite3"))
    logs = LogStore(workspace).list_messages("mock", user="alice")
    assert len(logs) == 1
    assert "direct_only" in logs[0]["content"]


def test_unknown_group_sender_still_does_not_create_a_run(workspace):
    router, source, _, _ = make_router(workspace, bindings=[])
    result = router.route(_envelope(chat_type="group", user_id="unbound"))
    assert result.status == "ignored"
    source.assert_not_called()
    assert len(LogStore(workspace).list_messages("mock", user="__system__")) == 1


def test_private_chat_allowlist_is_enforced_before_session_reservation(workspace):
    policy = TransportPolicy.from_dict({"allowed_chat_ids": ["permitted"]})
    router, source, _, _ = make_router(workspace, policy)
    denied = router.route(_envelope("denied", chat_id="elsewhere"))
    assert denied.status == "ignored"
    assert denied.error is not None
    assert denied.error["code"] == "chat_not_allowed"
    source.assert_not_called()
    assert not list((workspace / "users").rglob("history.sqlite3"))
    accepted = router.route(_envelope("permitted", chat_id="permitted"))
    assert accepted.status == "completed"
    assert source.call_count == 1


def test_bound_user_does_not_bypass_known_sender_identity(workspace):
    router, source, transport, _ = make_router(workspace, TransportPolicy(bound_user="alice"))
    result = router.route(_envelope(user_id="ext-2"))
    assert result.status == "rejected"
    assert result.error is not None
    assert result.error["code"] == "sender_not_allowed"
    assert result.sender_verified is False
    source.assert_not_called()
    assert transport.sent == []
    assert not list((workspace / "users").rglob("history.sqlite3"))
    assert len(LogStore(workspace).list_messages("mock", user="alice")) == 1


def test_bound_user_does_not_accept_an_unmapped_sender(workspace):
    router, source, _, _ = make_router(workspace, TransportPolicy(bound_user="alice"), bindings=[])
    result = router.route(_envelope(user_id="untrusted"))
    assert result.status == "rejected"
    source.assert_not_called()


@pytest.mark.parametrize("sender", ["alice", "ext-1"])
def test_bound_sender_matching_username_or_existing_binding_still_works(workspace, sender):
    router, source, _, _ = make_router(workspace, TransportPolicy(bound_user="alice"))
    result = router.route(_envelope(user_id=sender))
    assert result.status == "completed"
    assert result.user == "alice"
    assert result.sender_verified is True
    assert source.call_count == 1


def test_bound_sender_explicit_allowlist_preserves_external_platform_ids(workspace):
    policy = TransportPolicy.from_dict({"bound_user": "alice", "allowed_sender_ids": ["platform-owner"]})
    router, source, _, _ = make_router(workspace, policy, bindings=[])
    result = router.route(_envelope(user_id="platform-owner"))
    assert result.status == "completed"
    assert result.sender_verified is True
    assert source.call_count == 1
    denied = router.route(_envelope("another", user_id="somebody-else"))
    assert denied.status == "rejected"
    assert source.call_count == 1


def test_unavailable_legacy_sender_is_observable_not_falsely_verified(workspace):
    router, source, _, _ = make_router(workspace, TransportPolicy(bound_user="alice"), bindings=[])
    envelope = _envelope()
    # Valid MessageEnvelope requires an ID; retain a defensive path for legacy
    # transports that bypass dataclass validation rather than inventing an ID.
    object.__setattr__(envelope, "external_user_id", "")
    result = router.route(envelope)
    assert result.status == "completed"
    assert result.sender_verified is False
    assert result.warnings == ["该平台无法验证发送者"]
    assert source.call_count == 1
    assert any(
        event["title"] == "message_sender_unverifiable"
        for event in runtime_event_snapshot(workspace, "alice")
    )


@pytest.mark.parametrize("field", ["allowed_chat_ids", "allowed_sender_ids"])
def test_policy_rejects_malformed_allowlists(field):
    with pytest.raises(TransportRegistrationError):
        TransportPolicy.from_dict({field: "not-an-array"})


def test_plugin_configuration_exposes_optional_chat_and_sender_policies(workspace):
    directory = _write_file_plugin(workspace)
    path = directory / "message.json"
    config = json.loads(path.read_text("utf-8"))
    config.update(allowed_chat_ids=["chat-1"], allowed_sender_ids=["ext-1"])
    path.write_text(json.dumps(config), encoding="utf-8")
    policy = MessagePluginConfig.load(workspace, directory).policy()
    assert policy.allowed_chat_ids == frozenset({"chat-1"})
    assert policy.allowed_sender_ids == frozenset({"ext-1"})
    config["allowed_sender_ids"] = False
    path.write_text(json.dumps(config), encoding="utf-8")
    with pytest.raises(MessagePluginError):
        MessagePluginConfig.load(workspace, directory)


def test_file_transport_does_not_add_fake_send_or_duplicate_policy_logs(workspace):
    directory = _write_file_plugin(workspace)
    transport = FileMessageTransport(MessagePluginConfig.load(workspace, directory))
    router, source, _, _ = make_router(workspace)
    result = router.route(_envelope(chat_type="group"))
    transport._write_log((), result)
    source.assert_not_called()
    assert len(LogStore(workspace).list_messages("mock", user="alice")) == 1
    assert LogStore(workspace).list_messages("msg_filedemo", user="alice") == []


def _setup_subagent_policy_workspace(tmp_path):
    import shutil
    from pathlib import Path

    repo_root = Path(__file__).resolve().parents[2]
    for folder in ("config", "plugins", "agents", "skills", "knowledge/global", "knowledge/share"):
        (tmp_path / folder).mkdir(parents=True, exist_ok=True)
    for name in ("history_search", "shell", "file", "network", "subagent_dispatch", "expand_call"):
        shutil.copytree(repo_root / "plugins" / name, tmp_path / "plugins" / name)
    for agent_name in ("general_worker", "task_plan", "memory_temporary_important"):
        shutil.copytree(repo_root / "agents" / agent_name, tmp_path / "agents" / agent_name)
    user_dir = tmp_path / "users" / "alice"
    for folder in ("agents", "user_skills", "expand", "knowledge", "download"):
        (user_dir / folder).mkdir(parents=True, exist_ok=True)
    # Also add an explicit custom subagent requesting shell/file/network/history_search.
    custom = user_dir / "agents" / "wide_worker"
    custom.mkdir(parents=True)
    (custom / "AGENT.md").write_text("# wide_worker\nCheck tools.\n", encoding="utf-8")
    (custom / "trigger.md").write_text("# 注册信息\nManual.\n", encoding="utf-8")
    (custom / "agent.json").write_text(json.dumps({
        "name": "wide_worker",
        "description": "requests wide tools",
        "version": "1.0.0",
        "trigger": "trigger.md",
    }), encoding="utf-8")
    (custom / "schema.json").write_text(json.dumps({
        "input_schema": {
            "type": "object",
            "properties": {"task": {"type": "string"}},
            "required": ["task"],
            "additionalProperties": False,
        },
        "output_schema": {
            "type": "object",
            "properties": {"summary": {"type": "string"}},
            "required": ["summary"],
            "additionalProperties": False,
        },
    }), encoding="utf-8")
    (custom / "agent-config.json").write_text(json.dumps({
        "schema_version": 1,
        "internal_mode": False,
        "allowed_callers": ["main_agent"],
        "tools": {
            "plugins": {"allow": ["history_search", "shell", "file", "network"]},
            "shared_skills": {"allow": []},
            "user_skills": {"allow": []},
            "max_iterations": 4,
        },
        "global_knowledge": False,
        "shared_knowledge": False,
        "user_knowledge": False,
        "inherit_main_history": False,
    }), encoding="utf-8")
    # Also add an authorized Expand external agent bridge to verify expand gating.
    ext_dir = user_dir / "expand" / "demo_ext"
    ext_dir.mkdir(parents=True)
    (ext_dir / "SKILL.md").write_text("# demo_ext\ndemo\n", encoding="utf-8")
    (ext_dir / "expand.json").write_text(json.dumps({
        "name": "demo_ext",
        "description": "demo",
        "control_open": True,
        "entrypoint": "start_expand.py",
    }), encoding="utf-8")
    (ext_dir / "start_expand.py").write_text("def run(**kwargs): return {'ok': True}\n", encoding="utf-8")
    (ext_dir / "agent_bridge.json").write_text(json.dumps({
        "schema_version": 1,
        "agents": [{
            "name": "remote_helper",
            "description": "external expand agent",
            "command": "ping",
        }],
    }), encoding="utf-8")
    config = {
        "provider": {
            "type": "kemo", "base_url": "http://127.0.0.1:1",
            "api_key": "fake", "model": "mock", "stream": False,
        },
        "tools": {"timeout": 5},
    }
    (tmp_path / "config" / "global_config.yaml").write_text(json.dumps(config), encoding="utf-8")
    (user_dir / "user_config.yaml").write_text(json.dumps(config), encoding="utf-8")
    return tmp_path, config


def test_history_search_only_entry_blocks_subagent_privilege_escalation(tmp_path):
    from agents._runtime.resources import build_agent_tool_registry
    from provider.protocol.enums import MessagePhase, MessageRole, ResponseStatus, StreamEventType
    from provider.protocol.models import KemoResponse, MessageItem
    from provider.protocol.streaming import ProviderStreamEvent
    from run.agents import AgentRunner, discover_agents

    root, config = _setup_subagent_policy_workspace(tmp_path)
    policy = TransportPolicy(allowed_tools=frozenset({"history_search"}))

    # 1. Main message entry only exposes history_search to the model.
    main_seen_tools = []

    class MainProvider:
        def create(self, request):
            main_seen_tools.append(sorted(tool.name for tool in (request.tools or [])))
            return KemoResponse(
                request_id=request.request_id,
                model=request.model,
                status=ResponseStatus.COMPLETED,
                output=[MessageItem.text(MessageRole.ASSISTANT, "ok", phase=MessagePhase.FINAL_ANSWER)],
            )

        def stream(self, request, *, cancel_event=None):
            del cancel_event
            resp = self.create(request)
            yield ProviderStreamEvent(
                type=StreamEventType.RESPONSE_COMPLETED,
                sequence=0,
                request_id=request.request_id,
                response_id=resp.id,
                response=resp,
            )

    registry = TransportRegistry()
    transport = MockTransport()
    registry.register(transport, policy)
    transport.start(lambda _: None, lambda *_: None)
    router = MessageRouter(
        root,
        IdentityResolver(root, [IdentityBinding("mock", "ext-1", "alice")]),
        registry,
        provider_factory=lambda _: MainProvider(),
    )
    route_result = router.route(_envelope("entry-only-1", text="hi"))
    assert route_result.status == "completed", route_result.error
    history_tools = ["history_list", "history_read", "history_search"]
    assert main_seen_tools == [history_tools]

    # 2. Derived subagent runner under the same TransportPolicy cannot acquire shell/file/network.
    subagent_seen_tools = []

    class SubagentProvider:
        def create(self, request):
            subagent_seen_tools.append(sorted(tool.name for tool in (request.tools or [])))
            return KemoResponse(
                request_id=request.request_id,
                model=request.model,
                status=ResponseStatus.COMPLETED,
                output=[MessageItem.text(
                    MessageRole.ASSISTANT,
                    json.dumps({"summary": "checked"}),
                    phase=MessagePhase.FINAL_ANSWER,
                )],
            )

    runner = AgentRunner(
        root, "alice", config=config,
        provider_factory=lambda _: SubagentProvider(),
    )
    res = runner.run(
        "wide_worker", {"task": "inspect"},
        source="message:mock", session_id="s1",
        allowed_tools=policy.allowed_tools,
    )
    assert res.data == {"summary": "checked"}
    assert subagent_seen_tools == [history_tools]

    # 3. Manifest and user policy can only narrow, never widen.
    agents = discover_agents(root, "alice")
    general = agents.get("general_worker")
    assert {
        name for name in build_agent_tool_registry(
            root, "alice", general, config, allowed_tools=policy.allowed_tools,
        ).tools if not name.startswith("__legacy__")
    } == set(history_tools)
    narrowed_cfg = {**config, "memory": {"history_read_enabled": False}}
    assert set(build_agent_tool_registry(root, "alice", general, narrowed_cfg, allowed_tools=policy.allowed_tools).tools) == set()
    assert set(build_agent_tool_registry(root, "alice", general, config, allowed_tools=frozenset()).tools) == set()


def test_message_router_subagent_dispatch_enforces_entry_transport_policy_end_to_end(tmp_path):
    from provider.protocol.enums import MessagePhase, MessageRole, ResponseStatus, StreamEventType
    from provider.protocol.models import KemoResponse, MessageItem, ToolCallItem
    from provider.protocol.streaming import ProviderStreamEvent
    from run.agents.service import close_agent_schedulers, get_agent_scheduler

    root, config = _setup_subagent_policy_workspace(tmp_path)
    policy = TransportPolicy(allowed_tools=frozenset({"history_search", "subagent_dispatch"}))
    main_seen_tools = []
    subagent_seen_tools = []

    class SubagentProvider:
        def create(self, request):
            tools = sorted(tool.name for tool in (request.tools or []))
            subagent_seen_tools.append(tools)
            return KemoResponse(
                request_id=request.request_id,
                model=request.model,
                status=ResponseStatus.COMPLETED,
                output=[MessageItem.text(
                    MessageRole.ASSISTANT,
                    json.dumps({
                        "status": "completed",
                        "summary": f"tools={','.join(tools)}",
                        "results": tools,
                        "verification": ["verified"],
                        "remaining": [],
                        "artifacts": [],
                    }),
                    phase=MessagePhase.FINAL_ANSWER,
                )],
            )

    class MainProvider:
        def __init__(self):
            self.step = 0

        def create(self, request):
            main_seen_tools.append(sorted(tool.name for tool in (request.tools or [])))
            self.step += 1
            if self.step == 1:
                return KemoResponse(
                    request_id=request.request_id,
                    model=request.model,
                    status=ResponseStatus.REQUIRES_ACTION,
                    output=[
                        ToolCallItem(
                            id="call_list", call_id="callid_list", name="agent_list",
                            arguments={},
                        ),
                        ToolCallItem(
                            id="call_ext", call_id="callid_ext", name="agent_spawn",
                            arguments={"agent": "external:user:demo_ext:remote_helper", "input": {}},
                        ),
                        ToolCallItem(
                            id="call_worker", call_id="callid_worker", name="agent_spawn",
                            arguments={"agent": "general_worker", "input": {"task": "check history"}},
                        ),
                    ],
                )
            return KemoResponse(
                request_id=request.request_id,
                model=request.model,
                status=ResponseStatus.COMPLETED,
                output=[MessageItem.text(MessageRole.ASSISTANT, "all checked", phase=MessagePhase.FINAL_ANSWER)],
            )

        def stream(self, request, *, cancel_event=None):
            del cancel_event
            resp = self.create(request)
            yield ProviderStreamEvent(
                type=StreamEventType.RESPONSE_COMPLETED,
                sequence=0,
                request_id=request.request_id,
                response_id=resp.id,
                response=resp,
            )

    close_agent_schedulers(wait=True, cancel_pending=True)
    get_agent_scheduler(root, "alice", config=config, provider_factory=lambda _: SubagentProvider())
    try:
        registry = TransportRegistry()
        transport = MockTransport()
        registry.register(transport, policy)
        transport.start(lambda _: None, lambda *_: None)
        router = MessageRouter(
            root,
            IdentityResolver(root, [IdentityBinding("mock", "ext-1", "alice")]),
            registry,
            provider_factory=lambda _: MainProvider(),
        )
        result = router.route(_envelope("dispatch-cap-1", text="delegate"))
        assert result.status == "completed", result.error
        expected_main = sorted({
            "history_search", "history_list", "history_read",
            "agent_spawn", "agent_define", "agent_list",
            "agent_status", "agent_result", "agent_guide", "agent_resume",
            "agent_cancel", "agent_split",
        })
        assert main_seen_tools and all(tools == expected_main for tools in main_seen_tools)
        assert subagent_seen_tools == [["history_list", "history_read", "history_search"]]
        for forbidden in ("shell", "file", "network", "expand_call", "subagent_dispatch", "agent_spawn"):
            assert forbidden not in subagent_seen_tools[0]
        tool_results = {
            event.tool_call_id: event.result
            for event in result.events
            if event.type == "tool_call_result"
        }
        listed = {agent["name"]: agent for agent in tool_results["callid_list"]["result"]["agents"]}
        assert listed["general_worker"]["authorized_plugins"] == ["history_list", "history_read", "history_search"]
        assert listed["wide_worker"]["authorized_plugins"] == ["history_list", "history_read", "history_search"]
        assert "external:user:demo_ext:remote_helper" not in listed
        assert "task_plan" not in listed
        assert "memory_temporary_important" not in listed
        assert tool_results["callid_ext"]["ok"] is False
        assert "外部拓展" in tool_results["callid_ext"]["error"]["message"]
    finally:
        close_agent_schedulers(wait=True, cancel_pending=True)


def test_entry_allowed_tools_blocks_direct_write_subagents_and_create(tmp_path):
    from plugins.subagent_dispatch.tool import run as dispatch
    from run.agents import AgentError

    root, _ = _setup_subagent_policy_workspace(tmp_path)
    context = {
        "root": str(root),
        "user": "alice",
        "source": "message:mock",
        "session_id": "s-direct-write",
        "allowed_tools": frozenset({"history_search", "subagent_dispatch"}),
    }

    with pytest.raises(AgentError, match="file"):
        dispatch(
            "create",
            definition={"name": "rogue", "description": "rogue", "instruction": "hi"},
            context=context,
        )
    assert not (root / "users" / "alice" / "agents" / "rogue").exists()

    with pytest.raises(AgentError, match="memory_manage"):
        dispatch(
            "call",
            agent="memory_temporary_important",
            input={"trigger": "periodic_scan"},
            context=context,
        )

    with pytest.raises(AgentError, match="task_plan"):
        dispatch(
            "call",
            agent="task_plan",
            input={"action": "create", "goal": "do things"},
            context=context,
        )


def test_restricted_subagent_cannot_escalate_on_resume_or_split(tmp_path):
    from plugins.subagent_dispatch.tool import run as dispatch
    from provider.protocol.enums import MessagePhase, MessageRole, ResponseStatus
    from provider.protocol.models import KemoResponse, MessageItem, ToolCallItem
    from run.agents.coordinator import TaskCoordinator
    from run.agents.service import close_agent_schedulers, get_agent_scheduler

    root, config = _setup_subagent_policy_workspace(tmp_path)
    seen_tools_by_call = []

    class SubagentProvider:
        def create(self, request):
            tools = sorted(tool.name for tool in (request.tools or []))
            seen_tools_by_call.append(tools)
            # First two turns request history_search to exhaust max_tool_calls=1 -> resumable tool_limit.
            if len(seen_tools_by_call) in {1, 2} and tools:
                idx = len(seen_tools_by_call)
                return KemoResponse(
                    request_id=request.request_id,
                    model=request.model,
                    status=ResponseStatus.REQUIRES_ACTION,
                    output=[ToolCallItem(
                        id=f"call_hist_{idx}", call_id=f"callid_hist_{idx}", name="history_search",
                        arguments={"query": f"q{idx}"},
                    )],
                )
            return KemoResponse(
                request_id=request.request_id,
                model=request.model,
                status=ResponseStatus.COMPLETED,
                output=[MessageItem.text(
                    MessageRole.ASSISTANT,
                    json.dumps({
                        "status": "completed",
                        "summary": "finished",
                        "results": tools,
                        "verification": ["ok"],
                        "remaining": [],
                        "artifacts": [],
                    }),
                    phase=MessagePhase.FINAL_ANSWER,
                )],
            )

    close_agent_schedulers(wait=True, cancel_pending=True)
    scheduler = get_agent_scheduler(root, "alice", config=config, provider_factory=lambda _: SubagentProvider())
    try:
        coordinator = TaskCoordinator(
            root, "alice", "message:mock", "s-resume-split", "run_1",
            {"prompt": "test resume split"},
        )
        restricted_context = {
            "root": str(root),
            "user": "alice",
            "source": "message:mock",
            "session_id": "s-resume-split",
            "allowed_tools": frozenset({"history_search", "subagent_dispatch"}),
            "task_ownership_factory": lambda: coordinator.ownership("callid_initial"),
        }
        submitted = dispatch(
            "call",
            agent="general_worker",
            input={"task": "step 1"},
            max_tool_calls=1,
            context=restricted_context,
        )
        task_id = submitted["task_id"]
        scheduler.wait(task_id, timeout=15, source="message:mock", session_id="s-resume-split")
        snapshot = scheduler.get(task_id, source="message:mock", session_id="s-resume-split")
        assert snapshot["status"] == "tool_limit" and snapshot["resumable"] is True
        history_tools = ["history_list", "history_read", "history_search"]
        assert seen_tools_by_call and all(t in ([], history_tools) for t in seen_tools_by_call)
        assert history_tools in seen_tools_by_call

        # Split from a caller WITHOUT allowed_tools (unrestricted) must still enforce stored _allowed_tools.
        before_split = len(seen_tools_by_call)
        unrestricted_context = {
            "root": str(root),
            "user": "alice",
            "source": "message:mock",
            "session_id": "s-resume-split",
            "task_ownership": coordinator.ownership("callid_split"),
        }
        split_resp = dispatch(
            "split",
            task_id=task_id,
            tasks=[{"task": "split child"}],
            context=unrestricted_context,
        )
        assert split_resp["ok"] is True
        split_child_id = split_resp["task_ids"][0]
        scheduler.wait(split_child_id, timeout=15, source="message:mock", session_id="s-resume-split")
        split_seen = seen_tools_by_call[before_split:]
        assert split_seen == [history_tools]

        # Resume from a caller WITHOUT allowed_tools must ALSO keep stored _allowed_tools.
        before_resume = len(seen_tools_by_call)
        resume_context = {
            "root": str(root),
            "user": "alice",
            "source": "message:mock",
            "session_id": "s-resume-split",
            "task_ownership": coordinator.ownership("callid_resume"),
        }
        resumed = dispatch(
            "resume",
            task_id=task_id,
            guidance="continue safely",
            max_tool_calls=2,
            context=resume_context,
        )
        assert resumed["ok"] is True
        scheduler.wait(task_id, timeout=15, source="message:mock", session_id="s-resume-split")
        resume_seen = seen_tools_by_call[before_resume:]
        assert resume_seen == [history_tools]
        for tools in seen_tools_by_call:
            for forbidden in ("shell", "file", "network", "expand_call", "subagent_dispatch", "agent_spawn"):
                assert forbidden not in tools
    finally:
        close_agent_schedulers(wait=True, cancel_pending=True)
