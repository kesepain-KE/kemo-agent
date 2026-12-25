"""Batch admission, side-effect order, and receipts without a live model or user data."""
import threading
from unittest.mock import MagicMock

import pytest

from provider.protocol.models import Item, ToolCallItem
from provider.retry import RetryCancelled
from run.conversation.main_orchestration import _Conversation


def item(key, name, action, **kwargs):
    return ToolCallItem(id="call_" + key, call_id="callid_" + key, name=name,
                        arguments={"action": action, **kwargs})


@pytest.fixture
def turn(tmp_path):
    host = MagicMock()
    host.root, host.user = tmp_path, "alice"
    host.cancel_event = threading.Event()
    host.time_plan_calls, host.ready_time_writes = {}, set()
    host.tool_settings, host.config, host.request = {}, {}, {}
    host.package_tools = {}
    host.descriptors = []
    host.async_execution_ids, host.batch_dispatch_times = set(), {}
    host.dispatched, host.call_iterations, host.live_signatures = 0, {}, {}
    host.failures.is_unavailable.return_value = False
    host.seen.check.return_value = None
    host.tool_runtime.start.side_effect = lambda call, *args, **kwargs: "exec-" + call.call_id
    return host


def run(turn, calls):
    return _Conversation.dispatch_tool_batch(turn, calls, iteration=4, retry_recovery=False, todo_request=turn.todo_request)


def receipt(turn, code, call_id):
    record = turn.tool_runtime.record
    record.assert_called_once()
    call, body = record.call_args.args
    assert call.call_id == "callid_" + call_id
    assert body["ok"] is False and body["execution"] == {"executed": False}
    assert body["error"]["code"] == code
    expected = "duplicate_blocked" if code == "duplicate_blocked" else "not_executed"
    assert record.call_args.kwargs["status"] == expected


@pytest.mark.parametrize("first, second, rejected", [
    ("create", "apply", "b"), ("apply", "create", "b"), ("create", "create", "b"),
    ("apply", "apply", "b"), ("end", "apply", "a"), ("apply", "end", "b"),
])
def test_todo_rejections_precede_dedup_and_leave_one_execution(turn, first, second, rejected):
    calls = [item("a", "todo", first), item("b", "todo", second)]
    assert run(turn, calls) is False
    receipt(turn, "todo_batch_limit", rejected)
    accepted = "b" if rejected == "a" else "a"
    assert turn.call_iterations == {"callid_" + accepted: 4} and turn.dispatched == 1
    turn.tool_runtime.handoff.assert_called_once_with(["exec-callid_" + accepted])


@pytest.mark.parametrize("draft, write", [("create", "create"), ("edit", "update")])
@pytest.mark.parametrize("reverse", [True, False])
def test_current_batch_draft_blocks_writes_in_both_orders(turn, draft, write, reverse):
    calls = [item("plan", "subagent_dispatch", "call", agent="time_plan", input={"action": draft}),
             item("write", "task_time", write)]
    turn.ready_time_writes.add(write)
    run(turn, calls[::-1] if reverse else calls)
    receipt(turn, "time_plan_required", "write")
    assert turn.time_plan_calls == {write: "callid_plan"} and not turn.ready_time_writes
    assert turn.dispatched == 1 and turn.call_iterations == {"callid_plan": 4}


def test_existing_draft_waits_for_delivery(turn):
    turn.time_plan_calls["update"] = "callid_plan"
    run(turn, [item("waiting", "task_time", "update")])
    receipt(turn, "time_plan_required", "waiting")
    assert turn.dispatched == 0
    turn.ready_time_writes.add("update")
    run(turn, [item("ready", "task_time", "update")])
    assert turn.dispatched == 1 and turn.call_iterations == {"callid_ready": 4}


def test_duplicate_does_not_execute_twice(turn):
    run(turn, [item("a", "file", "write"), item("b", "file", "write")])
    receipt(turn, "duplicate_blocked", "b")
    assert turn.dispatched == 1 and turn.call_iterations == {"callid_a": 4, "callid_b": 4}
    turn.tool_runtime.handoff.assert_called_once_with(["exec-callid_a"])


def test_revoked_package_is_rejected_after_dedup_and_before_start(turn, monkeypatch):
    from store.runtime import references

    turn.package_tools[turn.registry.get.return_value.directory] = "component"
    monkeypatch.setattr(references, "tool_still_allowed", lambda *a: False)
    run(turn, [item("revoked", "file", "write")])
    receipt(turn, "capability_tool_unavailable", "revoked")
    turn.seen.check.assert_called_once()
    turn.tool_runtime.start.assert_not_called()
    assert turn.dispatched == 0


