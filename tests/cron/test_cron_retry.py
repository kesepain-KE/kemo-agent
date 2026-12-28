from concurrent.futures import Future, ThreadPoolExecutor
from datetime import datetime, timedelta
import json
from pathlib import Path
from threading import Event
from types import SimpleNamespace

import pytest

from cron.attempt import AttemptOutcome
from cron.executor import cancel_user_task, execute_cron_task
from cron.history import retry_statistics
from cron.scheduler import CronScheduler, recover_all
from message.plugin import FileMessageTransport, MessagePluginConfig
from message.transport import TransportRegistry
from plugins.task_time.tool import run as task_time
from provider.protocol.enums import IncompleteReason, ResponseStatus
from provider.protocol.models import IncompleteDetails, KemoResponse
from provider.schema import ProviderError
from run.agents import AgentTimeoutError
from run.engine import handle_request
from run.infra import EngineError, LogStore
from run.retry.policy import FailureView, should_retry_new_run
from run.scheduler import BEIJING, CRON_RETRY_DEFAULTS, CronConflictError, CronError, CronStore, normalize_task
from run.tools import ToolRegistry, ToolRuntime
from tests.cards.test_runtime import call, definition, response, root
from tests.cards.test_runtime_completion import eventually
from tests.message.test_message_runtime import _write_file_plugin


class TimeoutEvent(Event):
    stop_reason = "timeout"


def new_task(root, *, user="alice", **fields):
    options = {
        "title": "隔离重试测试", "prompt": "输出测试结果", "user": user,
        "type": "recurring", "interval_seconds": 60, "retry_max_retries": 2,
        "next_run_at": (datetime.now(BEIJING) - timedelta(minutes=1)).isoformat(),
    }
    return CronStore(root, user).create(normalize_task(**{**options, **fields}))


def make_due(store, task_id):
    return store.update(task_id, lambda task: {
        **task, "retry_at": (datetime.now(BEIJING) - timedelta(minutes=1)).isoformat(),
    })


def transient():
    return ProviderError("测试连接故障", category="transport_error", status_code=503)


def test_retry_scan_preserves_occurrence_and_starts_a_new_session(root, monkeypatch):
    task = new_task(root)
    store = CronStore(root, "alice")
    task_id = task["task_id"]
    requests = []
    sessions = []

    class Provider:
        def create(self, request):
            requests.append(request)
            if len(requests) == 1:
                raise transient()
            return response(request, "已完成隔离测试")

    def capture(request, **kwargs):
        sessions.append(request["session_id"])
        return handle_request(request, **kwargs)

    monkeypatch.setattr("cron.executor.handle_request", capture)
    scheduler = CronScheduler(root, provider_factory=lambda _: Provider())
    assert scheduler.scan_once() == 1
    waiting = store.read(task_id)
    assert waiting["status"] == "retry_wait"
    assert waiting["next_run_at"] == task["next_run_at"]
    assert waiting["retry_attempts"] == waiting["successful_runs"] == 0
    assert datetime.fromisoformat(waiting["retry_at"]) - datetime.fromisoformat(waiting["latest_run_at"]) == timedelta(seconds=60)
    assert waiting["last_failure"]["status_code"] == 503
    assert waiting["last_failure"]["retryable_origin"] == "inner_budget"
    assert scheduler.scan_once() == 0
    with pytest.raises(CronConflictError):
        execute_cron_task(root=root, user="alice", task_id=task_id)

    make_due(store, task_id)
    assert recover_all(root) == []
    assert CronScheduler(root, provider_factory=lambda _: Provider()).scan_once() == 1
    saved = store.read(task_id)
    assert saved["status"] == "enabled"
    assert saved["occurrence_id"] == waiting["occurrence_id"]
    assert saved["attempt_id"] != waiting["attempt_id"]
    assert len(set(sessions)) == len({req.request_id for req in requests}) == 2
    assert saved["successful_runs"] == 1 and saved["retry_attempts"] == 0 and not saved["retry_at"]
    assert datetime.fromisoformat(saved["next_run_at"]) - datetime.fromisoformat(saved["latest_run_at"]) == timedelta(seconds=60)

    history = task_time("history", task_id=task_id, context={"root": str(root), "user": "alice"})
    attempts = history["occurrences"][0]["attempts"]
    assert [(run["run_attempt"], run["status"]) for run in attempts] == [(1, "retry_wait"), (2, "success")]
    assert [run["attempt_id"] for run in attempts] == [waiting["attempt_id"], saved["attempt_id"]]
    assert retry_statistics(history["runs"]) == {
        "sample_size": 2, "retry_attempts": 1, "timeout_retries": 0, "retry_success_rate": 100.0,
    }


