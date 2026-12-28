import asyncio
from datetime import datetime, timezone
import functools
import json
import sys
import threading
import time
from unittest.mock import patch

import httpx
import pytest

from tests.type_assertions import require_present

from events import RunEvent
from provider.protocol.enums import IncompleteReason, ResponseStatus, StreamEventType
from provider.protocol.models import IncompleteDetails, KemoResponse, ReasoningItem
from provider.protocol.streaming import ProviderStreamEvent, iter_sse_payloads
from run.cards import CardConflictError, CardStore, IntegrationStore
from run.engine import iter_request_events
from run.tools import (
    ToolRegistry, cancel_background_job, prepare_background_job,
    read_background_job, update_background_job,
)
from tests.cards.test_runtime import call, definition, response, root
from tests.cards.test_runtime_completion import eventually
from web.app import create_app
from web.errors import NotFoundError, TooManyChatsError
from web.service import ActiveRun, WebRunService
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


def test_no_progress_accepts_z_suffix_and_preserves_threshold():
    from run.history import web_execution

    now = 1_700_000_000.0
    threshold = web_execution._NO_PROGRESS_SECONDS

    def z_time(epoch):
        return datetime.fromtimestamp(epoch, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")

    def offset_time(epoch):
        return datetime.fromtimestamp(epoch, timezone.utc).isoformat()

    for epoch, expected in (
        (now - threshold - 1, True),
        (now - threshold, True),
        (now - threshold + 1, False),
    ):
        assert web_execution._no_progress(now, [z_time(epoch)]) is expected, epoch
        assert web_execution._no_progress(now, [offset_time(epoch)]) is expected, epoch
    # Newer progress in either format wins over an older stale timestamp.
    stale_z = z_time(now - threshold - 1)
    recent_offset = offset_time(now - threshold + 1)
    assert web_execution._no_progress(now, [stale_z, recent_offset]) is False
    assert web_execution._no_progress(now, [z_time(now)]) is False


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


def test_reconnected_http_run_supports_follow_guidance_and_cancel(root):
    guidance_seen = threading.Event()
    seen = []

    def source(request, *, cancel_event, **_):
        yield RunEvent(type="text_delta", content="saved before reconnect")
        seen.append(request["_guidance_queue"].get(timeout=5))
        guidance_seen.set()
        assert cancel_event.wait(5)
        yield RunEvent(type="done", metadata={
            "status": "cancelled", "cancelled": True, "committed": True,
            "stop_reason": "user_emergency_stop",
        })

    service = WebRunService(root, event_source=source)
    stream = service.stream_chat(
        "alice", "s1", "go", run_id="run_reconnect_http", cancel_event=threading.Event(),
    )
    try:
        first = next(stream)
        stream.close()
        assert "run_reconnect_http" in service._active_runs
        app = create_app(service=service)

        async def check():
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app), base_url="http://localhost",
            ) as client:
                current = (await client.get("/api/users/alice/sessions/s1/run")).json()
                snapshot = require_present(current["run"])
                assert snapshot["run_id"] == "run_reconnect_http"
                assert snapshot["finished"] is False
                assert snapshot["events"][0]["content"] == "saved before reconnect"

                accepted = await client.post(
                    "/api/runs/run_reconnect_http/guidance",
                    json={
                        "user": "alice", "source": "web", "session_id": "s1",
                        "guidance": "continue carefully", "guidance_id": "guide_reconnect",
                    },
                )
                assert accepted.status_code == 200, accepted.text
                assert accepted.json()["status"] == "accepted_current_run"
                assert await asyncio.to_thread(guidance_seen.wait, 5)

                denied = await client.post(
                    "/api/runs/run_reconnect_http/guidance",
                    json={
                        "user": "bob", "source": "web", "session_id": "s1",
                        "guidance": "cross user",
                    },
                )
                assert denied.status_code == 404

                cancelled = await client.post(
                    "/api/runs/run_reconnect_http/cancel",
                    json={"user": "alice", "source": "web", "session_id": "s1"},
                )
                assert cancelled.status_code == 200, cancelled.text
                assert cancelled.json()["status"] == "stopping"
                assert cancelled.json()["confirmed"] is False
                await asyncio.to_thread(
                    eventually, lambda: "run_reconnect_http" not in service._active_runs,
                )

                finished = (await client.get(
                    "/api/runs/run_reconnect_http",
                    params={"user": "alice", "session_id": "s1"},
                )).json()
                assert finished["finished"] is True
                assert finished["terminal"]["metadata"]["status"] == "cancelled"
                events = (await client.get(
                    "/api/runs/run_reconnect_http/events",
                    params={
                        "user": "alice", "session_id": "s1",
                        "after": first.metadata["web_event_seq"], "history_seq": 0,
                    },
                )).json()
                assert any(event["type"] == "done" for event in events["events"])

        asyncio.run(check())
        assert [(item.id, item.text) for item in seen] == [
            ("guide_reconnect", "continue carefully"),
        ]
    finally:
        for active in list(service._active_runs.values()):
            active.cancel_event.set()


