from datetime import datetime, timezone
import json
import os
from pathlib import Path
import subprocess
import sys
import time

import pytest

from plugins.shell import process_runtime, tool
from run.tools import discover_tools, execute_tool, resolve_tool_timeout, validate_arguments
from run.tools import background_jobs, independent_shell
from run.tools.background_notifications import ShellInbox

ROOT = Path(__file__).resolve().parents[2]


@pytest.fixture
def work_root(tmp_path):
    (tmp_path / "users/alice").mkdir(parents=True)
    return tmp_path


def context(root, timeout=240):
    return {
        "root": str(root), "user": "alice", "source": "cli", "session_id": "s1",
        "tool_timeout": timeout, "shell_ownership": {"root_task_id": "root-1"},
    }


def until(read, predicate):
    deadline = time.monotonic() + 8
    while True:
        value = read()
        if predicate(value):
            return value
        assert time.monotonic() < deadline, value
        time.sleep(.03)


@pytest.mark.parametrize("arguments, expected", [
    ({}, 3600), ({"timeout": 86400}, 86400), ({"no_timeout": True}, None),
    ({"completion_mode": "detached"}, 3600),
])
def test_shell_budget_is_extended_only_by_explicit_request(tmp_path, monkeypatch, arguments, expected):
    monkeypatch.setattr(tool, "_start_background", lambda *a, **kw: {"timeout": kw["timeout"]})
    result = tool.run("version", background=True, context=context(tmp_path, 90000), **arguments)
    assert result["timeout"] == expected


@pytest.mark.parametrize("arguments", [
    {"timeout": 3601},
    {"no_timeout": True},
    {"background": True, "timeout": 86401},
    {"background": True, "no_timeout": True, "timeout": 60},
    {"background": True, "no_timeout": True, "completion_mode": "detached"},
    {"background": True, "timeout": 3601, "completion_mode": "detached"},
    {"lifetime": "independent"},
    {"lifetime": "independent", "background": True, "completion_mode": "required"},
])
def test_invalid_modes_do_not_start_a_command(tmp_path, monkeypatch, arguments):
    monkeypatch.setattr(tool, "_start_background", lambda *a, **kw: pytest.fail("unexpected start"))
    monkeypatch.setattr(tool, "_execute", lambda *a, **kw: pytest.fail("unexpected start"))
    with pytest.raises(ValueError):
        tool.run("version", context=context(tmp_path), **arguments)


def test_status_and_submission_watchdogs_are_not_the_job_budget():
    definition = discover_tools(ROOT, "alice").get("shell")
    for fields in ({"timeout": 86400}, {"no_timeout": True}, {"lifetime": "independent"}):
        args = {"command": "work", "background": True, **fields}
        validate_arguments(definition.input_schema, args)
        assert resolve_tool_timeout(definition, args, default_timeout=240) == 10
    status = {"action": "status", "wait": True, "timeout": 60}
    assert resolve_tool_timeout(definition, status, default_timeout=240) == 65


def test_tool_route_for_independent_does_not_register_a_managed_job(tmp_path, monkeypatch):
    received = []
    monkeypatch.setattr(process_runtime, "start_independent_shell", lambda *args, **kwargs: (
        received.append(kwargs) or {"pid": 123, "ok": True, "lifetime": "independent"}
    ))
    for requested, no_timeout, expected in ((None, False, 3600), (86400, False, 86400), (None, True, None)):
        result = tool.run("version", background=True, lifetime="independent",
                          context=context(tmp_path, 90000), timeout=requested, no_timeout=no_timeout)
        assert result["lifetime"] == "independent" and "job_id" not in result
        assert received[-1]["timeout"] == expected
    assert not (tmp_path / "users/alice/runtime/background_jobs").exists()
    assert ShellInbox(tmp_path, "alice", "cli", "s1", root_task_id="root-1").pending() == []