def test_backoff_cap_and_terminal_failure_do_not_consume_success(root):
    task = new_task(root, type="once", interval_seconds=None, retry_max_retries=3,
                    retry_initial_seconds=3, retry_max_seconds=5)
    store = CronStore(root, "alice")

    def unavailable(_):
        raise transient()

    def execute():
        return execute_cron_task(root=root, user="alice", task_id=task["task_id"],
                                 provider_factory=unavailable)

    for i, delay in enumerate((3, 5, 5)):
        waiting = execute()
        fail_time = datetime.fromisoformat(waiting["latest_run_at"])
        assert waiting["status"] == "retry_wait" and waiting["retry_attempts"] == i
        assert datetime.fromisoformat(waiting["retry_at"]) == fail_time + timedelta(seconds=delay)
        make_due(store, task["task_id"])
    failed = execute()
    assert failed["status"] == "failed" and failed["retry_at"] == "" and failed["next_run_at"] == ""
    assert failed["successful_runs"] == 0 and failed["retry_attempts"] == 3
    assert failed["last_failure"]["retry_exhausted"]
    logs = LogStore(root).list_cron_for_task("alice", task["task_id"])
    assert [run["status"] for run in logs] == ["failed", "retry_wait", "retry_wait", "retry_wait"]
    assert len({run["occurrence_id"] for run in logs}) == 1
    assert len({run["attempt_id"] for run in logs}) == 4
    assert retry_statistics(logs)["retry_success_rate"] == 0


@pytest.mark.parametrize(("failure", "expected"), [
    (FailureView(category="connection_error"), True),
    (FailureView(status_code=408), True),
    (FailureView(status_code=429), True),
    (FailureView(status_code=502), True),
    (FailureView(status_code=401), False),
    (FailureView(status_code=403), False),
    (FailureView(status_code=503, retryable=False, retryable_origin="declared"), False),
    (FailureView(status_code=503, retryable=False, retryable_origin="inner_budget", budget_exhausted=True), True),
    (FailureView(status_code=503, budget_exhausted=True), False),
    (FailureView(status_code=503, code="context_length_exceeded"), False),
    (FailureView(status_code=503, incomplete_reason="output_truncated"), False),
    (FailureView(status_code=503, category="protocol_error"), False),
    (FailureView(status_code=503, cancelled=True), False),
    (FailureView(category="provider_incomplete", code="missing_final_answer"), False),
    (FailureView(category="transport_error", code="missing_final_answer"), True),
    (FailureView(retryable=True), False),
])
def test_new_attempt_requires_transient_failure_evidence(failure, expected):
    assert should_retry_new_run(failure) is expected


def test_sync_provider_error_keeps_safe_retry_evidence(root):
    request_ids = []

    class Provider:
        def create(self, request):
            request_ids.append(request.request_id)
            raise ProviderError("测试上游故障", category="upstream_error", status_code=503,
                                retryable=False, retry_after_ms=200, body={"private": "never copy"})

    with pytest.raises(EngineError) as caught:
        handle_request({"user": "alice", "source": "web", "session_id": "s1", "prompt": "test"},
                       root=root, provider_factory=lambda _: Provider())
    error = caught.value
    failure = error.failure
    assert failure is not None
    assert error.failed_request_id == request_ids[0] and error.terminal_event == "error"
    assert not error.partial_response and not failure.budget_exhausted
    assert (failure.category, failure.phase, failure.status_code) == ("upstream_error", "provider", 503)
    assert failure.retry_after_ms == 200 and failure.retryable is False
    assert "never copy" not in repr(error.__dict__)