def test_process_restart_recovers_decision_run_history_guidance_and_cancel(root):
    from run.cards import session_key
    from tests.cards.test_user_decisions import registry as decision_registry, stored_question

    store, integration, _decision_id = stored_question(root)
    store.append("web", "s1", integration.id, "user_text", {"text": "原始任务"}, level="initial")
    store.append(
        "web", "s1", integration.id, "agent_text",
        {"text": "", "reasoning": "已保存的思考"}, level="interim",
    )
    with store.db(write=True) as db:
        db.execute(
            "UPDATE card_integrations SET owner_pid=2147483647,owner_token='lost' "
            "WHERE integration_id=?", (integration.id,),
        )
        last_seq = db.execute(
            "SELECT last_seq FROM card_sessions WHERE session_key=?",
            (session_key("web", "s1"),),
        ).fetchone()[0]
    provider_calls = []

    class Provider:
        def create(self, request):
            provider_calls.append(request)
            return response(request, "should not run")

    service = WebRunService(
        root,
        event_source=functools.partial(
            iter_request_events,
            provider_factory=lambda _: Provider(),
            tool_registry_factory=lambda *_: decision_registry(root),
        ),
    )
    service.recover_decision_runs()
    try:
        assert "run_decision_test" in service._active_runs
        eventually(
            lambda: service._active_runs["run_decision_test"].stop_owned is not None,
        )
        current = service.current_run("alice", "s1")
        snapshot = require_present(current["run"])
        assert snapshot["run_id"] == "run_decision_test"
        assert snapshot["finished"] is False
        assert snapshot["history_seq"] == last_seq

        history = service.history(
            "alice", "s1", view="recovery", before=last_seq + 1, limit=100,
        )
        assert any(
            message.get("role") == "user" and message.get("content") == "原始任务"
            for message in history["messages"]
        )
        assert any(
            message.get("role") == "assistant"
            and message.get("reasoning") == "已保存的思考"
            for message in history["messages"]
        )

        accepted = service.submit_guidance(
            "alice", "run_decision_test", "继续前先核对",
            session_id="s1", guidance_id="guide_restart",
        )
        assert accepted["status"] == "accepted_current_run"
        cancelled = service.cancel_run(
            "alice", "run_decision_test", session_id="s1",
        )
        assert cancelled["status"] == "stopping"
        assert cancelled["confirmed"] is False
        eventually(lambda: "run_decision_test" not in service._active_runs)
        assert provider_calls == []

        batch = service.run_events(
            "alice", "run_decision_test", session_id="s1",
            after=0, history_seq=last_seq,
        )
        terminal = (
            batch["snapshot"]["terminal"] if batch.get("reset")
            else next(
                (event for event in reversed(batch["events"])
                 if event["type"] in {"done", "error"}),
                None,
            )
        )
        assert terminal is not None and terminal["metadata"]["status"] == "cancelled"
        details = terminal["metadata"].get("guidance_details") or []
        assert any(
            detail.get("id") == "guide_restart" and detail.get("status") == "not_applied"
            for detail in details
        )
    finally:
        for active in list(service._active_runs.values()):
            active.cancel_event.set()


