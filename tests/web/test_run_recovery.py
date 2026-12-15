import asyncio
import functools
import json
import threading
import time

import httpx
import pytest

from tests.type_assertions import require_present

from events import RunEvent
from provider.protocol.enums import IncompleteReason, ResponseStatus, StreamEventType
from provider.protocol.models import IncompleteDetails, KemoResponse, ReasoningItem
from provider.protocol.streaming import ProviderStreamEvent, iter_sse_payloads
from run.cards import CardConflictError, CardStore, IntegrationStore
from run.engine import iter_request_events
from run.tools import ToolRegistry
from tests.cards.test_runtime import call, definition, response, root
from tests.cards.test_runtime_completion import eventually
from web.app import create_app
from web.errors import NotFoundError, TooManyChatsError
from web.service import WebRunService
from web.services.run_events import RunEventJournal


def test_replay_watermark_overflow_and_compacted_snapshot():
    journal = RunEventJournal(max_bytes=400)
    journal.publish(RunEvent(type="text_delta", content="already saved"))
    journal.publish(RunEvent(type="tool_call_start", tool_call_id="call"), history_seq=3)
    for _ in range(30):
        journal.publish(RunEvent(type="text_delta", content='new\n"片段"'))
    batch = journal.read(0, history_seq=0, wait=0)
    assert batch["reset"]
    snapshot = batch["snapshot"]
    assert snapshot["history_seq"] == 3
    assert [event["content"] for event in snapshot["events"]] == ['new\n"片段"' * 30]
    assert journal.snapshot_size == len(json.dumps(
        snapshot["events"][0], ensure_ascii=False, separators=(",", ":")
    ).encode())
    journal.publish(RunEvent(type="text_delta", content="tail"))
    increment = journal.read(snapshot["cursor"], history_seq=3, wait=0)
    assert not increment["reset"]
    assert [event["content"] for event in increment["events"]] == ["tail"]


def test_finished_replay_batches_and_bounded_snapshot_keep_true_terminal():
    journal = RunEventJournal(snapshot_bytes=300)
    for index in range(600):
        journal.publish(RunEvent(type="text_delta", item_id=str(index), content="x" * 100))
    journal.publish(RunEvent(type="done", metadata={"status": "cancelled", "cancelled": True}))
    assert journal.snapshot()["snapshot_incomplete"]
    assert journal.snapshot_size <= 300
    cursor, types = 0, []
    while True:
        result = journal.read(cursor, history_seq=0, wait=0)
        assert not result["reset"]
        types.extend(event["type"] for event in result["events"])
        cursor = result["cursor"]
        if result["finished"]:
            break
        assert "done" not in types
    assert len(types) == 601 and types.count("done") == 1
    assert journal.snapshot()["terminal"]["metadata"]["status"] == "cancelled"


def test_terminal_snapshot_keeps_integration_identity_without_response_body():
    journal = RunEventJournal()
    journal.publish(RunEvent(type="done", usage={"total_tokens": 12}, metadata={
        "run_id": "run_one", "integration_id": "integration_one", "status": "completed",
        "text": "private response", "reasoning": "private reasoning",
    }))
    terminal = journal.snapshot()["terminal"]
    assert terminal["metadata"] == {
        "run_id": "run_one", "integration_id": "integration_one", "status": "completed",
        "web_event_seq": 1,
    }
    assert terminal["usage"] == {"total_tokens": 12}


