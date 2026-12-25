"""Cancellation against real, foreground and managed background processes."""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from collections.abc import Callable
from contextlib import suppress
import json
import os
import shlex
import shutil
import sys
import threading
import time
from typing import TypeVar

import psutil
import pytest

from plugins.shell.tool import run as run_shell
from provider.schema import ChatResponse, ToolCall
from run.agents import AgentRunner, AgentScheduler, AgentTaskNotFoundError
from run.cards import CardStore
from run.engine import iter_request_events
from run.history import index_lock
from run.infra.process_identity import process_identity_matches, process_snapshot
from run.tools import background_jobs, discover_tools, execute_tool, independent_shell
from run.tools.runtime import ToolRuntime
from tests.media_input_support import PROJECT, MediaProvider, make_root
from web.service import WebRunService


SESSION = "stop-test"
USER = "alice"
T = TypeVar("T")


def eventually(read: Callable[[], T], predicate: Callable[[T], bool] = bool, *, seconds=20) -> T:
    deadline = time.monotonic() + seconds
    while not predicate(value := read()):
        assert time.monotonic() < deadline, value
        time.sleep(.03)
    return value


def gone(identity):
    return process_identity_matches(
        process_snapshot(identity["pid"]), process_started_at=identity["process_started_at"],
    ) is False


@pytest.fixture
def workspace(tmp_path):
    make_root(tmp_path)
    shutil.copytree(PROJECT / "plugins" / "shell",
                    tmp_path / "plugins" / "shell", ignore=shutil.ignore_patterns("__pycache__"))
    (tmp_path / "wait.py").write_text(
        "import os, signal, subprocess, sys, time\n"
        "from pathlib import Path\n"
        "label, role = sys.argv[1:]\n"
        "if role == 'child':\n"
        "    signal.signal(signal.SIGTERM, signal.SIG_IGN)\n"
        "if role == 'tree':\n"
        "    subprocess.Popen([sys.executable, __file__, label, 'child'])\n"
        "print(f'observed {label} {role}', flush=True)\n"
        "Path(f'{label}.{role}.pid').write_text(str(os.getpid()))\n"
        "if role != 'quick':\n"
        "    stop = time.monotonic() + 45\n"
        "    while not Path(f'{label}.release').exists() and time.monotonic() < stop:\n"
        "        time.sleep(.02)\n",
        encoding="utf-8",
    )
    yield tmp_path
    for path in tmp_path.glob("*.pid"):
        (tmp_path / (path.name.split(".")[0] + ".release")).touch()


def shell_call(root, label, *, role="tree", **options):
    args = [sys.executable, str(root / "wait.py"), label, role]
    if os.name == "nt":
        command = "& " + " ".join("'" + arg.replace("'", "''") + "'" for arg in args)
        shell = "powershell"
    else:
        command, shell = shlex.join(args), "sh"
    arguments = {
        "command": command, "shell_type": shell, "working_dir": str(root), "timeout": 60, **options,
    }
    if arguments.get("no_timeout"):
        arguments.pop("timeout")
    return ToolCall(label, "shell", arguments)


def identity(root, label, role):
    path = root / f"{label}.{role}.pid"
    pid = eventually(lambda: path.read_text() if path.is_file() else "")
    value = process_snapshot(int(pid))
    assert value["identity_available"]
    return value


def start(root, calls, pool, *, session=SESSION, provider=None):
    if provider is None:
        provider = MediaProvider([ChatResponse(text="", tool_calls=calls)])

    def source(request, **kwargs):
        yield from iter_request_events({**request, "stream": False, "_auto_retry": False},
                                       provider_factory=lambda _: provider, **kwargs)

    service = WebRunService(root, event_source=source)
    event = threading.Event()
    stream = service.stream_chat(USER, session, "执行测试", cancel_event=event, run_id="run_stop_test")
    return service, pool.submit(list, stream), provider, event


def stop(service, result):
    ack = service.cancel_run(USER, "run_stop_test", session_id=SESSION)
    assert ack["status"] == "stopping"
    events = result.result(18)
    assert events[-1].type == "done", events[-1].error
    assert events[-1].metadata["status"] == "cancelled", events[-1].metadata
    return events