def test_cancel_run_is_scoped_idempotent_and_reports_confirmed_terminal(root):
    from web.services.run_events import retire_run

    service = WebRunService(root)
    active = ActiveRun("run_cancel_idem", "alice", "s1")
    calls = []
    active.stop_owned = lambda: calls.append("stop")
    service._active_runs[active.run_id] = active
    app = create_app(service=service)

    async def check():
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://localhost",
        ) as client:
            for body in (
                {"user": "bob", "source": "web", "session_id": "s1"},
                {"user": "alice", "source": "web", "session_id": "s2"},
                {"user": "alice", "source": "app", "session_id": "s1"},
            ):
                denied = await client.post("/api/runs/run_cancel_idem/cancel", json=body)
                assert denied.status_code == 404
            assert not active.cancel_event.is_set() and calls == []

            first = await client.post(
                "/api/runs/run_cancel_idem/cancel",
                json={"user": "alice", "source": "web", "session_id": "s1"},
            )
            assert first.status_code == 200, first.text
            assert first.json()["status"] == "stopping"
            assert first.json()["requested"] is True
            assert first.json()["confirmed"] is False
            assert active.cancel_event.is_set() and calls == ["stop"]
            assert not active.guidance.accepting

            repeated = await client.post(
                "/api/runs/run_cancel_idem/cancel",
                json={"user": "alice", "source": "web", "session_id": "s1"},
            )
            assert repeated.status_code == 200
            assert repeated.json()["status"] == "stopping"
            assert calls == ["stop"]

            active.journal.publish(RunEvent(
                type="done",
                metadata={"status": "cancelled", "cancelled": True, "committed": True},
            ))
            stopped = await client.post(
                "/api/runs/run_cancel_idem/cancel",
                json={"user": "alice", "source": "web", "session_id": "s1"},
            )
            assert stopped.status_code == 200
            assert stopped.json()["status"] == "stopped"
            assert stopped.json()["confirmed"] is True
            assert stopped.json()["terminal_status"] == "cancelled"
            assert calls == ["stop"]

            retire_run(service, active)
            finished = await client.post(
                "/api/runs/run_cancel_idem/cancel",
                json={"user": "alice", "source": "web", "session_id": "s1"},
            )
            assert finished.status_code == 200
            assert finished.json()["status"] == "stopped"
            assert finished.json()["terminal_status"] == "cancelled"
            denied = await client.post(
                "/api/runs/run_cancel_idem/cancel",
                json={"user": "bob", "source": "web", "session_id": "s1"},
            )
            assert denied.status_code == 404

            completed = ActiveRun("run_cancel_completed", "alice", "s1")
            service._active_runs[completed.run_id] = completed
            completed.journal.publish(RunEvent(
                type="done", metadata={"status": "completed", "committed": True},
            ))
            retire_run(service, completed)
            ended = await client.post(
                "/api/runs/run_cancel_completed/cancel",
                json={"user": "alice", "source": "web", "session_id": "s1"},
            )
            assert ended.status_code == 200
            assert ended.json()["status"] == "stopped"
            assert ended.json()["confirmed"] is True
            assert ended.json()["terminal_status"] == "completed"

    asyncio.run(check())


@pytest.mark.parametrize(
    ("live_tool", "expected"),
    [(False, "interrupted"), (True, "owner_unknown")],
)
def test_lost_owner_durable_execution_is_not_reported_active(root, live_tool, expected):
    store = CardStore(root, "alice")
    integration = IntegrationStore(store, "web", "s1", "lost-integration")
    integration.start()
    if live_tool:
        integration.register_tool("call-live", {"name": "shell", "arguments": {}})
    with store.db(write=True) as db:
        db.execute(
            "UPDATE card_integrations SET owner_pid=2147483647,owner_token='lost' "
            "WHERE integration_id=?", (integration.id,),
        )
    state = WebRunService(root).current_run("alice", "s1")
    assert state["run"] is None
    execution = require_present(state["execution"])
    assert execution["status"] == expected
    assert execution["blockers"]["owner_lost"] >= 1


def _bound_web_shell(root, integration, *, session="s1", completion_mode="required",
                     ownership_extra=None):
    store = CardStore(root, "alice")
    ownership = {
        "root_task_id": "root-stop",
        "cardstream_integration_id": integration.id,
        "cardstream_generation": integration.generation,
        "cardstream_meter_key": store.meter.key,
        **(ownership_extra or {}),
    }
    record, _ = prepare_background_job(
        root, "alice", source="web", session_id=session,
        working_dir=str(root), shell_type="auto", command_digest="digest",
        ownership=ownership, completion_mode=completion_mode, label="stop fixture",
    )
    return record