def test_unconfirmed_delivery_blocks_retry_even_after_transient_failure(root, monkeypatch):
    task = new_task(root)
    calls = []
    requests = []

    def send(*args, **kwargs):
        calls.append(kwargs)
        return {"ok": False, "error": {"code": "send_unconfirmed", "retryable": False}}

    class Provider:
        def create(self, request):
            requests.append(request.request_id)
            if len(requests) == 1:
                return response(request, "", [call("external_message")])
            raise transient()

    monkeypatch.setattr("run.tools.runtime.execute_tool", send)
    registry = ToolRegistry({"external_message": definition(root, send, name="external_message")})
    result = execute_cron_task(root=root, user="alice", task_id=task["task_id"],
                               provider_factory=lambda _: Provider(), tool_registry_factory=lambda *_: registry)
    assert len(calls) == 1
    assert result["status"] == "failed" and result["retry_at"] == ""
    assert result["last_failure"]["code"] == "send_unconfirmed"
    assert result["successful_runs"] == 0


def test_timeout_while_reading_a_tool_batch_keeps_queued_delivery_receipt(root, monkeypatch):
    task = new_task(root, retry_on_timeout=True)
    requests = []

    def send(*args, **kwargs):
        return {"ok": False, "error": {"code": "send_unconfirmed", "retryable": False}}

    def wait_for_result(runtime, ids):
        for execution_id in ids:
            assert runtime.wait_for_initial_result(execution_id, timeout=5) == "failed"

    def handle(request, *, cancel_event: Event, event_callback, **kwargs):
        def observe(event):
            event_callback(event)
            if event.type == "tool_call_start":
                setattr(cancel_event, "stop_reason", "timeout")
                cancel_event.set()

        return handle_request(request, cancel_event=cancel_event, event_callback=observe, **kwargs)

    class Provider:
        def create(self, request):
            requests.append(request.request_id)
            return response(request, "", [call("external_message")]) if len(requests) == 1 else response(request)

    monkeypatch.setattr("run.tools.runtime.execute_tool", send)
    monkeypatch.setattr(ToolRuntime, "handoff", wait_for_result)
    monkeypatch.setattr("cron.executor.handle_request", handle)
    registry = ToolRegistry({"external_message": definition(root, send, name="external_message")})
    result = execute_cron_task(root=root, user="alice", task_id=task["task_id"],
                               provider_factory=lambda _: Provider(), tool_registry_factory=lambda *_: registry)
    assert len(requests) == 1
    assert result["status"] == "timed_out" and not result["retry_at"]
    assert result["last_failure"]["code"] == "send_unconfirmed"


def test_partial_missing_answer_stays_paused_until_user_confirmation(root, monkeypatch):
    task = new_task(root)
    entered, release, exited = Event(), Event(), Event()
    requests = []

    def execute(*args, **kwargs):
        entered.set()
        try:
            assert release.wait(15)
            return {"ok": True}
        finally:
            exited.set()

    class Provider:
        def create(self, request):
            requests.append(request.request_id)
            if len(requests) == 1:
                return response(request, "", [call(
                    "shell", action="run", command="test-only", background=True, completion_mode="detached",
                )])
            return KemoResponse(
                request_id=request.request_id, model=request.model, status=ResponseStatus.INCOMPLETE, output=[],
                incomplete_details=IncompleteDetails(reason=IncompleteReason.EMPTY_OUTPUT),
            )

    monkeypatch.setattr("run.tools.runtime.execute_tool", execute)
    registry = ToolRegistry({"shell": definition(root, execute, name="shell")})
    try:
        result = execute_cron_task(root=root, user="alice", task_id=task["task_id"],
                                   provider_factory=lambda _: Provider(), tool_registry_factory=lambda *_: registry)
        assert entered.is_set() and not exited.is_set() and len(requests) == 2
        assert result["status"] == "paused" and result["last_stop_reason"] == "interrupted_pending_confirmation"
        assert result["successful_runs"] == 0 and not result["retry_at"]
        assert result["last_failure"]["status"] == "partial"
        assert result["last_failure"]["code"] == "missing_final_answer"
        assert CronScheduler(root, provider_factory=lambda _: Provider()).scan_once() == 0
        assert LogStore(root).list_cron_for_task("alice", task["task_id"])[0]["status"] == "partial"
    finally:
        release.set()
        if entered.is_set():
            assert exited.wait(5)


