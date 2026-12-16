"""Verify that a required PTY still lets the model respond to a live prompt."""
from pathlib import Path
import re
import sys
import shutil

from run.agents import AgentRunner
from tests.agents.test_general_worker import OUTPUT, workspace  # noqa: F401
from tests.agents.test_subagent_continuation import Provider as ChildProvider

from run.tools import discover_tools
from tests.cards.test_runtime import call, response, root, run  # noqa: F401


def test_required_terminal_can_read_and_reply_before_completion(root):
    shell = discover_tools(Path(__file__).resolve().parents[2], "alice").get("shell")
    (root / "question.py").write_text(
        "value = input('test-choice: ')\nprint('accepted=' + value)\n", "utf-8",
    )
    requests = []

    class Provider:
        def create(self, request):
            text = request.model_dump_json()
            requests.append(text)
            assert "_terminal_control" not in text
            if len(requests) == 1:
                args = {"command": f'"{sys.executable}" -u question.py', "pty": True,
                        "background": True, "timeout": 20}
            elif len(requests) in {2, 3}:
                match = re.search(r"job_[a-f0-9]{32}", text)
                assert match, text[-1500:]
                if len(requests) == 2:
                    args = {"action": "read", "job_id": match.group(), "wait": True, "timeout": 6}
                else:
                    assert "test-choice:" in text and "next_sequence" in text
                    args = {"action": "write", "stdin": "blue\r", "sequence": 1, "job_id": match.group()}
            else:
                return response(request, "received" if "accepted=blue" in text else "pending")
            return response(request, "", [call("shell", f"callid_{len(requests)}", **args)])

    events = list(run(root, Provider(), tools=[shell]))
    assert events[-1].metadata["status"] == "completed"
    assert "accepted=blue" in requests[-1]
    assert len([e for e in events if e.type == "tool_call_start"]) == 3


def test_child_owns_live_terminal_through_completion(workspace):
    directory, config = workspace
    shell = directory / "plugins/shell"
    shell.mkdir()
    for name in ("SKILL.md", "plugin.yaml"):
        shutil.copy2(Path(__file__).resolve().parents[2] / "plugins/shell" / name, shell / name)
    (shell / "tool.py").write_text("from plugins.shell.tool import run\n", "utf-8")
    (directory / "child.py").write_text("print('child-got=' + input('child-choice: '))\n", "utf-8")

    def step(request):
        text = request.model_dump_json()
        match = re.search(r"job_[a-f0-9]{32}", text)
        assert match and "_terminal_control" not in text
        if "child-choice:" not in text:
            return [call("shell", "callid_read", action="read", job_id=match.group(), wait=True, timeout=6)]
        return [call("shell", "callid_write", action="write", job_id=match.group(), sequence=1, stdin="ok\r")]

    provider = ChildProvider([
        [call("shell", "callid_run", command=f'"{sys.executable}" -u child.py',
              pty=True, background=True, timeout=20)],
        step, step, OUTPUT, OUTPUT,
    ])
    runner = AgentRunner(directory, "alice", config=config, provider_factory=lambda _: provider)
    result = runner.run("general_worker", {"task": "work"}, source="web", session_id="s1", task_id="child-pty")
    assert result.data == OUTPUT
    assert "child-got=ok" in provider.requests[-1].model_dump_json()