def test_stop_frontend_receives_snapshot_and_history_keeps_it(workspace):
    root = workspace
    call = shell_call(root, "tree")
    call.arguments["command"] += " # password=fixture-private-value"
    with ThreadPoolExecutor(1) as pool:
        service, result, provider, cancel = start(root, [call], pool)
        try:
            processes = [identity(root, "tree", role) for role in ("tree", "child")]
            events = stop(service, result)
            assert len(provider.requests) == 1
            snapshot, = [event for event in events if event.type == "tool_call_result"
                         and event.metadata.get("status") == "cancelled"]
            assert snapshot.result["incomplete"] is True
            assert "observed tree" in snapshot.result["result"]["output"]
            assert snapshot.metadata["execution_live"] is False
            eventually(lambda: all(gone(process) for process in processes))

            fresh = WebRunService(root).history(USER, SESSION)
            tools = fresh["integration_traces"][0]["tools"]
            assert len(tools) == 1
            assert tools[0]["call_id"] == snapshot.tool_call_id
            assert tools[0]["status"] == "cancelled"
            assert "wait.py" in tools[0]["arguments_text"]
            assert snapshot.arguments is not None
            assert "password=***" in snapshot.arguments["command"]
            assert "password=***" in tools[0]["arguments_text"]
            assert "fixture-private-value" not in json.dumps([e.to_dict() for e in events])
            original = next(c.raw_payload for c in CardStore(root, USER).raw_page("web", SESSION)
                            if c.raw_kind == "tool_call")
            assert original["arguments"]["command"] == call.arguments["command"]
            assert json.loads(tools[0]["result_text"]) == snapshot.result
        finally:
            cancel.set()


def test_stop_leaves_completed_card_and_blocks_the_rest_of_the_batch(workspace, monkeypatch):
    root = workspace
    paused, release = threading.Event(), threading.Event()
    original_start = ToolRuntime.start

    def start_and_pause(self, call, *args, **kwargs):
        execution_id = original_start(self, call, *args, **kwargs)
        if "running" in call.arguments["command"]:
            paused.set()
            assert release.wait(20)
        return execution_id

    monkeypatch.setattr(ToolRuntime, "start", start_and_pause)
    quick = shell_call(root, "complete", role="quick")
    active = shell_call(root, "running", role="plain")
    never = shell_call(root, "not-dispatched", role="quick")
    provider = MediaProvider([
        ChatResponse(text="", tool_calls=[quick]),
        ChatResponse(text="", tool_calls=[active, never]),
    ])
    with ThreadPoolExecutor(1) as pool:
        service, result, _, cancel = start(root, [], pool, provider=provider)
        try:
            assert paused.wait(15)
            identity(root, "running", "plain")
            before = service.history(USER, SESSION)["integration_traces"][0]["tools"][0]
            assert before["status"] == "success"
            assert service.cancel_run(USER, "run_stop_test", session_id=SESSION)["status"] == "stopping"
            release.set()
            assert result.result(15)[-1].metadata["status"] == "cancelled"
            tools = WebRunService(root).history(USER, SESSION)["integration_traces"][0]["tools"]
            assert len(provider.requests) == 2
            assert tools[0] == before
            assert len(tools) == 2 and tools[1]["status"] == "cancelled"
            assert not (root / "not-dispatched.quick.pid").exists()
        finally:
            release.set()
            cancel.set()


def test_waiting_for_old_job_cancels_wait_not_job(workspace):
    root = workspace
    old = shell_call(root, "old", role="plain", background=True, completion_mode="detached")
    definition = discover_tools(root, USER).get("shell")
    context = {"root": str(root), "user": USER, "source": "web", "session_id": SESSION}
    launched = execute_tool(definition, old.arguments, context=context, timeout=40)
    assert launched["ok"] is True, launched
    job_id = launched["job_id"]
    wait = ToolCall("wait", "shell", {"action": "status", "wait": True, "job_id": job_id, "timeout": 45})
    try:
        old_identity = identity(root, "old", "plain")
        with ThreadPoolExecutor(1) as pool:
            service, result, provider, cancel = start(root, [wait], pool)
            try:
                eventually(lambda: service.run_events(USER, "run_stop_test", session_id=SESSION,
                                                      history_seq=1)["events"],
                           lambda events: any(event["type"] == "tool_call_start" for event in events))
                began = time.monotonic()
                events = stop(service, result)
                assert time.monotonic() - began < 4
                assert len(provider.requests) == 1
                assert any(event.type == "tool_call_result" and event.metadata.get("status") == "cancelled"
                           for event in events)
                assert not gone(old_identity)
                assert background_jobs.read_background_job(root, USER, job_id)["cancel_requested"] is False
            finally:
                cancel.set()
    finally:
        (root / "old.release").touch()
        eventually(lambda: run_shell(action="status", job_id=job_id, context=context),
                   lambda row: row.get("status") in background_jobs.JOB_TERMINAL_STATUSES)