def test_session_execution_stop_requires_scoped_web_session_and_confirms_real_shell(root):
    from plugins.shell.tool import run as run_shell
    from run.history import reserve_session

    (root / "users/bob").mkdir()
    store = CardStore(root, "alice")
    integration = IntegrationStore(store, "web", "s1", "stop-real-integration")
    integration.start()
    context = {
        "root": str(root), "user": "alice", "source": "web", "session_id": "s1",
        "tool_timeout": 30,
        "shell_ownership": {
            "root_task_id": "root-stop", "owner_task_id": "",
            "cardstream_integration_id": integration.id,
            "cardstream_generation": integration.generation,
            "cardstream_meter_key": store.meter.key,
            "original_call": {
                "name": "shell", "arguments": {"command": "sleep", "background": True},
            },
            "tool_call_id": "call-stop-real",
            "original_execution_id": "exec-stop-real",
        },
    }
    started = run_shell(
        f'"{sys.executable}" -c "import time; time.sleep(30)"',
        background=True, timeout=30, context=context,
    )
    assert started["ok"], started
    job_id = started["job_id"]
    try:
        with store.db(write=True) as db:
            db.execute(
                "UPDATE card_integrations SET owner_pid=2147483647,owner_token='lost' "
                "WHERE integration_id=?", (integration.id,),
            )
        reserve_session(root, "alice", "web", "s2")
        service = WebRunService(root)
        app = create_app(service=service)

        async def check():
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app), base_url="http://localhost",
            ) as client:
                current = (await client.get("/api/users/alice/sessions/s1/run")).json()
                execution = require_present(current["execution"])
                assert execution["status"] == "owner_unknown"
                shell = require_present(execution["shells"][0])
                assert shell["job_id"] == job_id
                assert shell["stoppable"] is True
                assert shell["requested"] is False
                assert shell["confirmed"] is False

                denied = await client.post(
                    "/api/users/bob/sessions/s1/execution/stop?source=web",
                )
                assert denied.status_code == 404
                wrong_session = await client.post(
                    "/api/users/alice/sessions/s2/execution/stop?source=web",
                )
                assert wrong_session.status_code == 409
                wrong_source = await client.post(
                    "/api/users/alice/sessions/s1/execution/stop?source=app",
                )
                assert wrong_source.status_code == 400
                assert read_background_job(root, "alice", job_id)["status"] in {
                    "starting", "running",
                }

                first = await client.post(
                    "/api/users/alice/sessions/s1/execution/stop?source=web",
                )
                assert first.status_code == 200, first.text
                data = first.json()
                assert data["requested"] is True
                job = require_present(data["jobs"][0])
                assert job["job_id"] == job_id and job["requested"] is True
                deadline = time.monotonic() + 12
                while not data["confirmed"] and time.monotonic() < deadline:
                    await asyncio.sleep(0.05)
                    repeated = await client.post(
                        "/api/users/alice/sessions/s1/execution/stop?source=web",
                    )
                    assert repeated.status_code == 200, repeated.text
                    data = repeated.json()
                assert data["status"] == "stopped" and data["confirmed"] is True
                job = require_present(data["jobs"][0])
                assert job["confirmed"] is True and job["requested"] is True
                assert job["status"] in {"cancelled", "failed"}
                assert read_background_job(root, "alice", job_id)["status"] in {
                    "cancelled", "failed",
                }

                settled = (await client.get("/api/users/alice/sessions/s1/run")).json()
                assert settled["run"] is None
                assert settled.get("execution") is None or settled["execution"]["status"] == "interrupted"
                assert not service._active_runs
                IntegrationStore(store, "web", "s1", "after-stop-integration").start()

        asyncio.run(check())
    finally:
        try:
            cancel_background_job(root, "alice", job_id, run_stop=True)
        except (FileNotFoundError, KeyError):
            pass