def test_heartbeat_requires_an_owner(tmp_path):
    ownerless = context(tmp_path)
    ownerless.pop("shell_ownership")
    with pytest.raises(ValueError, match="对话回合"):
        tool.run("version", background=True, no_timeout=True, context=ownerless)


def test_real_managed_worker_updates_heartbeat_without_extending_deadline(work_root, monkeypatch):
    tmp_path = work_root
    # The real subprocess reads the interval from the job record. Keep the
    # regression test short without adding a tool option or test-only worker mode.
    monkeypatch.setattr(background_jobs, "SHELL_HEARTBEAT_INTERVAL", .14)
    (tmp_path / "work.py").write_text(
        "from pathlib import Path\nimport os, time\n"
        "Path('env-checked').write_text(os.environ['ONLY_SHELL_TARGET'])\n"
        "end = time.monotonic() + 7\n"
        "while not Path('release').exists() and time.monotonic() < end:\n"
        "    time.sleep(.04)\n", "utf-8",
    )
    result = tool.run(
        f'"{sys.executable}" work.py', background=True, timeout=86400,
        env={"ONLY_SHELL_TARGET": "child-only"}, context=context(tmp_path),
    )
    assert result["status"] == "running", result
    jid = result["job_id"]
    read = lambda: background_jobs.read_background_job(tmp_path, "alice", jid)
    try:
        assert result["last_heartbeat_at"]
        assert result["timeout_seconds"] == 86400
        beat = until(read, lambda r: r["last_heartbeat_at"] != result["last_heartbeat_at"])
        assert beat["status"] == "running"
        assert beat["deadline_at"] == result["deadline_at"]
        assert "child-only" not in json.dumps(beat)
        assert (tmp_path / "env-checked").read_text("utf-8") == "child-only"
        assert ShellInbox(tmp_path, "alice", "cli", "s1", root_task_id="root-1").pending()[0]["job_id"] == jid
    finally:
        (tmp_path / "release").touch()
        assert until(read, lambda r: r["status"] in background_jobs.JOB_TERMINAL_STATUSES)["status"] == "completed"


def test_unlimited_through_real_isolated_tool_has_no_deadline_and_can_be_cancelled(work_root):
    tmp_path = work_root
    definition = discover_tools(ROOT, "alice").get("shell")
    (tmp_path / "work.py").write_text("import time\ntime.sleep(20)\n", "utf-8")
    result = execute_tool(
        definition, {"command": f'"{sys.executable}" work.py', "background": True, "no_timeout": True},
        context=context(tmp_path), timeout=240,
    )
    assert result["ok"] and result["status"] == "running", result
    jid = result["job_id"]
    try:
        assert result["deadline_at"] is None and result["timeout_seconds"] is None
        assert result["heartbeat_interval_seconds"] == 3600 and result["last_heartbeat_at"]
    finally:
        tool.run(action="cancel", job_id=jid, context=context(tmp_path))
        final = until(
            lambda: background_jobs.read_background_job(tmp_path, "alice", jid),
            lambda r: r["status"] in background_jobs.JOB_TERMINAL_STATUSES,
        )
        assert final["status"] == "cancelled" and not final["timeout_requested"]