@pytest.mark.parametrize(("case", "status"), [
    ("cron_timeout", "timed_out"), ("tool_timeout", "failed"), ("worker_exit", "failed"),
    ("validation_failure", "retry_wait"),
])
def test_isolated_outbound_failure_retries_only_if_delivery_did_not_start(root, case, status):
    task = new_task(root, retry_on_timeout=True, timeout=30)
    if case == "tool_timeout":
        config_path = root / "config" / "global_config.yaml"
        config = json.loads(config_path.read_text(encoding="utf-8"))
        config_path.write_text(json.dumps({**config, "tools": {"timeout": 3}}), encoding="utf-8")
    directory = _write_file_plugin(root)
    (directory / "output.py").write_text(
        "from pathlib import Path\nimport os\nimport time\n"
        "def send(message):\n"
        "    with Path(__file__).with_name('sent.txt').open('a', encoding='utf-8') as file:\n"
        "        file.write('sent\\n')\n"
        + ("    os._exit(0)\n" if case == "worker_exit" else "    time.sleep(60)\n"),
        encoding="utf-8",
    )
    sent = directory / "sent.txt"
    transport = FileMessageTransport(MessagePluginConfig.load(root, directory))
    registry = TransportRegistry()
    registered = registry.register(transport, transport.config.policy())
    plugin_dir = Path(__file__).resolve().parents[2] / "plugins" / "external_message"
    tool = definition(plugin_dir, None, name="external_message")
    from run.tools.contracts import ToolAnnotations
    tool.execution_mode = "process"
    tool.annotations = ToolAnnotations(outbound=True)
    stopped = TimeoutEvent()
    requests = []

    class Provider:
        def create(self, request):
            requests.append(request.request_id)
            if len(requests) == 1:
                return response(request, "", [call(
                    "external_message", action="send_message", platform="filedemo", target="test", chat_type="private",
                    message=" " if case == "validation_failure" else "test only",
                )])
            raise transient()

    transport.start(lambda *_: None, lambda *_: None)
    registered.state = "running"
    try:
        with ThreadPoolExecutor(max_workers=1) as pool:
            future = pool.submit(
                execute_cron_task, root=root, user="alice", task_id=task["task_id"],
                provider_factory=lambda _: Provider(), tool_registry_factory=lambda *_: ToolRegistry({tool.name: tool}),
                transport_registry=registry, cancel_event=stopped,
            )
            if case == "cron_timeout":
                try:
                    eventually(sent.is_file)
                finally:
                    stopped.set()
            result = future.result(timeout=35)
    finally:
        transport.stop()

    assert result["status"] == status and result["successful_runs"] == 0
    if case == "validation_failure":
        assert not sent.exists() and result["retry_at"]
        assert result["last_failure"]["category"] == "transport_error"
    else:
        assert sent.read_text(encoding="utf-8") == "sent\n" and not result["retry_at"]
        assert result["last_failure"]["code"] == "send_unconfirmed"
        assert CronScheduler(root, provider_factory=lambda _: Provider()).scan_once() == 0


def test_subagent_timeout_waits_for_exit_and_retry_uses_a_new_task_id(root, monkeypatch):
    task = new_task(root, exec_mode="subagent", retry_on_timeout=True,
                    prompt=json.dumps({"subagent": "test", "input": {}}))
    store = CronStore(root, "alice")
    completion, entered = Future(), Event()
    seen = []

    def run(*args, task_id, **kwargs):
        seen.append(task_id)
        if len(seen) == 1:
            entered.set()
            raise AgentTimeoutError("test", process_terminated=False, completion_future=completion)

    monkeypatch.setattr("cron.executor.AgentRunner", lambda *args, **kw: SimpleNamespace(run=run))
    params = {"root": root, "user": "alice", "task_id": task["task_id"]}
    with ThreadPoolExecutor(max_workers=1) as pool:
        future = pool.submit(execute_cron_task, **params)
        try:
            assert entered.wait(5)
            assert store.read(task["task_id"])["status"] == "running"
            assert not future.done()
            with pytest.raises(CronConflictError):
                execute_cron_task(**params)
        finally:
            completion.set_result(None)
        assert future.result(timeout=5)["status"] == "retry_wait"

    make_due(store, task["task_id"])
    assert execute_cron_task(**params)["status"] == "enabled"
    assert len(set(seen)) == 2
    assert retry_statistics(LogStore(root).list_cron("alice"))["timeout_retries"] == 1