@pytest.mark.parametrize("local_wait", [True, False])
def test_waiting_for_old_agent_cancels_wait_not_agent(workspace, monkeypatch, local_wait):
    import plugins.subagent_dispatch.tool as dispatch

    root = workspace
    plugin = root / "plugins" / "subagent_dispatch"
    shutil.copytree(PROJECT / "plugins" / "subagent_dispatch",
                    plugin, ignore=shutil.ignore_patterns("__pycache__"))
    (plugin / "tool.py").write_text("from plugins.subagent_dispatch.tool import run\n", "utf-8")
    scheduler = AgentScheduler(AgentRunner(root, USER))
    scope = {"source": "web", "session_id": SESSION}
    entered, release = threading.Event(), threading.Event()
    task_cancel = []

    def old_task(event):
        task_cancel.append(event)
        assert release.wait(20)
        return {"done": True}

    task_id = scheduler.submit_callable("old", {}, old_task, **scope)
    real_wait = scheduler.wait

    def wait(*args, **kwargs):
        entered.set()
        if not local_wait:
            raise AgentTaskNotFoundError(task_id)
        return real_wait(*args, **kwargs)

    monkeypatch.setattr(scheduler, "wait", wait)
    monkeypatch.setattr(dispatch, "get_agent_scheduler", lambda *args, **kwargs: scheduler)
    call = ToolCall("wait-old-agent", "subagent_dispatch",
                    {"action": "status", "task_id": task_id, "wait": True, "timeout": 45})
    try:
        with ThreadPoolExecutor(1) as pool:
            service, result, provider, cancel = start(root, [call], pool)
            try:
                assert entered.wait(10)
                began = time.monotonic()
                events = stop(service, result)
                assert time.monotonic() - began < 4
                assert len(provider.requests) == 1
                assert any(e.type == "tool_call_result" and e.metadata.get("status") == "cancelled"
                           and e.metadata.get("execution_live") is False for e in events)
                assert not task_cancel[0].is_set()
                assert scheduler.get(task_id, **scope)["status"] == "running"
            finally:
                cancel.set()
                release.set()
        assert real_wait(task_id, timeout=5, **scope) == {"done": True}
    finally:
        release.set()
        scheduler.close(wait=True)


def test_stop_cancels_required_detached_and_handed_off_jobs(workspace):
    root = workspace
    entered = threading.Event()
    release_provider = threading.Event()
    calls = [
        shell_call(root, "required", background=True, no_timeout=True),
        shell_call(root, "detached", background=True, completion_mode="detached"),
        shell_call(root, "handoff"),
    ]

    class Provider(MediaProvider):
        def create(self, request):
            if self.requests:
                entered.set()
                assert release_provider.wait(18)
            return super().create(request)

    provider = Provider([ChatResponse(text="", tool_calls=calls)])
    with ThreadPoolExecutor(1) as pool:
        service, result, _, cancel = start(root, calls, pool, provider=provider)
        try:
            processes = [identity(root, label, role)
                         for label in ("required", "detached", "handoff") for role in ("tree", "child")]
            service.submit_guidance(USER, "run_stop_test", "继续其他工作", session_id=SESSION,
                                    guidance_id="handoff-for-stop", mode="interrupt")
            confirmation = eventually(lambda: next((
                event for event in service.run_snapshot(USER, "run_stop_test", session_id=SESSION)["events"]
                if event["type"] == "guidance_handoff" and event["metadata"]["status"] == "awaiting_confirmation"
            ), None))
            assert confirmation is not None
            assert service.choose_guidance_handoff(
                USER, "run_stop_test", "handoff-for-stop", confirmation["metadata"]["execution_id"],
                "background", source="web", session_id=SESSION,
            ) == {"ok": True}
            assert entered.wait(15)
            ack = service.cancel_run(USER, "run_stop_test", session_id=SESSION)
            assert ack["status"] == "stopping"
            # Do not unblock the Provider until *all* the owned work has exited.
            eventually(lambda: all(gone(process) for process in processes), seconds=9)
            release_provider.set()
            events = result.result(18)
            assert events[-1].metadata["status"] == "cancelled", events[-1].metadata
            assert len(provider.requests) == 2
            cards = CardStore(root, USER).raw_page("web", SESSION)
            snapshots = [card.raw_payload for card in cards if card.raw_kind == "tool_result"
                         and card.event_key is not None and card.event_key.startswith("shell-result:")]
            assert len(snapshots) == 3
            assert {card["execution"]["status"] for card in snapshots} == {"cancelled"}
            history = WebRunService(root).history(USER, SESSION)["integration_traces"][0]["tools"]
            assert len(history) == 3
            assert {tool["execution_id"] for tool in history} == {
                card["execution"]["original_execution_id"] for card in snapshots
            }
            assert {tool["status"] for tool in history} == {"cancelled"}
            for card in snapshots:
                result_data = card["result"]
                assert result_data["incomplete"] is True
                assert "observed " in (result_data.get("output") or "\n".join(result_data["output_tail"]))
        finally:
            release_provider.set()
            cancel.set()