def test_expired_heartbeat_checks_identity_and_stops_the_registered_job(work_root, monkeypatch):
    tmp_path = work_root
    jobs = background_jobs
    owner = context(tmp_path)
    record, _ = jobs.prepare_background_job(
        tmp_path, "alice", source=owner["source"], session_id=owner["session_id"],
        working_dir=str(tmp_path), shell_type="auto", command_digest="test",
        ownership=owner["shell_ownership"], heartbeat=True,
    )
    jid = record["job_id"]
    stamp = datetime.fromtimestamp(time.time() - 3700, timezone.utc).isoformat()
    record = jobs.update_background_job(tmp_path, "alice", jid, lambda r: {
        **r, "status": "running", "last_heartbeat_at": stamp,
        "pid": 42, "worker_pid": 43, "process_started_at": stamp, "worker_started_at": stamp,
    })
    assert jobs.background_reconcile_due(record)
    assert not jobs.background_reconcile_due({**record, "last_heartbeat_at": record["updated_at"]})
    stopped = []

    def snapshot(pid):
        return {"pid": pid, "exists": pid not in stopped, "process_started_at": stamp}

    def terminate(pid, *, expected_process_started_at, **_):
        assert expected_process_started_at == stamp
        stopped.append(pid)
        return True

    monkeypatch.setattr(jobs, "process_snapshot", snapshot)
    monkeypatch.setattr(jobs, "terminate_pid_tree", terminate)
    observed = jobs.reconcile_background_job(tmp_path, "alice", jid)
    assert observed["status"] == "running" and not stopped
    assert not jobs.background_reconcile_due(observed)
    jobs.update_background_job(tmp_path, "alice", jid, lambda r: {**r, "heartbeat_probe_at": stamp})
    final = jobs.reconcile_background_job(tmp_path, "alice", jid)
    assert stopped == [42, 43]
    assert final["status"] == "failed" and final["stop_reason"] == jobs.HEARTBEAT_LOST
    assert not final["timeout_requested"] and final["deadline_at"] is None


def test_linux_uses_a_separate_transient_service(monkeypatch):
    monkeypatch.setattr(sys, "platform", "linux")
    monkeypatch.setattr(os, "getuid", lambda: 1000, raising=False)
    monkeypatch.setattr(independent_shell.shutil, "which", lambda *a, **kw: "/usr/bin/systemd-run")
    argv, _, unit = independent_shell._launch_command()
    assert argv[0] == "/usr/bin/systemd-run" and {"--user", "--pipe"} <= set(argv)
    assert unit.endswith(".service") and f"--unit={unit}" in argv and "--scope" not in argv


@pytest.mark.parametrize("timeout", [1.0, None])
def test_independent_runner_outlives_launcher_and_owns_deadline(tmp_path, timeout):
    # Exercise real pipe handoff and OS processes. Bypass only the outer
    # platform-specific host admission check; CI itself may run inside a Job Object.
    helper = (
        f"import sys; sys.path.insert(0, {str(ROOT)!r}); "
        "from run.tools import independent_shell as m; "
        "m._in_windows_job = lambda: False; raise SystemExit(m._run())"
    )
    launcher = tmp_path / "launcher.py"
    launcher.write_text(
        f"import sys; sys.path.insert(0, {str(ROOT)!r})\n"
        "import json, os\nfrom pathlib import Path\n"
        "from run.tools import independent_shell as m\n"
        f"m._launch_command = lambda: ([sys.executable, '-I', '-c', {helper!r}], "
        "m.detached_subprocess_kwargs(), '')\n"
        "print(json.dumps(m.start_independent_shell([sys.executable, 'work.py'], cwd=Path.cwd(), "
        f"environment=dict(os.environ), timeout={timeout!r}, show_terminal=False, cancel_event=None)))\n",
        "utf-8",
    )
    (tmp_path / "work.py").write_text(
        "from pathlib import Path\nimport time\n"
        "Path('started').touch()\n"
        "end = time.monotonic() + 5\n"
        "while not Path('release').exists() and time.monotonic() < end:\n"
        "    time.sleep(.03)\n"
        "Path('finished').touch()\n", "utf-8",
    )
    started = subprocess.run(
        [sys.executable, str(launcher)], cwd=tmp_path, check=True, capture_output=True, timeout=9,
    )
    result = json.loads(started.stdout)
    assert result["ok"] and "job_id" not in result and result["timeout_seconds"] == timeout
    until((tmp_path / "started").exists, bool)
    if timeout is None:
        assert not (tmp_path / "finished").exists()
        (tmp_path / "release").touch()
        until((tmp_path / "finished").exists, bool)
    else:
        import psutil
        until(lambda: psutil.pid_exists(result["pid"]), lambda exists: not exists)
        assert not (tmp_path / "finished").exists()