@pytest.mark.parametrize(("case", "expected"), [
    ("timeout", "retry_wait"), ("declared_failure", "timed_out"), ("cancel", "cancelled"),
])
def test_timeout_policy_never_overrides_user_cancel_or_explicit_do_not_retry(root, monkeypatch, case, expected):
    task = new_task(root, retry_on_timeout=True, timeout=1)
    stopped = Event()
    release = Event()

    def handle(request, *, cancel_event, **kwargs):
        assert cancel_event.wait(5)
        stopped.set()
        assert release.wait(5)
        if case == "declared_failure":
            raise ProviderError("no retry", category="upstream_error", status_code=503, retryable=False)
        return {"status": "completed"}

    monkeypatch.setattr("cron.executor.handle_request", handle)
    with ThreadPoolExecutor(max_workers=1) as pool:
        future = pool.submit(execute_cron_task, root=root, user="alice", task_id=task["task_id"])
        try:
            assert stopped.wait(5)
            if case == "cancel":
                current, requested = cancel_user_task(root, "alice", task["task_id"])
                assert requested and current["status"] == "running"
        finally:
            release.set()
        saved = future.result(timeout=5)
    assert saved["status"] == expected and saved["successful_runs"] == 0
    if case == "declared_failure":
        assert saved["last_failure"]["retryable_origin"] == "declared"


def test_due_retry_keeps_budget_when_capacity_is_occupied(root, monkeypatch):
    first = new_task(root, retry_max_retries=0)
    retry = new_task(root)
    store = CronStore(root, "alice")

    def failure(_):
        raise transient()

    execute_cron_task(root=root, user="alice", task_id=retry["task_id"], provider_factory=failure)
    waiting = make_due(store, retry["task_id"])
    started, release, finished = Event(), Event(), Event()

    def run(*args, **kwargs):
        started.set()
        assert release.wait(5)
        return {"status": "completed"}

    monkeypatch.setattr("cron.executor.handle_request", run)
    scheduler = CronScheduler(root, poll_interval=60, config={
        "provider_runtime": {"max_concurrent_requests": 1}, "cron": {"avoid_congestion": False},
    }, on_task_executed=lambda *_: finished.set())
    try:
        scheduler.start()
        assert started.wait(5)
        assert store.read(first["task_id"])["status"] == "running"
        assert scheduler.scan_once() == 0
        assert store.read(retry["task_id"]) == waiting
        assert len(LogStore(root).list_cron_for_task("alice", retry["task_id"])) == 1
    finally:
        release.set()
        finished.wait(5)
        scheduler.stop()


def test_old_attempt_cannot_overwrite_new_generation_or_found_success(root, monkeypatch):
    task = new_task(root)
    store = CronStore(root, "alice")
    task_id = task["task_id"]
    other_attempt_id = "e" * 32

    def replace_generation(*args, **kwargs):
        store.update(task_id, lambda current: {**current, "attempt_id": other_attempt_id})
        return {"status": "completed"}

    monkeypatch.setattr("cron.executor.handle_request", replace_generation)
    with pytest.raises(CronError, match="执行代际"):
        execute_cron_task(root=root, user="alice", task_id=task_id)
    current = store.read(task_id)
    assert current["attempt_id"] == other_attempt_id and current["status"] == "running"
    assert not LogStore(root).list_cron_for_task("alice", task_id)


def test_startup_migrates_old_tasks_after_backup_and_never_replays_unknown_execution(root):
    fixtures = {}
    for state in ("enabled", "failed", "timed_out", "running"):
        task = normalize_task(title=state, prompt="test", user="alice", type="daily", time="06:00",
                              next_run_at="2035-01-01T06:00:00+08:00", status=state)
        path = root / "users" / "alice" / "task_cron" / f"{task['task_id']}.json"
        path.parent.mkdir(exist_ok=True)
        old = {key: value for key, value in task.items()
               if key not in {"schema_version", "retry_attempts", "retry_at", *CRON_RETRY_DEFAULTS}}
        path.write_text(json.dumps(old), encoding="utf-8")
        fixtures[state] = (path, old)
    store = CronStore(root, "alice")
    assert recover_all(root) == [fixtures["running"][1]["task_id"]]
    for state, (path, old) in fixtures.items():
        assert (path.parent / ".before-v2" / path.name).read_bytes() == json.dumps(old).encode()
        saved = store.read(old["task_id"])
        assert saved["schema_version"] == 2 and saved["retry_max_retries"] == 0 and not saved["retry_at"]
        if state == "running":
            assert saved["status"] == "paused" and saved["last_stop_reason"] == "interrupted_pending_confirmation"
            assert not saved["next_run_at"]
        else:
            assert (saved["status"], saved["next_run_at"]) == (state, old["next_run_at"])
    assert CronScheduler(root).scan_once() == 0