@pytest.mark.parametrize("case", ["reasoning", "empty_output", "pending_tool"])
def test_chat_api_reports_missing_final_answer_in_sse_and_replay(root, monkeypatch, case):
    pending_tool = case == "pending_tool"
    empty_output = case != "reasoning"
    started = threading.Event()
    release = threading.Event()
    requests = []

    def execute(*args, **kwargs):
        started.set()
        assert release.wait(15), "test must release the tool"
        return {"ok": True}

    class Provider:
        def stream(self, request):
            requests.append(request.request_id)
            if pending_tool and len(requests) == 1:
                result = response(request, "", [call(
                    "shell", "callid_pending", action="run", command="test-only",
                    background=True, completion_mode="detached",
                )])
            else:
                result = KemoResponse(
                    request_id=request.request_id, model=request.model,
                    status=ResponseStatus.INCOMPLETE if empty_output else ResponseStatus.COMPLETED,
                    output=[] if empty_output else [ReasoningItem(id="rs_thinking", content="still thinking")],
                    incomplete_details=IncompleteDetails(reason=IncompleteReason.EMPTY_OUTPUT) if empty_output else None,
                )
            yield ProviderStreamEvent(
                type={
                        ResponseStatus.INCOMPLETE: StreamEventType.RESPONSE_INCOMPLETE,
                        ResponseStatus.COMPLETED: StreamEventType.RESPONSE_COMPLETED,
                        ResponseStatus.REQUIRES_ACTION: StreamEventType.RESPONSE_COMPLETED,
                    }[result.status],
                sequence=0, request_id=request.request_id, response_id=result.id, response=result,
            )

    source = functools.partial(iter_request_events, provider_factory=lambda _: Provider())
    if pending_tool:
        monkeypatch.setattr("run.tools.runtime.execute_tool", execute)
        registry = ToolRegistry({"shell": definition(root, execute, name="shell")})
        source = functools.partial(source, tool_registry_factory=lambda *_: registry)
    service = WebRunService(root, event_source=source)
    app = create_app(service=service)
    scope = {"user": "alice", "session_id": "s1"}
    route = "/api/runs/run_missing_final"
    status = "partial" if pending_tool else "failed"

    async def check():
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://localhost") as client:
            reply = await client.post("/api/chat", json={**scope, "run_id": "run_missing_final", "prompt": "answer"})
            assert reply.status_code == 200
            events = [json.loads(data) for _, _, data in iter_sse_payloads(reply.text.splitlines())]
            terminal = events[-1]
            assert [event["type"] for event in events if event["type"] in {"done", "error"}] == [
                "done" if pending_tool else "error",
            ]
            assert terminal["metadata"]["status"] == status
            assert terminal["metadata"]["stop_reason"] == terminal["error"]["code"] == "missing_final_answer"
            assert terminal["error"]["retryable"] is False
            assert terminal["request_id"] == requests[-1]
            snapshot = (await client.get(route, params=scope)).json()
            assert snapshot["finished"] and snapshot["terminal"]["error"] == terminal["error"]
            assert snapshot["terminal"]["type"] == terminal["type"]
            assert snapshot["terminal"]["metadata"]["status"] == status
            assert snapshot["terminal"]["metadata"]["stop_reason"] == "missing_final_answer"
            replay = (await client.get(route + "/events", params={
                **scope, "after": snapshot["cursor"] - 1, "history_seq": snapshot["history_seq"],
            })).json()
            assert replay["finished"] and replay["events"] == [{
                **terminal,
                "metadata": {key: value for key, value in terminal["metadata"].items()
                             if key != "provider_request_diagnostics"},
            }]
            if pending_tool:
                assert started.is_set() and len(requests) == 2
                current = (await client.get("/api/users/alice/sessions/s1/run")).json()
                assert current["run"] == snapshot
                assert current["execution"]["status"] == "active"
                assert current["execution"]["blockers"] == {"tool_live": 1}

    try:
        asyncio.run(check())
    finally:
        release.set()
        if started.is_set():
            eventually(lambda: "execution" not in service.current_run("alice", "s1"))


def test_live_handoff_choice_survives_durable_other_tool_and_closes_on_its_own_result():
    journal = RunEventJournal()
    journal.publish(RunEvent(type="guidance_handoff", content="选择", metadata={
        "execution_id": "first", "status": "awaiting_confirmation",
    }))
    journal.publish(RunEvent(type="tool_call_result", metadata={
        "execution_id": "second", "execution_live": False,
    }), history_seq=4)
    assert [event["type"] for event in journal.snapshot()["events"]] == ["guidance_handoff"]
    journal.publish(RunEvent(type="tool_call_result", metadata={
        "execution_id": "first", "execution_live": False,
    }), history_seq=5)
    assert journal.snapshot()["events"] == []


@pytest.mark.parametrize("threshold", [512_000, None])
def test_snapshot_keeps_the_latest_window_after_a_tool_receipt_advances_history(threshold):
    journal = RunEventJournal(snapshot_bytes=300)

    def window(tokens, seq):
        journal.publish(RunEvent(type="context_window", metadata={
            "context_snapshot": {"compression_threshold": tokens,
                                 "context_policy": {"mode": "auto", "scope": "run", "run_id": "run_auto",
                                                    "decision_status": "no_room" if tokens is None else "applied"}},
        }), history_seq=seq)

    window(384_000, 1)
    window(threshold, 3)
    journal.publish(RunEvent(type="tool_call_result", metadata={"execution_live": False}), history_seq=4)
    journal.publish(RunEvent(type="text_delta", content="x" * 500))
    snapshot = journal.read(0, history_seq=0, wait=0)["snapshot"]
    assert snapshot["history_seq"] == 4 and snapshot["snapshot_incomplete"]
    assert len(snapshot["events"]) == 1
    window_readback = snapshot["events"][0]["metadata"]["context_snapshot"]
    assert window_readback["compression_threshold"] == threshold
    assert window_readback["context_policy"]["decision_status"] == ("no_room" if threshold is None else "applied")
    journal.publish(RunEvent(type="done", metadata={"status": "completed"}), history_seq=5)
    assert journal.snapshot()["events"] == []