def test_only_confirmed_independent_job_survives_the_owning_run(workspace, monkeypatch):
    root = workspace
    # CI may itself run in a Windows Job or without a Linux user manager.
    # Bypass host admission, keeping the real independent launch handshake.
    script = (
        f"import sys; sys.path.insert(0, {str(PROJECT)!r}); "
        "from run.tools import independent_shell as m; "
        "m._in_windows_job = lambda: False; raise SystemExit(m._run())"
    )
    monkeypatch.setattr(independent_shell, "_launch_command", lambda: (
        [sys.executable, "-I", "-c", script], independent_shell.detached_subprocess_kwargs(), "",
    ))

    def invoke(tool, arguments, **kwargs):
        if arguments.get("lifetime") != "independent":
            return execute_tool(tool, arguments, **kwargs)
        return run_shell(**arguments, context={
            **kwargs["context"], "cancel_event": kwargs["cancel_event"],
        })

    monkeypatch.setattr("run.tools.runtime.execute_tool", invoke)
    independent = shell_call(root, "independent", role="plain", background=True, lifetime="independent")
    active = shell_call(root, "managed", role="plain")
    provider = MediaProvider([
        ChatResponse(text="", tool_calls=[independent]),
        ChatResponse(text="", tool_calls=[active]),
    ])
    with ThreadPoolExecutor(1) as pool:
        service, result, _, cancel = start(root, [], pool, provider=provider)
        try:
            independent_identity = identity(root, "independent", "plain")
            managed_identity = identity(root, "managed", "plain")
            events = stop(service, result)
            launched = next(event.result["result"] for event in events
                            if event.type == "tool_call_result"
                            and event.result.get("result", {}).get("lifetime") == "independent")
            assert launched["ok"] and "job_id" not in launched
            assert len(provider.requests) == 2
            assert gone(managed_identity) and not gone(independent_identity)
            assert not list((root / "users" / USER / "runtime" / "background_jobs").glob("job_*.json"))
            (root / "independent.release").touch()
            eventually(lambda: gone(independent_identity))
        finally:
            cancel.set()


def test_stop_escalates_if_a_managed_shell_worker_cannot_respond(workspace):
    root = workspace
    active = shell_call(root, "stuck-worker", background=True, no_timeout=True)
    jobs = root / "users" / USER / "runtime" / "background_jobs"

    def read_job():
        for path in jobs.glob("job_*.json"):
            row = background_jobs.read_background_job(root, USER, path.stem)
            if row.get("worker_pid") and row.get("process_started_at"):
                return row

    with ThreadPoolExecutor(1) as pool:
        service, result, _, cancel = start(root, [active], pool)
        worker = None
        try:
            processes = [identity(root, "stuck-worker", role) for role in ("tree", "child")]
            job = eventually(read_job)
            assert job is not None
            with index_lock(root, USER):
                worker = psutil.Process(job["worker_pid"])
                assert process_identity_matches(process_snapshot(worker.pid),
                                                process_started_at=job["worker_started_at"]) is True
                worker.suspend()
            assert service.cancel_run(USER, "run_stop_test", session_id=SESSION)["status"] == "stopping"
            eventually(lambda: all(gone(process) for process in processes), seconds=7)
            current = background_jobs.read_background_job(root, USER, job["job_id"])
            assert current["status"] in {"cancelling", "cancelled"}
            assert current["cancel_requested"] is True
            assert current["run_stop_requested"] is True
            worker.resume()
            worker = None
            assert result.result(15)[-1].metadata["status"] == "cancelled"
            tools = WebRunService(root).history(USER, SESSION)["integration_traces"][0]["tools"]
            assert len(tools) == 1 and tools[0]["status"] == "cancelled"
            assert "observed stuck-worker" in tools[0]["result_text"]
        finally:
            if worker is not None:
                with suppress(psutil.NoSuchProcess):
                    worker.resume()
            cancel.set()