def test_session_execution_stop_commits_terminal_shell_receipt_before_confirming(root, monkeypatch):
    import run.history.web_execution as web_execution
    import run.tools.background_jobs as background_jobs

    store = CardStore(root, "alice")
    integration = IntegrationStore(store, "web", "s1", "stop-receipt-race")
    integration.start()
    record = _bound_web_shell(root, integration, ownership_extra={
        "original_call": {
            "name": "shell", "arguments": {"command": "test-only", "background": True},
        },
        "tool_call_id": "call-stop-receipt",
    })
    job_id = record["job_id"]
    update_background_job(root, "alice", job_id, lambda current: {
        **current, "status": "cancelling", "cancel_requested": True,
        "run_stop_requested": True, "stop_reason": "user_cancel",
    })
    with store.db(write=True) as db:
        db.execute(
            "UPDATE card_integrations SET owner_pid=2147483647,owner_token='lost' "
            "WHERE integration_id=?", (integration.id,),
        )
    reconciled = threading.Event()
    terminal_written = threading.Event()
    original_reconcile = web_execution.reconcile_web_execution

    def paused_reconcile(root_arg, user_arg, sid_arg, *, now):
        result = original_reconcile(root_arg, user_arg, sid_arg, now=now)
        reconciled.set()
        assert terminal_written.wait(5), "test must release terminal transition"
        return result

    monkeypatch.setattr(web_execution, "reconcile_web_execution", paused_reconcile)
    original_publish = background_jobs.publish_background_result
    app = create_app(service=WebRunService(root))

    async def check():
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://localhost",
        ) as client:
            stop = asyncio.create_task(client.post(
                "/api/users/alice/sessions/s1/execution/stop?source=web",
            ))
            try:
                assert await asyncio.to_thread(reconciled.wait, 5)

                def commit_terminal_without_receipt():
                    monkeypatch.setattr(
                        background_jobs, "publish_background_result",
                        lambda root_arg, user_arg, record_arg: record_arg,
                    )
                    try:
                        update_background_job(root, "alice", job_id, lambda current: {
                            **current, "status": "cancelled",
                            "finished_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
                            "stop_reason": "user_cancel", "error": None,
                        })
                    finally:
                        monkeypatch.setattr(
                            background_jobs, "publish_background_result", original_publish,
                        )

                await asyncio.to_thread(commit_terminal_without_receipt)
                terminal = read_background_job(root, "alice", job_id)
                assert terminal["status"] == "cancelled"
                assert not terminal.get("card_result_seq")
                terminal_written.set()
                response = await stop
            finally:
                terminal_written.set()
                if not stop.done():
                    stop.cancel()
            assert response.status_code == 200, response.text
            data = response.json()
            assert data["status"] == "stopped" and data["confirmed"] is True
            job = require_present(data["jobs"][0])
            assert job["confirmed"] is True and job["reason"] == "stopped"
            assert read_background_job(root, "alice", job_id)["card_result_seq"] > 0
            settled = (await client.get("/api/users/alice/sessions/s1/run")).json()
            assert settled["run"] is None
            assert settled.get("execution") is None or settled["execution"]["status"] == "interrupted"
            IntegrationStore(store, "web", "s1", "after-receipt-race").start()

    asyncio.run(check())


def test_session_execution_stop_does_not_confirm_uncommitted_shell_receipt(root, monkeypatch):
    store = CardStore(root, "alice")
    integration = IntegrationStore(store, "web", "s1", "stop-receipt-pending")
    integration.start()
    record = _bound_web_shell(root, integration, ownership_extra={
        "original_call": {
            "name": "shell", "arguments": {"command": "test-only", "background": True},
        },
        "tool_call_id": "call-stop-pending",
    })
    job_id = record["job_id"]
    monkeypatch.setattr(
        "run.tools.background_notifications.persist_shell_result",
        lambda *args, **kwargs: (_ for _ in ()).throw(OSError("test-only receipt failure")),
    )
    update_background_job(root, "alice", job_id, lambda current: {
        **current, "status": "cancelled", "cancel_requested": True,
        "run_stop_requested": True, "stop_reason": "user_cancel",
        "finished_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()), "error": None,
    })
    terminal = read_background_job(root, "alice", job_id)
    assert terminal["status"] == "cancelled" and not terminal.get("card_result_seq")
    app = create_app(service=WebRunService(root))

    async def check():
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://localhost",
        ) as client:
            result = await client.post(
                "/api/users/alice/sessions/s1/execution/stop?source=web",
            )
            assert result.status_code == 200, result.text
            data = result.json()
            assert data["requested"] is True and data["confirmed"] is False
            assert data["status"] == "stopping"
            job = require_present(data["jobs"][0])
            assert job["job_id"] == job_id
            assert job["confirmed"] is False and job["reason"] == "result_pending"
            assert require_present(data["execution"])["status"] == "result_pending"
            settled = (await client.get("/api/users/alice/sessions/s1/run")).json()
            assert require_present(settled["execution"])["status"] == "result_pending"

    asyncio.run(check())


