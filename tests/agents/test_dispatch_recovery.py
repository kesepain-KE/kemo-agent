"""Control-field recovery: use real tool contracts and offline providers."""
import json
from pathlib import Path
import shutil
import threading

import pytest

from provider.protocol.enums import IncompleteReason, ResponseStatus
from provider.protocol.models import IncompleteDetails, KemoResponse, MessageItem
from run.agents import AgentCancelledError, AgentRunner, AgentScheduler, TaskLedger
from run.engine import iter_request_events
from run.tools import discover_tools, validate_tool_call_batch
from tests.agents.test_general_worker import OUTPUT, workspace  # noqa: F401
from tests.agents.test_parallel_scheduler import scheduler_for
from tests.agents.test_subagent_continuation import Provider, start
from tests.cards.test_runtime import call

ROOT = Path(__file__).resolve().parents[2]


def test_dispatch_query_coercion_preserves_native_and_rejects_mismatched_raw():
    name = "subagent_dispatch"
    schemas = {name: discover_tools(ROOT, "alice").get(name).input_schema}
    def check(value: object, *, native: bool = False, action: str = "status", wait: object = True, mismatch: bool = False):
        item = call(name, action=action, task_id="0012", wait=wait, timeout=value)
        item.arguments_raw = json.dumps({} if mismatch else item.arguments)
        error = validate_tool_call_batch([item], schemas, native_replay=native)
        return item, error
    item, error = check("60", wait="true")
    assert not error and item.arguments["timeout"] == 60 and item.arguments["wait"] is True
    assert item.arguments_raw is not None
    assert json.loads(item.arguments_raw)["timeout"] == "60" and item.arguments["task_id"] == "0012"
    assert not check(None)[1] and not check(30)[1]
    assert check("60", native=True)[1] and check("60", mismatch=True)[1]
    assert check("60", action="call")[1]
    for value in (False, "0", "60秒", "01", "61", "1.2", "6e1", " 60", "null"):
        assert check(value)[1]
    page = call("read", limit="20", offset="0", page="0.5", text="0012")
    assert not validate_tool_call_batch([page], {"read": {"properties": {
        "limit": {"type": "integer"}, "offset": {"type": ["integer", "null"]},
        "page": {"type": "number"}, "text": {"type": "string"}}}})
    assert page.arguments == {"limit": 20, "offset": 0, "page": .5, "text": "0012"}


def test_parent_cleanup_does_not_claim_user_stopped_child():
    entered = threading.Event()
    def work(name, data, cancel):
        entered.set()
        assert cancel.wait(5)
    scheduler = scheduler_for(work, limit=1)
    try:
        first = scheduler.submit("worker", {}, allow_sync=True)
        assert entered.wait(3)
        second = scheduler.submit("worker", {}, allow_sync=True)
        assert scheduler.cancel(second, parent_status="failed")
        assert scheduler.cancel(first, parent_status="failed")
        for task_id in (first, second):
            with pytest.raises(AgentCancelledError, match="主任务|取消"):
                scheduler.wait(task_id, 3)
            detail = scheduler.get(task_id)["error"]
            assert detail["parent_status"] == "failed" and not detail.get("user_cancel_requested")
    finally:
        scheduler.close(wait=True, cancel_pending=True)


def test_managed_worker_recovers_complete_array_without_reexecution(workspace):
    root, config = workspace
    items = [{"index": n, "status": "checked"} for n in range(12)]
    child = Provider([[MessageItem.text("assistant", json.dumps(items), phase="final_answer")]])
    scheduler, _, _, task = start(root, config, child, legacy=False, timeout=10)
    try:
        result = scheduler.wait(task, 10, source="web", session_id="scope")
        assert result.data == {"items": items} and len(child.requests) == 1
    finally:
        scheduler.close(wait=True, cancel_pending=True)


@pytest.mark.parametrize("through_gateway", (True, False))
def test_invalid_status_waits_for_real_child_instead_of_cancelling(workspace, monkeypatch, through_gateway):
    from run.conversation.main_orchestration import _Conversation
    root, config = workspace
    folder = root / "plugins/subagent_dispatch"
    folder.mkdir()
    for file in ("plugin.yaml", "SKILL.md"):
        shutil.copyfile(ROOT / "plugins/subagent_dispatch" / file, folder / file)
    (folder / "tool.py").write_text("from plugins.subagent_dispatch.tool import run", "utf-8")
    release = threading.Event()
    waiting = threading.Event()
    def child_response(request):
        assert release.wait(12)
        return OUTPUT
    child = Provider([child_response])
    scheduler = AgentScheduler.from_runner(AgentRunner(root, "alice", config=config, provider_factory=lambda _: child))
    for path in ("plugins.subagent_dispatch.tool.get_agent_scheduler", "run.agents.get_agent_scheduler"):
        monkeypatch.setattr(path, lambda *a, **kw: scheduler)
    original = _Conversation.wait_or_finish
    def observe_wait(self, *args, **kwargs):
        if self.status_wait:
            waiting.set()
            release.set()
        yield from original(self, *args, **kwargs)
    monkeypatch.setattr(_Conversation, "wait_or_finish", observe_wait)
    class Main:
        queries = 0
        def create(self, request):
            wire = request.model_dump_json()
            tasks, _ = TaskLedger(root, "alice").records("web", "scope", parent=None)
            worker = next((t for t in tasks if t["agent"] == "general_worker"), None)
            if worker is None:
                return KemoResponse(request_id=request.request_id, model=request.model, status=ResponseStatus.REQUIRES_ACTION,
                    output=[call("subagent_dispatch", action="call", agent="general_worker",
                                 input={"task": "work"}, wait=True)])
            if worker["status"] == "completed":
                assert "processed" in wire
                return KemoResponse(request_id=request.request_id, model=request.model, status=ResponseStatus.COMPLETED,
                    output=[MessageItem.text("assistant", "done", phase="final_answer")])
            self.queries += 1
            assert self.queries == 1
            if through_gateway:
                return KemoResponse(request_id=request.request_id, model=request.model, status=ResponseStatus.INCOMPLETE,
                    output=[], incomplete_details=IncompleteDetails(
                        reason=IncompleteReason.INVALID_TOOL_ARGUMENTS,
                        details={
                            "subagent_status_only": True,
                            "invalid_tool_calls": [{
                                "name": "subagent_dispatch",
                                "validation_error": {"errors": [{"kind": "type", "path": "arguments.timeout"}]},
                            }],
                        }))
            return KemoResponse(request_id=request.request_id, model=request.model, status=ResponseStatus.REQUIRES_ACTION,
                output=[call("subagent_dispatch", "callid_query", action="status",
                             task_id=worker["id"], timeout="60秒", wait=True)])
    main = Main()
    try:
        events = list(iter_request_events(
            {"user": "alice", "source": "web", "session_id": "scope", "prompt": "perform work"},
            root=root, provider_factory=lambda _: main))
        assert events[-1].type == "done", events[-1].error
        assert waiting.is_set() and len(child.requests) == main.queries == 1
    finally:
        release.set()
        scheduler.close(wait=True, cancel_pending=True)