@pytest.mark.parametrize("fields", [
    pytest.param(None, id="invalid-utf8"),
    pytest.param({"status": []}, id="invalid-v2-status"),
    pytest.param({"schema_version": 1, "status": []}, id="invalid-legacy-status"),
    pytest.param({"schema_version": 1, "successful_runs": "invalid"}, id="invalid-legacy-count"),
    pytest.param({"schema_version": 1, "type": "daily", "times": [[]]}, id="invalid-legacy-times"),
    pytest.param({"next_run_at": "9999-12-31T23:59:59+00:00"}, id="time-overflow"),
])
def test_startup_skips_corrupt_definition_and_recovers_other_tasks(root, caplog, fields):
    task = new_task(root, status="running")
    other = new_task(root, user="bob", status="running")
    path = root / "users" / "alice" / "task_cron" / "cron_00000000.json"
    data = bytes([255]) if fields is None else json.dumps({**task, "task_id": path.stem, **fields}).encode("utf-8")
    path.write_bytes(data)

    assert set(recover_all(root)) == {task["task_id"], other["task_id"]}
    assert path.read_bytes() == data
    assert "alice/cron_00000000" in caplog.text
    store = CronStore(root, "alice")
    with pytest.raises(CronError):
        store.read(path.stem)
    saved, = store.list_tasks()
    assert saved["task_id"] == task["task_id"]
    assert saved["status"] == "paused" and saved["last_stop_reason"] == "interrupted_pending_confirmation"


def test_startup_recovers_other_users_after_write_failure(root, caplog):
    blocked = new_task(root, status="running")
    path = root / "users" / "alice" / "task_cron" / f"{blocked['task_id']}.json"
    path.with_suffix(".tmp").mkdir()
    before = path.read_bytes()
    same_user = new_task(root, status="running")
    healthy = new_task(root, user="bob", status="running")

    assert set(recover_all(root)) == {same_user["task_id"], healthy["task_id"]}
    assert path.read_bytes() == before
    assert f"alice/{blocked['task_id']}" in caplog.text
    saved = CronStore(root, "bob").read(healthy["task_id"])
    assert saved["status"] == "paused" and saved["last_stop_reason"] == "interrupted_pending_confirmation"


@pytest.mark.parametrize(("outcome", "task", "expected"), [
    (AttemptOutcome("failed", FailureView(category="transport_error")),
     {"retry_on_timeout": False}, True),
    (AttemptOutcome("failed", FailureView(status_code=401, category="auth_error")),
     {"retry_on_timeout": False}, False),
    (AttemptOutcome("failed", FailureView(category="transport_error"), unconfirmed=True),
     {"retry_on_timeout": False}, False),
    (AttemptOutcome("cancelled", FailureView(category="cancelled", cancelled=True)),
     {"retry_on_timeout": False}, False),
    (AttemptOutcome("failed", FailureView(category="delivery", code="send_unconfirmed")),
     {"retry_on_timeout": False}, False),
    (AttemptOutcome("failed", FailureView(code="stop_exit_unconfirmed")),
     {"retry_on_timeout": False}, False),
    (AttemptOutcome("timed_out", FailureView(category="timeout"), reason="timeout"),
     {"retry_on_timeout": True}, True),
    (AttemptOutcome("timed_out", FailureView(category="timeout"), reason="timeout"),
     {"retry_on_timeout": False}, False),
    (AttemptOutcome("partial", FailureView(category="transport_error")),
     {"retry_on_timeout": True}, False),
    (AttemptOutcome("failed", FailureView(category="provider_incomplete", code="missing_final_answer")),
     {"retry_on_timeout": True}, False),
])
def test_attempt_outcome_can_retry_boundaries(outcome, task, expected):
    assert outcome.can_retry(task) is expected
