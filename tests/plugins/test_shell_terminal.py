"""Exercise the actual managed worker and a real console on both CI platforms."""
import json
import os
from pathlib import Path
import sys
import time

import pytest

from plugins.shell import tool
from run.tools import OutputTail, discover_tools, resolve_tool_timeout, validate_arguments
from run.tools.background_jobs import read_background_job


@pytest.fixture
def context(tmp_path):
    (tmp_path / "users/alice").mkdir(parents=True)
    (tmp_path / "users/bob").mkdir()
    return {"root": str(tmp_path), "user": "alice", "source": "cli", "session_id": "s1",
            "shell_ownership": {"root_task_id": "task-1"}, "tool_timeout": 30}


def start(context, body, **kwargs):
    Path(context["root"], "interactive.py").write_text(body, encoding="utf-8")
    result = tool.run(f'"{sys.executable}" -u interactive.py', background=True,
                      pty=True, context=context, **kwargs)
    assert result["ok"] and result["pty"], result
    assert "_terminal_control" not in result
    return result["job_id"]


def read_until(context, job, needle, cursor=0):
    deadline = time.monotonic() + 12
    output = ""
    while time.monotonic() < deadline:
        result = tool.run(action="read", job_id=job, context=context, cursor=cursor, wait=True, timeout=2)
        assert result["ok"] and not result["output_truncated"]
        assert "_terminal_control" not in result
        output += result["output"]
        cursor = result["next_cursor"]
        if needle in output:
            return output, result
        if result["status"] not in {"starting", "running"}:
            break
    pytest.fail(f"未观察到 {needle!r}：{output!r}")


def test_real_terminal_multiturn_input_resize_and_job_isolation(context):
    job = start(context, """
import os
assert all(os.isatty(i) for i in range(3))
if os.name != "nt":
    assert os.tcgetpgrp(0) == os.getpgrp()
print("ready", os.get_terminal_size().columns)
first = input("first: ")
second = input("second: ")
print("result=" + first + second, os.get_terminal_size().columns)
""", cols=91, rows=30)
    try:
        output, r = read_until(context, job, "first:")
        assert "ready 91" in output and r["next_sequence"] == 1
        assert r["possible_input_prompt"]
        assert "terminal_window" not in r
        for patch in ({"session_id": "s2"}, {"source": "web"}, {"user": "bob"},
                      {"shell_ownership": {"root_task_id": "task-2"}},
                      {"shell_ownership": {"root_task_id": "task-1", "owner_task_id": "child"}}):
            for action in ("read", "write", "resize"):
                with pytest.raises(KeyError):
                    tool.run(action=action, job_id=job, context={**context, **patch})
        changed = tool.run(action="resize", cols=83, rows=24, sequence=1, job_id=job, context=context)
        assert changed["ok"] and changed["cols"] == 83
        args = dict(job_id=job, context=context, stdin="你好\r", action="write")
        assert tool.run(sequence=2, **args)["next_sequence"] == 3
        duplicate = tool.run(sequence=2, **args)
        assert not duplicate["ok"] and duplicate["next_sequence"] == 3
        _, r = read_until(context, job, "second:", r["next_cursor"])
        assert tool.run(sequence=3, **args)["ok"]
        _, r = read_until(context, job, "result=你好你好 83", r["next_cursor"])
        status = tool.run(action="status", job_id=job, wait=True, timeout=2, context=context)
        assert status["job_succeeded"] and status["exit_code"] == 0
        assert status["output_tail_complete"] and "stderr_path" not in status
        record = read_background_job(Path(context["root"]), "alice", job)
        assert "_terminal_control" not in record
        assert "stdin" not in record
        end = tool.run(action="read", cursor=status["output_cursor"], job_id=job, context=context)
        assert end["output"] == "" and end["job_succeeded"]
        with pytest.raises(ValueError):
            tool.run(sequence=4, **args)
    finally:
        tool.run(action="cancel", job_id=job, context=context)


def test_silent_terminal_times_out_only_at_deadline(context):
    job = start(context, 'input("choice: ")', timeout=16)
    try:
        _, r = read_until(context, job, "choice:")
        result = tool.run(action="read", cursor=r["next_cursor"], job_id=job, context=context,
                          wait=True, timeout=11)
        assert result["wait_outcome"] == "timeout" and result["silent"]
        assert result["silent_seconds"] >= 10 and result["status"] == "running"
        assert result["deadline_at"] == r["deadline_at"] and not result["job_succeeded"]
        final = tool.run(action="status", wait=True, timeout=10, job_id=job, context=context)
        assert final["stop_reason"] == "background_timeout" and final["status"] == "failed"
    finally:
        tool.run(action="cancel", job_id=job, context=context)


