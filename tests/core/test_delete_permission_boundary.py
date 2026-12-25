"""TOOL-03: file.delete and shell delete entrypoints share the same delete permission boundary."""
from __future__ import annotations

import json
import shutil
from pathlib import Path

from agents._runtime.resources import build_agent_tool_registry
from provider.protocol.enums import MessagePhase, MessageRole, ResponseStatus
from provider.protocol.models import KemoResponse, MessageItem, ToolCallItem
from run.agents import discover_agents
from run.config import build_prompt_bundle
from run.engine import iter_request_events
from run.tools import apply_runtime_tool_policy, discover_tools


PROJECT_ROOT = Path(__file__).resolve().parents[2]


def _make_permission_workspace(tmp_path: Path, permissions: list[str]) -> tuple[Path, dict]:
    for folder in ("config", "plugins", "agents", "skills", "knowledge/global", "knowledge/share"):
        (tmp_path / folder).mkdir(parents=True, exist_ok=True)
    for name in ("file", "shell", "network", "history_search"):
        shutil.copytree(PROJECT_ROOT / "plugins" / name, tmp_path / "plugins" / name)
    shutil.copytree(PROJECT_ROOT / "agents" / "general_worker", tmp_path / "agents" / "general_worker")
    (tmp_path / "users" / "alice").mkdir(parents=True)
    cfg = {
        "provider": {
            "type": "kemo", "base_url": "http://127.0.0.1:1",
            "api_key": "fake", "model": "mock", "stream": False,
        },
        "tools": {"timeout": 10},
        "plugins": {"permissions": permissions},
    }
    (tmp_path / "config" / "global_config.yaml").write_text(json.dumps(cfg), encoding="utf-8")
    (tmp_path / "users" / "alice" / "user_config.yaml").write_text(json.dumps(cfg), encoding="utf-8")
    return tmp_path, cfg


def test_file_and_shell_declare_identical_delete_permission_boundary():
    registry = discover_tools(PROJECT_ROOT, "alice")
    assert registry.get("file").permission == "delete"
    assert registry.get("shell").permission == "delete"


def test_write_only_policy_blocks_both_file_and_shell_consistently(tmp_path):
    root, cfg = _make_permission_workspace(tmp_path, ["read", "write"])
    discovered = discover_tools(root, "alice")

    filtered = apply_runtime_tool_policy(discovered, cfg)
    assert "file" not in filtered.tools
    assert "shell" not in filtered.tools
    assert "network" in filtered.tools
    assert "history_search" in filtered.tools

    bundle = build_prompt_bundle(root, "alice", cfg, tool_registry=filtered)
    plugin_section = next((s.content for s in bundle.sections if s.name == "plugin_tools"), "")
    assert "### file" not in plugin_section
    assert "### shell" not in plugin_section

    worker = discover_agents(root, "alice").get("general_worker")
    worker_tools = build_agent_tool_registry(root, "alice", worker, cfg)
    assert "file" not in worker_tools.tools
    assert "shell" not in worker_tools.tools
    assert "network" in worker_tools.tools

    # End-to-end: model attempting file.delete or shell rm under write-only config is rejected.
    victim = root / "keep_me.txt"
    victim.write_text("important", encoding="utf-8")
    requests = []

    class Provider:
        def create(self, request):
            requests.append(request)
            if len(requests) == 1:
                return KemoResponse(
                    request_id=request.request_id,
                    model=request.model,
                    status=ResponseStatus.REQUIRES_ACTION,
                    output=[
                        ToolCallItem(
                            id="call_file", call_id="callid_file", name="file",
                            arguments={"action": "delete", "path": str(victim)},
                        ),
                        ToolCallItem(
                            id="call_shell", call_id="callid_shell", name="shell",
                            arguments={"action": "run", "command": f"rm {victim.name}"},
                        ),
                    ],
                )
            return KemoResponse(
                request_id=request.request_id,
                model=request.model,
                status=ResponseStatus.COMPLETED,
                output=[MessageItem.text(MessageRole.ASSISTANT, "blocked", phase=MessagePhase.FINAL_ANSWER)],
            )

    events = list(iter_request_events(
        {"user": "alice", "source": "cli", "session_id": "write-only-delete", "prompt": "delete file"},
        root=root,
        provider_factory=lambda _: Provider(),
    ))
    assert events[-1].type == "done" and events[-1].metadata["status"] == "completed", events[-1].to_dict()
    advertised = {tool.name for tool in (requests[0].tools or [])}
    assert "file" not in advertised and "shell" not in advertised
    assert victim.exists()
    assert [e for e in events if e.type == "tool_call_start"] == []


def test_delete_policy_allows_both_file_delete_and_shell_delete_consistently(tmp_path):
    root, cfg = _make_permission_workspace(tmp_path, ["read", "write", "delete"])
    discovered = discover_tools(root, "alice")

    filtered = apply_runtime_tool_policy(discovered, cfg)
    assert "file" in filtered.tools
    assert "shell" in filtered.tools

    worker = discover_agents(root, "alice").get("general_worker")
    worker_tools = build_agent_tool_registry(root, "alice", worker, cfg)
    assert "file" in worker_tools.tools
    assert "shell" in worker_tools.tools

    target_file = root / "by_file.txt"
    target_shell = root / "by_shell.txt"
    target_file.write_text("a", encoding="utf-8")
    target_shell.write_text("b", encoding="utf-8")
    requests = []

    class Provider:
        def create(self, request):
            requests.append(request)
            if len(requests) == 1:
                return KemoResponse(
                    request_id=request.request_id,
                    model=request.model,
                    status=ResponseStatus.REQUIRES_ACTION,
                    output=[
                        ToolCallItem(
                            id="call_file", call_id="callid_file", name="file",
                            arguments={"action": "delete", "path": str(target_file)},
                        ),
                        ToolCallItem(
                            id="call_shell", call_id="callid_shell", name="shell",
                            arguments={"action": "run", "command": f"rm {target_shell.name}"},
                        ),
                    ],
                )
            return KemoResponse(
                request_id=request.request_id,
                model=request.model,
                status=ResponseStatus.COMPLETED,
                output=[MessageItem.text(MessageRole.ASSISTANT, "deleted", phase=MessagePhase.FINAL_ANSWER)],
            )

    events = list(iter_request_events(
        {"user": "alice", "source": "cli", "session_id": "delete-allowed", "prompt": "delete both"},
        root=root,
        provider_factory=lambda _: Provider(),
    ))
    assert events[-1].type == "done" and events[-1].metadata["status"] == "completed", events[-1].to_dict()
    advertised = {tool.name for tool in (requests[0].tools or [])}
    assert "file" in advertised and "shell" in advertised
    assert not target_file.exists()
    assert not target_shell.exists()