def test_stop_precedes_even_invalid_batch(turn):
    turn.cancel_event.set()
    with pytest.raises(RetryCancelled):
        run(turn, [item("end", "todo", "end"), item("write", "file", "write")])
    turn.tool_runtime.record.assert_not_called()
    turn.tool_runtime.start.assert_not_called()
    assert not turn.call_iterations


def test_single_todo_end_and_unrelated_write_are_allowed(turn):
    run(turn, [item("end", "todo", "end")])
    turn.time_plan_calls["create"] = "callid_plan"
    run(turn, [item("edit", "task_time", "update")])
    assert turn.dispatched == 2
    assert turn.call_iterations == {"callid_end": 4, "callid_edit": 4}
    turn.tool_runtime.record.assert_not_called()


def _make_orchestration_root(tmp_path, *, repairs: int = 2):
    import json
    import shutil
    from pathlib import Path

    repo = Path(__file__).resolve().parents[2]
    for folder in ("config", "plugins", "agents", "skills", "knowledge/global", "knowledge/share"):
        (tmp_path / folder).mkdir(parents=True, exist_ok=True)
    for name in ("file", "get_current_time", "history_search", "shell", "todo"):
        shutil.copytree(repo / "plugins" / name, tmp_path / "plugins" / name)
    (tmp_path / "users" / "alice").mkdir(parents=True)
    cfg = {
        "provider": {
            "type": "kemo", "base_url": "http://127.0.0.1:1",
            "api_key": "fake", "model": "mock", "stream": False,
        },
        "tools": {"timeout": 5, "invalid_tool_arguments_retries": repairs},
    }
    (tmp_path / "config" / "global_config.yaml").write_text(json.dumps(cfg), encoding="utf-8")
    (tmp_path / "users" / "alice" / "user_config.yaml").write_text(json.dumps(cfg), encoding="utf-8")
    return tmp_path


def test_independent_read_only_batch_admits_valid_call_and_repairs_only_invalid_call(tmp_path):
    from provider.protocol.enums import MessagePhase, MessageRole, ResponseStatus
    from provider.protocol.models import KemoResponse, MessageItem
    from run.engine import iter_request_events

    root = _make_orchestration_root(tmp_path)
    sample = root / "sample.txt"
    sample.write_text("alpha\nbeta\n", encoding="utf-8")
    requests = []

    class Provider:
        def create(self, request):
            requests.append(request)
            if len(requests) == 1:
                return KemoResponse(
                    request_id=request.request_id,
                    model=request.model,
                    status=ResponseStatus.REQUIRES_ACTION,
                    output=[
                        ToolCallItem(
                            id="call_valid_read", call_id="callid_valid_read", name="file",
                            arguments={"action": "read", "path": str(sample)},
                        ),
                        ToolCallItem(
                            id="call_bad_read", call_id="callid_bad_read", name="file",
                            arguments={"action": "read_range", "path": str(sample), "max_lines": "bad"},
                        ),
                    ],
                )
            if len(requests) == 2:
                return KemoResponse(
                    request_id=request.request_id,
                    model=request.model,
                    status=ResponseStatus.REQUIRES_ACTION,
                    output=[
                        ToolCallItem(
                            id="call_fixed_read", call_id="callid_fixed_read", name="file",
                            arguments={"action": "read_range", "path": str(sample), "max_lines": 1},
                        ),
                    ],
                )
            return KemoResponse(
                request_id=request.request_id,
                model=request.model,
                status=ResponseStatus.COMPLETED,
                output=[MessageItem.text(MessageRole.ASSISTANT, "done", phase=MessagePhase.FINAL_ANSWER)],
            )

    events = list(iter_request_events(
        {"user": "alice", "source": "cli", "session_id": "indep-batch-1", "prompt": "read"},
        root=root,
        provider_factory=lambda _: Provider(),
    ))
    assert events[-1].type == "done" and events[-1].metadata["status"] == "completed", events[-1].to_dict()
    assert events[-1].metadata["tool_argument_retries"] == 1
    assert len(requests) == 3

    # Turn 2 must receive the executed valid read result AND the targeted invalid receipt.
    turn2_outputs = [
        item.model_dump_json()
        for item in requests[1].input
        if getattr(item, "type", None) == "tool_result"
    ]
    assert any("alpha" in text for text in turn2_outputs)
    assert any("invalid_tool_arguments" in text for text in turn2_outputs)
    assert not any("invalid_tool_batch" in text for text in turn2_outputs)
    assert "provider_tool_argument_repair" in requests[1].system_prompt
    assert "同批其他合法独立调用已执行" in requests[1].system_prompt
    # Valid read was executed once and not replayed.
    started_ids = [e.tool_call_id for e in events if e.type == "tool_call_start"]
    assert started_ids == ["callid_valid_read", "callid_fixed_read"]