def test_cancel_and_nonzero_exit(context):
    job = start(context, 'input("waiting: ")')
    try:
        read_until(context, job, "waiting:")
    finally:
        tool.run(action="cancel", job_id=job, context=context)
    assert tool.run(action="status", job_id=job, context=context, wait=True, timeout=5)["status"] == "cancelled"
    job = start(context, 'input("quit: ")\nraise SystemExit(7)')
    try:
        read_until(context, job, "quit:")
        tool.run(action="write", stdin="\r", sequence=1, job_id=job, context=context)
        final = tool.run(action="status", job_id=job, context=context, wait=True, timeout=5)
        assert final["exit_code"] == 7 and final["status"] == "failed"
    finally:
        tool.run(action="cancel", job_id=job, context=context)


@pytest.mark.skipif(os.name != "nt", reason="Windows PowerShell")
def test_powershell_read_host(context):
    r = tool.run("$v=Read-Host 'choose'; Write-Output ('selected=' + $v)", context=context,
                 shell_type="powershell", background=True, pty=True)
    job = r["job_id"]
    try:
        _, r = read_until(context, job, "choose:")
        tool.run(action="write", stdin="seven\r", sequence=1, job_id=job, context=context)
        read_until(context, job, "selected=seven", r["next_cursor"])
    finally:
        tool.run(action="cancel", job_id=job, context=context)


def test_output_window_handles_utf8_vt_and_bounded_history():
    tail = OutputTail(terminal=True)
    for byte in "中文\x1b[32m绿色\x1b[0m: ".encode():
        tail.feed("stdout", bytes([byte]))
    assert tail.activity()["terminal_window"] == "中文绿色: "
    tail.feed("stdout", b"x" * 9000)
    state = tail.activity()
    assert state["output_cursor"] == 9006 and len(state["terminal_window"]) == 8192
    assert len(json.dumps(state).encode()) < 128 * 1024


def test_terminal_contract_and_watchdog(context):
    definition = discover_tools(Path(__file__).resolve().parents[2], "alice").get("shell")
    args = {"action": "read", "cursor": 1, "wait": True, "timeout": 60, "job_id": "job_example"}
    validate_arguments(definition.input_schema, args)
    assert resolve_tool_timeout(definition, args, default_timeout=10) == 65
    for options in ({"background": False}, {"lifetime": "independent"}, {"cols": 0},
                    {"show_terminal": True}, {"completion_mode": "detached"}, {"stdin": "x"}):
        with pytest.raises(ValueError):
            tool.run("exit", context=context, pty=True, **{"background": True, **options})


def test_long_terminal_output_keeps_recent_prompt_and_marks_loss(context):
    job = start(context, 'print("x" * 24000)\ninput("tail-choice: ")\nprint("finished")')
    try:
        deadline = time.monotonic() + 12
        while True:
            result = tool.run(action="read", cursor=0, context=context, job_id=job)
            if "tail-choice:" in result["output"]:
                break
            assert time.monotonic() < deadline, result["status"]
            time.sleep(0.1)
        assert result["output_truncated"] and len(result["output"]) <= 8192
        assert result["next_cursor"] > 8192
        with pytest.raises(ValueError):
            tool.run(action="read", cursor=10**9, context=context, job_id=job)
        with pytest.raises(ValueError):
            tool.run(action="write", context=context, job_id=job, sequence=1, stdin="x" * 8193)
        assert tool.run(action="write", context=context, job_id=job, sequence=1, stdin="\r")["ok"]
        read_until(context, job, "finished", result["next_cursor"])
    finally:
        tool.run(action="cancel", job_id=job, context=context)


def test_pipe_job_is_not_a_terminal_and_silence_is_only_an_observation(context):
    from run.tools.background_jobs import public_background_job

    status = public_background_job({"status": "running", "last_output_at": time.time() - 30})
    assert status["silent"] and status["status"] == "running" and "next_sequence" not in status
    job = tool.run(f'"{sys.executable}" -c "import time; time.sleep(20)"',
                   background=True, context=context)["job_id"]
    try:
        with pytest.raises(ValueError, match="非 PTY"):
            tool.run(action="write", job_id=job, context=context, stdin="y\r", sequence=1)
    finally:
        tool.run(action="cancel", job_id=job, context=context)