def test_finished_web_run_keeps_plan_approval_blocked_until_the_tool_exits(tmp_path):
    (tmp_path / "users" / "alice").mkdir(parents=True)
    cards = CardStore(tmp_path, "alice")
    integration = IntegrationStore(cards, "web", "s1", "run_plan_draft")

    def source(request, **_):
        integration.start()
        integration.register_tool("shell-call", {"name": "shell", "arguments": {}})
        metadata = {"status": "partial", "stop_reason": "task_plan_approval_required"}
        integration.finish("partial", metadata=metadata)
        yield RunEvent(type="done", metadata=metadata)

    service = WebRunService(tmp_path, event_source=source)
    list(service.stream_chat("alice", "s1", "create a plan", run_id="run_plan_draft",
                             cancel_event=threading.Event()))
    pending = service.current_run("alice", "s1")
    snapshot = require_present(pending["run"])
    assert snapshot["run_id"] == "run_plan_draft" and snapshot["finished"]
    assert require_present(pending["execution"])["status"] == "active"
    assert require_present(pending["execution"])["blockers"] == {"tool_live": 1}

    next_run = IntegrationStore(cards, "web", "s1", "run_plan_execute")
    with pytest.raises(CardConflictError, match="未实际退出的工具"):
        next_run.start()

    execution = require_present(next(iter(integration.live_executions()), None))
    integration.tool_result(execution["id"], {"ok": True}, status="completed", duration_ms=1)
    assert service.current_run("alice", "s1") == {"run": snapshot}
    next_run.start()


def test_disconnect_preserves_run_guidance_quota_and_scoped_recovery(tmp_path):
    for user in ("alice", "bob"):
        (tmp_path / "users" / user).mkdir(parents=True)
    (tmp_path / "config").mkdir()
    (tmp_path / "config" / "global_config.yaml").write_text(json.dumps({
        "web": {"max_concurrent_chats": 1, "max_pending_chats": 0},
    }))
    release = threading.Event()
    seen = []

    def source(request, *, cancel_event, **_):
        yield RunEvent(type="text_delta", content="before disconnect")
        release.wait(3)
        seen.append(request["_guidance_queue"].get(timeout=1))
        yield RunEvent(type="text_delta", content="after disconnect")
        yield RunEvent(type="done", metadata={"status": "completed"})

    service = WebRunService(tmp_path, event_source=source)
    stream = service.stream_chat("alice", "s1", "go", run_id="run_resume",
                                 cancel_event=threading.Event())
    try:
        first = next(stream)
        stream.close()
        assert not service._active_runs["run_resume"].cancel_event.is_set()
        assert service.chat_gate_status()["alice"]["active_chats"] == 1
        snapshot = require_present(service.current_run("alice", "s1")["run"])
        assert snapshot["run_id"] == "run_resume"
        assert snapshot["events"][0]["content"] == "before disconnect"
        assert service.current_run("bob", "s1")["run"] is None
        for user, source_name, session in (("bob", "web", "s1"), ("alice", "app", "s1"), ("alice", "web", "s2")):
            with pytest.raises(NotFoundError):
                service.run_snapshot(user, "run_resume", source=source_name, session_id=session)
        assert service.submit_guidance("alice", "run_resume", "continue carefully", session_id="s1")["ok"]
        with pytest.raises(TooManyChatsError):
            service.stream_chat("alice", "s2", "new", run_id="run_extra",
                                cancel_event=threading.Event())
        release.set()
        deadline = time.monotonic() + 3
        while "run_resume" in service._active_runs and time.monotonic() < deadline:
            time.sleep(.005)
        assert "run_resume" not in service._active_runs
        assert service.chat_gate_status()["alice"]["active_chats"] == 0
        result = service.run_events("alice", "run_resume", session_id="s1",
                                    after=first.metadata["web_event_seq"])
        assert [event["type"] for event in result["events"]] == ["text_delta", "done"]
        assert result["finished"] and seen == ["continue carefully"]
    finally:
        release.set()