def test_independent_pure_read_batch_admits_valid_call_even_when_sibling_has_parse_error(tmp_path):
    from provider.protocol.enums import MessagePhase, MessageRole, ResponseStatus
    from provider.protocol.models import KemoResponse, MessageItem
    from run.engine import iter_request_events

    root = _make_orchestration_root(tmp_path)
    requests = []

    class Provider:
        def create(self, request):
            requests.append(request)
            if len(requests) == 1:
                return KemoResponse(
                    request_id=request.request_id,
                    model=request.model,
                    status=ResponseStatus.REQUIRES_ACTION,
                    output=[
                        ToolCallItem(
                            id="call_time", call_id="callid_time", name="get_current_time",
                            arguments={},
                        ),
                        ToolCallItem(
                            id="call_hist_bad", call_id="callid_hist_bad", name="history_search",
                            arguments={},
                            arguments_raw='{"query":"unterminated',
                            parse_error={"kind": "invalid_json", "message": "Unterminated"},
                        ),
                    ],
                )
            return KemoResponse(
                request_id=request.request_id,
                model=request.model,
                status=ResponseStatus.COMPLETED,
                output=[MessageItem.text(MessageRole.ASSISTANT, "answered", phase=MessagePhase.FINAL_ANSWER)],
            )

    events = list(iter_request_events(
        {"user": "alice", "source": "cli", "session_id": "indep-parse-err", "prompt": "check time"},
        root=root,
        provider_factory=lambda _: Provider(),
    ))
    assert events[-1].type == "done" and events[-1].metadata["status"] == "completed", events[-1].to_dict()
    assert [e.tool_call_id for e in events if e.type == "tool_call_start"] == ["callid_time"]
    turn2_results = {
        item.name: item.model_dump_json()
        for item in requests[1].input
        if getattr(item, "type", None) == "tool_result"
    }
    assert "get_current_time" in turn2_results and "invalid_tool" not in turn2_results["get_current_time"]
    assert "invalid_tool_arguments" in turn2_results["history_search"]


@pytest.mark.parametrize("case", [
    "write_with_bad_read",
    "read_with_bad_write",
    "read_with_unparsed_file",
    "read_with_bad_shell",
    "read_with_unknown_tool",
])
def test_coupled_or_side_effect_batch_keeps_whole_batch_rejection(tmp_path, case):
    from provider.protocol.enums import MessagePhase, MessageRole, ResponseStatus
    from provider.protocol.models import KemoResponse, MessageItem
    from run.engine import iter_request_events

    root = _make_orchestration_root(tmp_path)
    existing = root / "existing.txt"
    existing.write_text("safe\n", encoding="utf-8")
    written = root / "must_not_exist.txt"

    batch: list[Item]
    if case == "write_with_bad_read":
        batch = [
            ToolCallItem(id="call_1", call_id="callid_1", name="file",
                         arguments={"action": "write", "path": str(written), "content": "nope"}),
            ToolCallItem(id="call_2", call_id="callid_2", name="file",
                         arguments={"action": "read_range", "path": str(existing), "max_lines": "bad"}),
        ]
    elif case == "read_with_bad_write":
        batch = [
            ToolCallItem(id="call_1", call_id="callid_1", name="file",
                         arguments={"action": "read", "path": str(existing)}),
            ToolCallItem(id="call_2", call_id="callid_2", name="file",
                         arguments={"action": "write", "path": str(written), "extra_bad": True}),
        ]
    elif case == "read_with_unparsed_file":
        batch = [
            ToolCallItem(id="call_1", call_id="callid_1", name="file",
                         arguments={"action": "read", "path": str(existing)}),
            ToolCallItem(id="call_2", call_id="callid_2", name="file",
                         arguments={}, arguments_raw='{"action":"delete',
                         parse_error={"kind": "invalid_json", "message": "broken"}),
        ]
    elif case == "read_with_bad_shell":
        batch = [
            ToolCallItem(id="call_1", call_id="callid_1", name="file",
                         arguments={"action": "read", "path": str(existing)}),
            ToolCallItem(id="call_2", call_id="callid_2", name="shell",
                         arguments={"action": "run", "command": "echo hi", "timeout": "bad"}),
        ]
    else:
        batch = [
            ToolCallItem(id="call_1", call_id="callid_1", name="get_current_time", arguments={}),
            ToolCallItem(id="call_2", call_id="callid_2", name="unauthorized_tool", arguments={"x": 1}),
        ]

    requests = []

    class Provider:
        def create(self, request):
            requests.append(request)
            if len(requests) == 1:
                return KemoResponse(
                    request_id=request.request_id,
                    model=request.model,
                    status=ResponseStatus.REQUIRES_ACTION,
                    output=batch,
                )
            return KemoResponse(
                request_id=request.request_id,
                model=request.model,
                status=ResponseStatus.COMPLETED,
                output=[MessageItem.text(MessageRole.ASSISTANT, "aborted safely", phase=MessagePhase.FINAL_ANSWER)],
            )

    events = list(iter_request_events(
        {"user": "alice", "source": "cli", "session_id": f"coupled-{case}", "prompt": "go"},
        root=root,
        provider_factory=lambda _: Provider(),
    ))
    assert events[-1].type == "done" and events[-1].metadata["status"] == "completed", events[-1].to_dict()
    assert not written.exists()
    assert [e for e in events if e.type == "tool_call_start"] == []
    turn2_outputs = [
        item.model_dump_json()
        for item in requests[1].input
        if getattr(item, "type", None) == "tool_result"
    ]
    assert len(turn2_outputs) == 2
    assert all("invalid_tool_batch" in text for text in turn2_outputs)


