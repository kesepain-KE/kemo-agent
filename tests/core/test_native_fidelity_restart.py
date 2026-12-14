"""A killed owner can resume a known, idempotent user-decision wait."""
from __future__ import annotations

import json
from pathlib import Path
import subprocess
import sys
import time
from unittest.mock import patch

from run.cards import CardStore, IntegrationStore
from run.engine import iter_request_events
from run.tools.user_decisions import DecisionStore
from tests.cards.test_user_decisions import QUESTION, registry
from tests.core.test_automatic_chat_runtime import workspace
from tests.provider.test_chat_profiles import response


def _run(root, endpoint, **rest):
    with patch("urllib.request.urlopen", side_effect=endpoint):
        return list(iter_request_events({
            "user": "alice", "source": "web", "session_id": "native-restart", "prompt": "Choose DB",
            "run_id": "run_native_restart", **rest,
        }, root=root, tool_registry_factory=lambda *_: registry(root)))


def run_first_process(root):
    def endpoint(*_, **__):
        return response({"reasoning_content": "SYNTHETIC_DECISION_CONTEXT", "tool_calls": [{
            "index": 0, "id": "call_native_decide", "type": "function",
            "function": {"name": "user_decision", "arguments": json.dumps(QUESTION)},
        }]}, stream=False, tool=True)
    _run(Path(root), endpoint)


def test_dead_owner_recovers_scoped_native_batch_without_redispatching_question(tmp_path):
    cfg = workspace(tmp_path, "deepseek-flash")
    cfg["provider"]["kemo_context_fidelity"] = True
    cfg["interactive_decisions"] = {"enabled": True}
    cfg["todo"] = {"enabled": False}
    for path in (tmp_path / "config/global_config.yaml", tmp_path / "users/alice/user_config.yaml"):
        path.write_text(json.dumps(cfg), encoding="utf-8")
    store = CardStore(tmp_path, "alice")
    decisions = DecisionStore(store)
    child = subprocess.Popen([
        sys.executable, "-c",
        "import sys; from tests.core.test_native_fidelity_restart import run_first_process; "
        "run_first_process(sys.argv[1])", str(tmp_path),
    ], stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    try:
        started = time.monotonic()
        while time.monotonic() - started < 15:
            if child.poll() is not None:
                pytest_result = child.communicate()
                raise AssertionError(pytest_result)
            if store.session("web", "native-restart") is not None:
                items = decisions.list("web", "native-restart")
                if items:
                    question = items[0]
                    break
            time.sleep(.03)
        else:
            raise AssertionError("child never persisted a resumable decision")
    finally:
        if child.poll() is None:
            child.kill()
        child.communicate(timeout=8)
    integration_id = question["integration_id"]
    assert IntegrationStore(store, "web", "native-restart", "new").recover_interrupted() == []
    decisions.settle("web", "native-restart", question["decision_id"], status="answered", option_id="pg")
    calls = []

    def after_restart(req, **_):
        messages = json.loads(req.data)["messages"]
        calls.append(messages)
        assistant = next(i for i in messages if i.get("tool_calls"))
        tool = next(i for i in messages if i.get("tool_call_id") == "call_native_decide")
        assert assistant["reasoning_content"] == "SYNTHETIC_DECISION_CONTEXT"
        assert assistant["tool_calls"][0]["id"] == "call_native_decide"
        assert "PostgreSQL" in tool["content"]
        return response({"content": "Decision resumed once"}, stream=False)

    events = _run(tmp_path, after_restart, prompt="", _resume_decision_integration=integration_id)
    assert events[-1].type == "done" and events[-1].metadata["status"] == "completed", events[-1].to_dict()
    raw = store.raw_page("web", "native-restart")
    assert len(calls) == 1 and len([card for card in raw if card.raw_kind == "tool_call"]) == 1
    assert all("SYNTHETIC_DECISION_CONTEXT" not in str(card.raw_payload) for card in raw)
