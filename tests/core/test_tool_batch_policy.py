"""Batch admission, side-effect order, and receipts without a live model or user data."""
import threading
from unittest.mock import MagicMock

import pytest

from provider.protocol.models import ToolCallItem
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