def test_native_fidelity_partial_admission_preserves_prefix_and_executes_valid_read(tmp_path):
    import json
    import shutil
    from pathlib import Path
    from unittest.mock import patch

    from run.engine import iter_request_events
    from tests.core.test_automatic_chat_runtime import workspace
    from tests.provider.test_chat_profiles import response as chat_response

    cfg = workspace(tmp_path, "deepseek-flash", stream=False)
    cfg["provider"]["kemo_context_fidelity"] = True
    cfg.setdefault("todo", {})["enabled"] = False
    cfg["tools"] = {"timeout": 5, "invalid_tool_arguments_retries": 2}
    repo = Path(__file__).resolve().parents[2]
    shutil.copytree(repo / "plugins" / "file", tmp_path / "plugins" / "file")
    for path in (tmp_path / "config/global_config.yaml", tmp_path / "users/alice/user_config.yaml"):
        path.write_text(json.dumps(cfg), encoding="utf-8")

    sample = tmp_path / "native_sample.txt"
    sample.write_text("alpha\nbeta\n", encoding="utf-8")
    observed = []

    def endpoint(req, **_):
        upstream = json.loads(req.data)
        observed.append(upstream)
        turn = len(observed)
        if turn == 1:
            return chat_response({
                "reasoning_content": "NATIVE_THOUGHT_1",
                "tool_calls": [
                    {
                        "index": 0, "id": "call_NATIVE_OK", "type": "function",
                        "function": {"name": "file", "arguments": json.dumps({"action": "read", "path": str(sample)})},
                    },
                    {
                        "index": 1, "id": "call_NATIVE_BAD", "type": "function",
                        "function": {
                            "name": "file",
                            "arguments": json.dumps({"action": "read_range", "path": str(sample), "max_lines": "bad"}),
                        },
                    },
                ],
            }, stream=False, tool=True)
        if turn == 2:
            # Fixed system prompt must not change under native replay.
            assert upstream["messages"][0] == observed[0]["messages"][0]
            tool_msgs = {m["tool_call_id"]: m["content"] for m in upstream["messages"] if m["role"] == "tool"}
            assert "alpha" in tool_msgs["call_NATIVE_OK"]
            assert "invalid_tool_arguments" in tool_msgs["call_NATIVE_BAD"]
            assert "file.arguments.max_lines" in tool_msgs["call_NATIVE_BAD"]
            return chat_response({
                "reasoning_content": "NATIVE_THOUGHT_2",
                "tool_calls": [
                    {
                        "index": 0, "id": "call_NATIVE_FIX", "type": "function",
                        "function": {
                            "name": "file",
                            "arguments": json.dumps({"action": "read_range", "path": str(sample), "max_lines": 1}),
                        },
                    },
                ],
            }, stream=False, tool=True)
        return chat_response({"content": "NATIVE_DONE"}, stream=False)

    with patch("urllib.request.urlopen", side_effect=endpoint):
        events = list(iter_request_events(
            {"user": "alice", "source": "web", "session_id": "cf-partial", "prompt": "read sample"},
            root=tmp_path,
        ))
    assert events[-1].type == "done" and events[-1].metadata["status"] == "completed", events[-1].to_dict()
    assert events[-1].metadata["tool_argument_retries"] == 1
    assert len(observed) == 3
    for previous, next_request in zip(observed, observed[1:]):
        assert next_request["messages"][0] == previous["messages"][0]
        assert next_request["tools"] == previous["tools"]
    started = [e for e in events if e.type == "tool_call_start"]
    assert len(started) == 2