def test_session_execution_stop_rejects_missing_dependencies_and_active_runs(root):
    store = CardStore(root, "alice")
    IntegrationStore(store, "web", "s1", "no-shell-integration").start()
    service = WebRunService(root)
    app = create_app(service=service)

    async def check():
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://localhost",
        ) as client:
            missing = await client.post(
                "/api/users/alice/sessions/s1/execution/stop?source=web",
            )
            assert missing.status_code == 409
            assert "没有可停止" in missing.json()["error"]["message"]

            active = ActiveRun("run_stop_guard", "alice", "s1")
            service._active_runs[active.run_id] = active
            try:
                conflict = await client.post(
                    "/api/users/alice/sessions/s1/execution/stop?source=web",
                )
                assert conflict.status_code == 409
                assert not active.cancel_event.is_set()
            finally:
                service._active_runs.pop(active.run_id, None)

    asyncio.run(check())


def test_session_execution_stop_does_not_kill_unknown_identity_and_preserves_unknown(root):
    store = CardStore(root, "alice")
    integration = IntegrationStore(store, "web", "s1", "unknown-identity-integration")
    integration.start()
    record = _bound_web_shell(root, integration)
    job_id = record["job_id"]
    update_background_job(root, "alice", job_id, lambda current: {
        **current, "status": "running", "pid": 12345,
        "process_started_at": "expected-start", "process_name": "python.exe",
    })
    app = create_app(service=WebRunService(root))

    async def check():
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://localhost",
        ) as client:
            with (
                patch("run.tools.background_jobs.process_snapshot", return_value={
                    "pid": 12345, "exists": True, "query_status": "access_denied",
                    "identity_available": False,
                }),
                patch("run.tools.background_jobs.terminate_pid_tree") as terminate,
            ):
                result = await client.post(
                    "/api/users/alice/sessions/s1/execution/stop?source=web",
                )
            terminate.assert_not_called()
            assert result.status_code == 200, result.text
            data = result.json()
            assert data["requested"] is True and data["confirmed"] is False
            job = require_present(data["jobs"][0])
            assert job["job_id"] == job_id and job["requested"] is True
            assert job["confirmed"] is False
            assert job["reason"] in {"identity_unknown", "execution_exit_unverified"}
            current = (await client.get("/api/users/alice/sessions/s1/run")).json()
            execution = require_present(current["execution"])
            assert execution["status"] == "owner_unknown"
            shell = require_present(execution["shells"][0])
            assert shell["requested"] is True and shell["confirmed"] is False
            assert shell["stoppable"] is False
            with patch("run.tools.background_jobs.terminate_pid_tree") as terminate:
                repeated = await client.post(
                    "/api/users/alice/sessions/s1/execution/stop?source=web",
                )
            terminate.assert_not_called()
            assert repeated.status_code == 200
            assert repeated.json()["requested"] is True
            assert repeated.json()["confirmed"] is False

    asyncio.run(check())


def test_session_execution_stop_preserves_owner_unknown_jobs_without_requesting_them(root):
    store = CardStore(root, "alice")
    integration = IntegrationStore(store, "web", "s1", "owner-unknown-integration")
    integration.start()
    record = _bound_web_shell(root, integration)
    job_id = record["job_id"]
    update_background_job(root, "alice", job_id, lambda current: {
        **current, "status": "running", "cardstream_generation": "",
        "pid": 12345, "process_started_at": "expected-start",
    })
    app = create_app(service=WebRunService(root))

    async def check():
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://localhost",
        ) as client:
            with patch("run.tools.background_jobs.terminate_pid_tree") as terminate:
                result = await client.post(
                    "/api/users/alice/sessions/s1/execution/stop?source=web",
                )
            terminate.assert_not_called()
            assert result.status_code == 200, result.text
            data = result.json()
            assert data["requested"] is False and data["confirmed"] is False
            assert data["status"] == "unknown"
            job = require_present(data["jobs"][0])
            assert job["job_id"] == job_id
            assert job["requested"] is False and job["confirmed"] is False
            assert job["reason"] == "owner_unknown"
            assert read_background_job(root, "alice", job_id)["status"] == "running"

    asyncio.run(check())