def test_partial_admission_preserves_order_checks_cancel_and_excludes_wait(tmp_path):
    import shutil
    from pathlib import Path

    from provider.protocol.enums import MessagePhase, MessageRole, ResponseStatus
    from provider.protocol.models import KemoResponse, MessageItem
    from run.cards import CardStore
    from run.conversation.batch_policy import batch_can_admit_independently
    from run.engine import iter_request_events
    from run.tools import discover_tools

    root = _make_orchestration_root(tmp_path)
    repo = Path(__file__).resolve().parents[2]
    shutil.copytree(repo / "plugins" / "wait_for_condition", root / "plugins" / "wait_for_condition")

    # 1. wait_for_condition is excluded from automatic partial admission.
    tools = discover_tools(root, "alice").tools
    assert not batch_can_admit_independently([
        ToolCallItem(id="call_w", call_id="callid_w", name="wait_for_condition", arguments={"kind": "path", "target": "x"}),
        ToolCallItem(id="call_b", call_id="callid_b", name="file", arguments={"action": "read", "path": "x", "max_lines": "bad"}),
    ], tools)

    # 2. [valid_1, invalid_2, valid_3] preserves exact card sequence order.
    sample = root / "ordered.txt"
    sample.write_text("one\ntwo\n", encoding="utf-8")
    step = 0

    class Provider:
        def create(self, request):
            nonlocal step
            step += 1
            if step == 1:
                return KemoResponse(
                    request_id=request.request_id,
                    model=request.model,
                    status=ResponseStatus.REQUIRES_ACTION,
                    output=[
                        ToolCallItem(id="call_1", call_id="callid_1", name="file",
                                     arguments={"action": "exists", "path": str(sample)}),
                        ToolCallItem(id="call_2", call_id="callid_2", name="file",
                                     arguments={"action": "read_range", "path": str(sample), "max_lines": "bad"}),
                        ToolCallItem(id="call_3", call_id="callid_3", name="get_current_time", arguments={}),
                    ],
                )
            return KemoResponse(
                request_id=request.request_id,
                model=request.model,
                status=ResponseStatus.COMPLETED,
                output=[MessageItem.text(MessageRole.ASSISTANT, "ordered ok", phase=MessagePhase.FINAL_ANSWER)],
            )

    events = list(iter_request_events(
        {"user": "alice", "source": "cli", "session_id": "ordered-partial", "prompt": "order"},
        root=root,
        provider_factory=lambda _: Provider(),
    ))
    assert events[-1].type == "done" and events[-1].metadata["status"] == "completed", events[-1].to_dict()
    cards = CardStore(root, "alice").snapshot("cli", "ordered-partial").cards
    call_order = [card.tool_call_id for card in cards if card.raw_kind == "tool_call"]
    assert call_order == ["callid_1", "callid_2", "callid_3"]

    # 3. Cancelled dispatch does not record invalid cards.
    host = MagicMock()
    host.root, host.user = root, "alice"
    host.cancel_event = threading.Event()
    host.cancel_event.set()
    host.time_plan_calls, host.ready_time_writes = {}, set()
    host.tool_settings, host.config, host.request = {}, {}, {}
    host.package_tools = {}
    with pytest.raises(RetryCancelled):
        _Conversation.dispatch_tool_batch(
            host,
            [ToolCallItem(id="call_c", call_id="callid_c", name="file", arguments={"action": "read", "path": "x"})],
            iteration=1,
            retry_recovery=False,
            todo_request=None,
            invalid_receipts={"callid_c": {"ok": False, "execution": {"executed": False}, "error": {"code": "invalid_tool_arguments"}}},
        )
    host.tool_runtime.record.assert_not_called()
