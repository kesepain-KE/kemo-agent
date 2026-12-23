from __future__ import annotations

import asyncio
import json
import os
import shutil
import socket
import sqlite3
import stat
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing, contextmanager
from types import SimpleNamespace
from urllib.parse import parse_qs
from uuid import uuid4

import httpx
import pytest
import yaml

from conftest import peer_headers


def admin(operation, data):
    from workspace_actions import execute

    return execute("bridge_admin", {"operation": operation, "data": data},
                   context={"source": "module_ui", "workspace_instance": True})


def credential(**changes):
    return {"url": "http://remote.example.test", "peer_id": str(uuid4()),
            "label": "远端", "secret": "remote-issued-key", **changes}


def install(**changes):
    """Seed an existing outbound vault without registering a new pair."""
    from bridge_config import BASE_DIR
    from outbound_credentials import VAULT_NAME, _target

    row = credential(**changes)
    path = BASE_DIR / VAULT_NAME
    vault = yaml.safe_load(path.read_text(encoding="utf-8")) if path.exists() else {}
    rows = vault.setdefault("outbound", [])
    target = _target(row)
    for i, old in enumerate(rows):
        if _target(old).target_id == target.target_id:
            rows[i] = row
            break
    else:
        rows.append(row)
    path.write_text(yaml.safe_dump(vault, allow_unicode=True), encoding="utf-8")
    return target.target_id


def pairing(**changes):
    return {"url": "http://remote.example.test", "instance_uuid": str(uuid4()),
            "label": "远端", "secret": "remote-issued-key", **changes}


def call(command, *, user="kesepain", **args):
    from start_expand import execute

    return execute(command, args, context={"user": user})


def mock_http(monkeypatch, handler, *, version=None, before_write=None):
    import bridge_client

    client = httpx.AsyncClient
    instance_uuid = str(uuid4())

    async def route(request):
        if request.url.path == "/peer/v1/version":
            return version(request) if version else httpx.Response(200, json={"instance_uuid": instance_uuid})
        if trace := request.extensions.get("trace"):
            if before_write is not None:
                before_write()
            # MockTransport has no socket; enter the same pre-write hook before recording delivery.
            await trace("http11.send_request_headers.started", {})
        return handler(request)

    def create(**kwargs):
        assert kwargs["follow_redirects"] is False and kwargs["trust_env"] is False
        return client(transport=httpx.MockTransport(route), **kwargs)

    monkeypatch.setattr(bridge_client, "AsyncClient", create)


def sse(run_id, payload):
    return httpx.Response(200, text=payload, headers={
        "content-type": "text/event-stream", "X-Kemo-Run-Id": run_id,
    })


def ledger_path(module):
    return module.BASE_DIR.parents[2] / "runtime" / "kemo_bridge_outbound.sqlite3"


def test_outbound_import_is_workspace_only_atomic_private_and_preserves_legacy_rows(bridge, monkeypatch):
    import outbound_credentials
    from workspace_actions import execute

    module, listener = bridge
    path = module.BASE_DIR / "_workspace_credentials.yaml"
    old = credential(label="旧凭据", secret="legacy-peer-key")
    path.write_text(yaml.safe_dump({"access_key": "retained", "outbound": [old]}), encoding="utf-8")
    before = path.read_bytes()
    row = pairing(url="https://next.example.test/prefix/", allowed_users=["alice", "bob"])
    assert not call("import_outbound_credential", **row)["ok"]
    assert not execute("bridge_admin", {"operation": "import_outbound_credential", "data": row},
                       context={"source": "module_ui"})["ok"]
    assert listener.post("/internal/import_outbound_credential", json=row).status_code == 403
    assert path.read_bytes() == before

    replace = os.replace
    chmod = os.chmod
    replacements = []
    modes = []

    def record(source, destination):
        assert source.parent == destination.parent and source != destination
        if os.name != "nt":
            assert stat.S_IMODE(source.stat().st_mode) == 0o600
        replacements.append(destination)
        return replace(source, destination)

    monkeypatch.setattr(outbound_credentials.os, "replace", record)
    def record_mode(file, mode, **kwargs):
        if kwargs:
            assert kwargs == {"follow_symlinks": False}
            return chmod(file, mode, **kwargs)
        modes.append(mode)
        return chmod(file, mode)

    monkeypatch.setattr(outbound_credentials.os, "chmod", record_mode)
    imported = admin("import_outbound_credential", row)
    assert imported["ok"] and row["secret"] not in json.dumps(imported)
    assert replacements == [path] and modes == [0o600]
    data = yaml.safe_load(path.read_text(encoding="utf-8"))
    local_uuid = module.PEERS.local_identity()["instance_uuid"]
    assert data == {"access_key": "retained", "outbound": [
        old, {**row, "url": row["url"].rstrip("/"), "peer_id": local_uuid},
    ]}
    assert admin("import_outbound_credential", {**row, "secret": "rotated-key"})["target_id"] == imported["target_id"]
    assert len(yaml.safe_load(path.read_text(encoding="utf-8"))["outbound"]) == 2


@pytest.mark.parametrize("bad", ["alice", ["alice", "alice"], [""], [False], ["x" * 129], [str(i) for i in range(65)]])
def test_one_invalid_rule_makes_the_whole_vault_unavailable(bridge, bad):
    module, _ = bridge
    path = module.BASE_DIR / "_workspace_credentials.yaml"
    valid = credential()
    path.write_text(yaml.safe_dump({"outbound": [valid, credential(allowed_users=bad)]}), encoding="utf-8")
    assert call("peer_list") == {"ok": False, "error": "workspace_credentials_unavailable"}
    assert admin("list_outbound_credentials", {})["error"] == "workspace_credentials_unavailable"


def test_peer_acl_uses_context_and_lists_only_public_fields(bridge):
    target = install()
    shared = install(url="https://other.example.test:8443/", allowed_users=["alice"])
    install(url="http://disabled.example.test", allowed_users=[])
    assert call("peer_list")["targets"] == [
        {"target_id": target, "label": "远端", "url": "http://remote.example.test"},
    ]
    assert call("peer_list", user="alice")["targets"] == [
        {"target_id": shared, "label": "远端", "url": "https://other.example.test:8443"},
    ]
    for command in ("peer_status", "peer_chat_submit", "peer_chat_query", "peer_chat_wait", "peer_chat"):
        hidden = call(command, user="alice", target_id=target, allowed_users=["alice"], user_name="kesepain")
        assert hidden == call(command, user="alice", target_id="never-configured")
        assert hidden == {"ok": False, "error": "target_not_found"}


@pytest.mark.parametrize("url", ["ftp://example.test", "http://user:password@example.test", "http://example.test/?"])
def test_invalid_outbound_url_is_rejected_without_echo(bridge, url):
    result = admin("import_outbound_credential", pairing(url=url))
    assert result == {"ok": False, "error": "invalid_outbound_credential", "status_code": 400}


@pytest.mark.parametrize("legacy", [False, True], ids=["new-pair", "upgrade-old-pair"])
def test_pair_verifies_remote_uuid_and_keeps_original_run_after_address_change(bridge, monkeypatch, legacy):
    module, _ = bridge
    local = module.PEERS.local_identity()["instance_uuid"]
    row = pairing(allowed_users=["alice"])
    remote = row["instance_uuid"]
    other = str(uuid4())
    identities = {"remote.example.test": remote, "new.example.test": other}
    visits, posts, reads = [], [], []

    def version(request):
        assert request.headers["X-Kemo-Peer-Id"] == local
        assert request.headers["Authorization"] == "Bearer " + row["secret"]
        visits.append(request.url.host)
        return httpx.Response(200, json={"instance_uuid": identities[request.url.host]})

    def chat(request):
        assert request.headers["X-Kemo-Peer-Id"] == local
        if request.method == "POST":
            posts.append(json.loads(request.content)["run_id"])
            return sse("original", 'data: {"type":"accepted"}\n\n')
        reads.append(request.url.host)
        return sse("original", 'id: 1\ndata: {"type":"done","status":"completed"}\n\n')

    mock_http(monkeypatch, chat, version=version)
    assert not admin("import_outbound_credential", {**row, "peer_id": other})["ok"]
    target = (install(peer_id=local, allowed_users=["alice"]) if legacy else
              admin("import_outbound_credential", row)["target_id"])
    if legacy:
        path = ledger_path(module)
        path.parent.mkdir()
        with closing(sqlite3.connect(path)) as db, db:
            db.execute("""CREATE TABLE remote_targets (
                target_id TEXT PRIMARY KEY, instance_uuid TEXT NOT NULL,
                peer_id TEXT NOT NULL, checked_at INTEGER NOT NULL
            )""")
            db.execute("INSERT INTO remote_targets VALUES (?,?,?,?)", (target, remote, local, 0))
    args = {"target_id": target, "user": "alice"}
    assert call("peer_chat_submit", **args, run_id="original", session_id="s", prompt="run once")["state"] == "running"
    move = {"target_id": target, "url": "https://new.example.test", "instance_uuid": remote, "label": "新地址"}
    edit = admin("import_outbound_credential", move)
    assert edit["ok"] and edit["target_id"] == target
    assert call("peer_list", user="bob")["targets"] == []
    assert call("peer_chat_query", **args, run_id="original")["error"] == "remote_identity_changed"
    assert not reads
    identities["new.example.test"] = remote
    assert call("peer_chat_query", **args, run_id="original")["state"] == "completed"
    assert visits == ["remote.example.test", "new.example.test", "new.example.test"]
    assert reads == ["new.example.test"] and posts == ["original"]

    # A replacement at the same address must not receive a new prompt from a cached verification.
    identities["new.example.test"] = other
    rejected = call("peer_chat_submit", **args, run_id="wrong", session_id="s", prompt="not for another instance")
    assert rejected == {"ok": False, "error": "remote_identity_changed", "run_id": "wrong"}
    assert posts == ["original"]
    module.PEERS.replace_instance_uuid()
    assert call("peer_chat_query", **args, run_id="original")["error"] == "outbound_local_identity_changed"


def test_status_calls_targets_in_parallel_and_never_follows_redirects(bridge, monkeypatch):
    first = install()
    second = install(url="https://other.example.test")
    gate = threading.Barrier(2)
    seen = []

    def status(request):
        assert request.url.path == "/peer/v1/status"
        seen.append(request.url.host)
        gate.wait(timeout=2)
        if request.url.host == "other.example.test":
            return httpx.Response(302, headers={"Location": "https://unconfigured.example.test"})
        return httpx.Response(200, json={"online": True, "busy": False, "version": "test",
                                        "secret": "do-not-forward"})

    mock_http(monkeypatch, status)
    results = {item["target_id"]: item for item in call("peer_status")["targets"]}
    assert set(seen) == {"remote.example.test", "other.example.test"}
    assert results[first]["online"] is True and results[first]["busy"] is False
    assert results[second]["error"] == "upstream_http_error"
    assert "do-not-forward" not in json.dumps(results)


@pytest.mark.parametrize("reject_version", [False, True], ids=["chat", "version"])
def test_401_is_a_chat_failure_not_an_action_error(bridge, monkeypatch, reject_version):
    target = install()

    def reject(request):
        assert request.headers["Authorization"] == "Bearer remote-issued-key"
        assert request.url.path == ("/peer/v1/version" if reject_version else "/peer/v1/chat")
        return httpx.Response(401, text="private-response")

    mock_http(monkeypatch, reject, version=reject if reject_version else None)
    assert call("peer_chat_submit", target_id=target, session_id="raw-session", run_id="rejected", prompt="hi") == {
        "ok": True, "state": "failed", "frames": 1, "text": "", "run_id": "rejected", "after_event": 0,
        "failure": {"code": "upstream_auth_rejected", "transient": False, "phase": "auth"},
    }


def test_missing_local_bearer_is_not_rejected_remote_auth(bridge):
    module, _ = bridge
    (module.BASE_DIR / "_workspace_credentials.yaml").write_text(
        yaml.safe_dump({"outbound": [credential(secret="")]}), encoding="utf-8",
    )
    target = call("peer_list")["targets"][0]["target_id"]
    assert call("peer_chat_submit", target_id=target, session_id="raw", prompt="hello") == {
        "ok": False, "error": "upstream_auth_missing",
    }


def test_integrates_real_peer_projection_paging_and_conversation_isolation(bridge, monkeypatch):
    import agent_routes

    module, listener = bridge
    monkeypatch.setattr(module.EVENTS, "start", lambda: None)
    monkeypatch.setattr(agent_routes, "_PAGE_EVENTS", 2)
    peer = module.PEERS.create("agent", "alice")
    reverse = module.PEERS.create("agent", "bob")
    target = install(peer_id=peer["peer_id"], secret=peer["secret"], allowed_users=["alice", "bob"])
    opened = []
    wire = []
    released = threading.Event()

    async def upstream(method, path, *, json_body, sse):
        opened.append(json_body)
        # No upstream byte is available at the time the initiating POST returns.
        while not released.is_set():
            await asyncio.sleep(0.01)
        events = [
            {"type": "text_delta", "content": "第一段"},
            {"type": "reasoning_delta", "content": "hidden-reasoning"},
            {"type": "text_delta", "content": "第二段"},
            {"type": "done", "status": "completed"},
        ]
        return httpx.Response(200, text="".join(f"data: {json.dumps(event)}\n\n" for event in events))

    monkeypatch.setattr(module.UPSTREAM, "open_stream", upstream)

    def forward(request):
        assert request.url.host == "remote.example.test"
        assert request.headers["Authorization"] == f"Bearer {peer['secret']}"
        assert request.headers["Authorization"] != f"Bearer {reverse['secret']}"
        assert request.headers["X-Kemo-Peer-Id"] == peer["peer_id"]
        wire.append(request)
        reply = listener.request(request.method, request.url.raw_path.decode(), headers=request.headers,
                                 content=request.content)
        return httpx.Response(reply.status_code, headers=reply.headers, content=reply.content)

    mock_http(monkeypatch, forward, version=forward)
    cmd = dict(target_id=target, user="alice", session_id="bridge-intro", run_id="first-round", prompt="private prompt")
    with listener:
        ack = call("peer_chat_submit", url="http://not-the-configured-url", **cmd)
        assert (ack["state"], ack["frames"], ack["text"], ack["after_event"]) == ("running", 0, "", 0)
        assert not released.is_set()
        assert call("peer_chat_submit", **cmd) == ack
        assert call("peer_chat_submit", **{**cmd, "prompt": "different"}) == {
            "ok": False, "error": "run_prompt_conflict",
        }
        assert call("peer_chat_submit", **{**cmd, "run_id": "other-run", "user": "bob"})["error"] == "session_scope_conflict"
        assert call("peer_chat_query", target_id=target, user="bob", run_id="first-round")["error"] == "run_not_found"
        released.set()

        deadline = time.monotonic() + 4
        while module.RUNS.is_busy(peer["peer_id"]) and time.monotonic() < deadline:
            time.sleep(0.02)
        partial = call("peer_chat_query", target_id=target, user="alice", run_id="first-round")
        assert (partial["state"], partial["frames"], partial["text"], partial["after_event"]) == ("running", 1, "第一段", 2)
        final = call("peer_chat_query", target_id=target, user="alice", run_id="first-round",
                     after_event=partial["after_event"], session_id="bridge-intro")
        assert (final["state"], final["frames"], final["text"], final["after_event"]) == ("completed", 2, "第二段", 4)
        empty = call("peer_chat_query", target_id=target, user="alice", run_id="first-round", after_event=4)
        assert empty["state"] == "completed" and empty["frames"] == 0 and empty["text"] == ""
        full = call("peer_chat", **{**cmd, "run_id": "second-round", "prompt": "next"})
        assert (full["state"], full["frames"], full["text"]) == ("completed", 3, "第一段第二段")
        for marker in ("id:", "data:", "hidden-reasoning", "private prompt", peer["secret"]):
            assert marker not in json.dumps(full)

        for identity, session, run_id in (
            (peer, "wrong-session", "first-round"), (reverse, "bridge-intro", "first-round"),
            (peer, "bridge-intro", "absent-or-expired"),
        ):
            response = listener.get("/peer/v1/chat", params={"session_id": session},
                                    headers={**peer_headers(identity), "X-Kemo-Run-Id": run_id})
            assert response.status_code == 404

    assert [json.loads(request.content)["run_id"] for request in wire if request.method == "POST"] == [
        "first-round", "second-round",
    ]
    assert [request.url.path for request in wire if request.url.path == "/peer/v1/version"] == ["/peer/v1/version"]
    assert all(request.url.params["session_id"] == "bridge-intro" for request in wire
               if request.method == "GET" and request.url.path == "/peer/v1/chat")
    assert len(opened) == 2 and opened[0]["session_id"] == opened[1]["session_id"]
    assert opened[0]["session_id"].startswith("kb_") and opened[0]["run_id"] != opened[1]["run_id"]
    db = module.BASE_DIR.parents[2] / "runtime" / "kemo_bridge_outbound.sqlite3"
    assert b"private prompt" not in db.read_bytes() and peer["secret"].encode() not in db.read_bytes()


def test_peer_trace_is_opt_in_redacted_and_bounded_without_changing_the_journal(bridge, monkeypatch):
    from agent_routes import _chat_keys
    from bridge_config import PEER_FRAME_BYTES, PEER_TRACE_HEADER, peer_sse

    module, listener = bridge
    monkeypatch.setattr(module.EVENTS, "start", lambda: None)
    peer = module.PEERS.create("agent", "alice")
    target = install(peer_id=peer["peer_id"], secret=peer["secret"])
    path, windows_path = "/home/user/secret.txt", r"C:\Users\Jane Doe\secret.txt"
    token = "sk-abcdefghijklmnopqrstuvwxyz"
    other = "abcdefghijklmnopqrstuvwxyz"
    marker = "must-not-leave-the-journal"
    sample = '测\n"\\😀'
    events = [
        {"type": "reasoning_delta", "content": f"读取 /root/local.txt；Bearer {other}", "metadata": {"private": marker}},
        {"type": "tool_call_start", "tool_name": "file", "tool_call_id": "call_1", "arguments": {
            "path": path, "windowsPath": windows_path,
            "nested": [f'打开 "{windows_path}"', f"token={token}", {"password": other}],
            "content": "正文" * 1100, "new_text": "新" * 2001, "old_text": "旧" * 2001,
        }},
        {"type": "text_delta", "content": "正文保持原样"},
        {"type": "tool_call_result", "tool_name": "file", "tool_call_id": "call_1",
         "result": f"ghp_{other} password='{other}' secret={other} {path} " + sample * 110_000},
        {"type": "done", "status": "completed"},
    ]
    wire = []

    async def upstream(*args, **kwargs):
        return httpx.Response(200, content=b"".join(peer_sse(event) for event in events))

    def forward(request):
        reply = listener.request(request.method, request.url.raw_path.decode(), headers=request.headers,
                                 content=request.content)
        if request.url.path == "/peer/v1/chat":
            wire.append((request, reply.content))
        return httpx.Response(reply.status_code, headers=reply.headers, content=reply.content)

    monkeypatch.setattr(module.UPSTREAM, "open_stream", upstream)
    mock_http(monkeypatch, forward, version=forward)
    args = {"target_id": target, "run_id": "trace-run", "session_id": "trace", "prompt": "查询"}
    with listener:
        assert call("peer_chat_submit", **args, include_trace="true") == {
            "ok": False, "error": "invalid_include_trace",
        }
        ack = call("peer_chat_submit", **args, include_trace=True)
        assert ack["state"] == "running" and "trace" not in ack
        assert ack["next_action"] == {"command": "peer_chat_query", "params": {
            "target_id": target, "run_id": "trace-run", "after_event": 0, "include_trace": True,
        }}
        query = ack["next_action"]
        plain = call(query["command"], target_id=target, run_id="trace-run")
        assert plain == {"ok": True, "state": "completed", "text": "正文保持原样", "frames": 2,
                         "after_event": 5, "run_id": "trace-run"}
        assert call(query["command"], **query["params"]) == plain
        assert admin("edit_peer", {"peer_id": peer["peer_id"], "trace_allowed": True})["trace_allowed"] is True
        first = call(query["command"], **query["params"])
        assert first["state"] == "running" and first["after_event"] == 3
        result = call("peer_chat", **args, include_trace=True)
        identity = module.PEERS.authenticate(peer_headers(peer)["Authorization"], peer["peer_id"],
                                             endpoint="/peer/v1/chat")
        _, run_id = _chat_keys(identity, "trace", "trace-run")
        journal = module.RUNS.store.events_after(peer["peer_id"], run_id, 0)

    assert (result["state"], result["text"], result["frames"], result["after_event"]) == (
        "completed", plain["text"], 2, 5,
    )
    reasoning, tool, reply = result["trace"]
    assert [(entry["type"], entry["seq"]) for entry in result["trace"]] == [
        ("reasoning", 1), ("tool_call", 2), ("tool_result", 4),
    ]
    assert first["trace"] == [reasoning, tool]
    assert "<path>" in reasoning["content"] and "<redacted>" in reasoning["content"]
    assert tool["tool_name"] == "file" and tool["tool_call_id"] == reply["tool_call_id"] == "call_1"
    filtered = tool["arguments"]
    assert filtered["path"] == filtered["windowsPath"] == "<path>"
    assert filtered["nested"] == ["打开 <path>", "<redacted>", {"password": "<redacted>"}]
    assert all(len(filtered[field]) == 2000 for field in ("content", "new_text", "old_text"))
    assert tool["truncated"] is reply["truncated"] is True
    assert sample in reply["result"] and len(reply["result"]) < len(events[3]["result"])
    assert [request.headers.get(PEER_TRACE_HEADER) for request, _ in wire[:4]] == ["1", None, "1", "1"]
    assert wire[0][1] == peer_sse({"type": "accepted"})
    assert "include_trace" not in json.loads(wire[0][0].content)
    data = b"".join(body for _, body in wire)
    for secret in (path, windows_path.replace("\\", "\\\\"), token, other, "/root/local.txt", marker):
        assert secret.encode() not in data
    assert all(len(frame) + 2 <= PEER_FRAME_BYTES for frame in data.split(b"\n\n"))
    assert [json.loads(event.data) for event in journal] == events


def test_peer_trace_falls_back_to_legacy_text_and_page_frames(bridge, monkeypatch):
    from bridge_config import PEER_TRACE_HEADER

    target = install()
    seen = []

    def legacy(request):
        seen.append(request.headers[PEER_TRACE_HEADER])
        if request.method == "POST":
            return sse("legacy", 'id: 1\ndata: {"type":"text_delta","content":"旧对端"}\n\n')
        if request.url.params["after_event"] == "0":
            return sse("legacy", 'id: 1\ndata: {"type":"text_delta","content":"旧对端"}\n\n'
                                 'data: {"type":"page","after_event":1}\n\n')
        return sse("legacy", 'id: 2\ndata: {"type":"done","status":"completed"}\n\n')

    mock_http(monkeypatch, legacy)
    result = call("peer_chat", target_id=target, run_id="legacy", session_id="s", prompt="hello", include_trace=True)
    assert (result["state"], result["text"], result["frames"], result["after_event"]) == (
        "completed", "旧对端", 2, 2,
    )
    assert "trace" not in result and seen == ["1", "1", "1"]


def test_interrupted_subscription_keeps_its_cursor_and_never_resubmits(bridge, monkeypatch):
    target = install()
    posts = []
    cursors = []

    def truncated(request):
        if request.method == "POST":
            posts.append(request)
            return sse("partial", 'data: {"type":"accepted"}\n\n')
        cursor = int(request.url.params["after_event"])
        cursors.append(cursor)
        if cursor == 1:
            return sse("partial", 'id: 2\ndata: {"type":"text_delta","content":" end"}\n\n'
                                  'id: 3\ndata: {"type":"done","status":"completed"}\n\n')
        return sse("partial", 'id: 1\ndata: {"type":"text_delta","content":"partial text"}\n\n'
                              'id: 2\ndata: {"type":"done","status":"completed"}')

    mock_http(monkeypatch, truncated)
    args = dict(target_id=target, run_id="partial", session_id="s", prompt="hello")
    assert call("peer_chat_submit", **args)["state"] == "running"
    partial = call("peer_chat_query", target_id=target, run_id="partial")
    assert partial["state"] == "running" and "failure" not in partial
    assert partial["text"] == "partial text" and partial["after_event"] == 1
    assert partial["delivery_error"] == {"code": "upstream_stream_incomplete", "transient": True, "phase": "stream"}
    assert partial["next_action"]["params"]["after_event"] == 1

    result = call("peer_chat", **args, max_wait_seconds=5)
    assert (result["state"], result["text"], result["after_event"]) == ("completed", "partial text end", 3)
    assert "delivery_error" not in result and result["next_action"] is None
    assert len(posts) == 1 and cursors == [0, 0, 1]


def test_committed_answer_is_separate_from_preview_and_replayable_at_end(bridge, monkeypatch):
    from bridge_config import PEER_RESULT_PATH, peer_sse

    module, listener = bridge
    monkeypatch.setattr(module.EVENTS, "start", lambda: None)
    peer = module.PEERS.create("agent", "alice")
    other = module.PEERS.create("agent", "alice")
    target = install(peer_id=peer["peer_id"], secret=peer["secret"])
    fail_delivery = False

    async def upstream(method, path, *, json_body, sse):
        has_final = json_body["prompt"] == "answer"
        return httpx.Response(200, content=b"".join(peer_sse(event) for event in (
            {"type": "text_delta", "content": "先查资料。"},
            {"type": "text_delta", "content": "临时预览"},
            {"type": "done", "metadata": {"status": "completed", "committed": True,
                                          "text": "完整结论。", "final_item_ids": ["output"] if has_final else []}},
        )))

    def forward(request):
        if fail_delivery and request.url.path == PEER_RESULT_PATH:
            return httpx.Response(502)
        reply = listener.request(request.method, request.url.raw_path.decode(), headers=request.headers,
                                 content=request.content)
        return httpx.Response(reply.status_code, headers=reply.headers, content=reply.content)

    monkeypatch.setattr(module.UPSTREAM, "open_stream", upstream)
    mock_http(monkeypatch, forward, version=forward)
    with listener:
        answer = call("peer_chat", target_id=target, run_id="answer", session_id="s", prompt="answer")
        assert answer["state"] == "completed"
        assert answer["text"] == "先查资料。临时预览"
        assert answer["final_text"] == "完整结论。"
        fail_delivery = True
        unavailable = call("peer_chat_query", target_id=target, run_id="answer", after_event=answer["after_event"])
        assert unavailable["state"] == "completed" and "final_text" not in unavailable
        assert unavailable["delivery_error"]["code"] == "upstream_http_error"
        fail_delivery = False
        replay = call("peer_chat_query", **unavailable["next_action"]["params"])
        assert replay["text"] == "" and replay["final_text"] == answer["final_text"]
        assert listener.get(PEER_RESULT_PATH, params={"session_id": "s"},
                            headers={**peer_headers(other), "X-Kemo-Run-Id": "answer"}).status_code == 404
        missing = call("peer_chat", target_id=target, run_id="no-final", session_id="s", prompt="no final")
        assert missing["state"] == "completed" and "final_text" not in missing


@pytest.mark.parametrize("lost", ["timeout", "empty-sse"])
def test_lost_ack_keeps_idempotent_receipt_and_queries_same_external_run(bridge, monkeypatch, lost):
    import bridge_client

    target = install()
    seen = []

    def lost_ack(request):
        seen.append(request)
        if request.method == "POST":
            if lost == "timeout":
                raise httpx.ReadTimeout("lost reply; request may have reached peer")
            return sse("lost-ack", "")
        assert request.headers["X-Kemo-Run-Id"] == "lost-ack"
        assert request.url.params["session_id"] == "raw"
        if len(seen) == 2:
            # The remote may not have journaled the POST yet.
            return httpx.Response(404, headers={"X-Kemo-Run-Id": "lost-ack"})
        return sse("lost-ack", 'id: 1\ndata: {"type":"done","status":"completed"}\n\n')

    mock_http(monkeypatch, lost_ack)
    args = dict(target_id=target, run_id="lost-ack", session_id="raw", prompt="perform once")
    unknown = call("peer_chat_submit", **args)
    assert unknown["state"] == "unknown" and unknown["run_id"] == "lost-ack"
    assert "不要换新编号" in unknown["message"]
    with closing(sqlite3.connect(ledger_path(bridge[0]))) as db:
        assert db.execute("SELECT send_state FROM submissions WHERE run_id='lost-ack'").fetchone() == ("sent_unknown",)
    # Reloading the module simulates loss of memory between isolated invocations.
    import importlib

    client = bridge_client.AsyncClient
    importlib.reload(bridge_client)
    monkeypatch.setattr(bridge_client, "AsyncClient", client)
    assert call("peer_chat_submit", **args) == unknown
    assert call("peer_chat_submit", **{**args, "prompt": "new prompt"})["error"] == "run_prompt_conflict"
    pending = call("peer_chat", **args)
    assert pending["state"] == "unknown" and "不要换新编号" in pending["message"]
    assert pending["next_action"] == {"command": "peer_chat_query", "params": {
        "target_id": target, "run_id": unknown["run_id"], "after_event": 0,
    }}
    assert call("peer_chat_query", target_id=target, run_id=unknown["run_id"]) == unknown
    assert call("peer_chat_query", target_id=target, run_id=unknown["run_id"])["state"] == "completed"
    assert call("peer_chat_submit", **args) == unknown
    assert [request.method for request in seen] == ["POST", "GET", "GET"]


@pytest.mark.parametrize("same_instance", [True, False], ids=["alias", "different-instance"])
def test_session_owner_is_shared_only_by_the_same_instance_and_peer(bridge, monkeypatch, same_instance):
    peer_id = str(uuid4())
    first = install(url="http://REMOTE.example.test", peer_id=peer_id, allowed_users=["alice"])
    other_url = "http://remote.example.test" if same_instance else "http://other.example.test"
    second = install(url=other_url, peer_id=peer_id, allowed_users=["bob"])
    assert first != second
    instances = {host: str(uuid4()) for host in ("remote.example.test", "other.example.test")}
    posts = []

    def version(request):
        assert request.headers["X-Kemo-Peer-Id"] == peer_id
        assert request.headers["Authorization"] == "Bearer remote-issued-key"
        return httpx.Response(200, json={"instance_uuid": instances[request.url.host]})

    def chat(request):
        run_id = json.loads(request.content)["run_id"]
        posts.append(run_id)
        return sse(run_id, 'data: {"type":"accepted"}\n\n')

    mock_http(monkeypatch, chat, version=version)
    args = dict(session_id="shared-session", prompt="hello")
    assert call("peer_chat_submit", user="alice", target_id=first, run_id="first", **args)["state"] == "running"
    other = call("peer_chat_submit", user="bob", target_id=second, run_id="second", **args)
    if same_instance:
        assert other == {"ok": False, "error": "session_scope_conflict"}
        assert posts == ["first"]
    else:
        assert other["state"] == "running"
        assert posts == ["first", "second"]


@pytest.mark.parametrize("failure", ["offline", "missing-uuid"])
def test_first_use_without_verified_remote_identity_never_posts(bridge, monkeypatch, failure):
    target = install()
    posts = []

    def version(request):
        if failure == "offline":
            raise httpx.ConnectError("offline")
        return httpx.Response(200, json={"version": "2.1.0"})

    mock_http(monkeypatch, posts.append, version=version)
    assert call("peer_chat_submit", target_id=target, run_id="unverified", session_id="private", prompt="hello") == {
        "ok": False, "error": "remote_identity_unavailable", "run_id": "unverified",
    }
    assert posts == []


def test_identity_expiry_never_rebinds_existing_session_ownership(bridge, monkeypatch):
    from bridge_client import _IDENTITY_TTL_SECONDS

    target = install(allowed_users=["alice", "bob"])
    original = str(uuid4())
    identities = iter([original, str(uuid4()), original, original])
    probes, posts = [], []

    def version(request):
        value = next(identities)
        probes.append(value)
        return httpx.Response(200, json={"instance_uuid": value})

    def chat(request):
        run_id = json.loads(request.content)["run_id"]
        posts.append(run_id)
        return sse(run_id, 'data: {"type":"accepted"}\n\n')

    mock_http(monkeypatch, chat, version=version)
    args = dict(target_id=target, session_id="kept", prompt="hello")
    assert call("peer_chat_submit", user="alice", run_id="owner", **args)["state"] == "running"
    with closing(sqlite3.connect(ledger_path(bridge[0]))) as db, db:
        db.execute("UPDATE remote_targets SET checked_at=?", (int(time.time()) - _IDENTITY_TTL_SECONDS - 1,))
    assert call("peer_chat_submit", user="bob", run_id="other", **args)["error"] == "remote_identity_changed"
    with closing(sqlite3.connect(ledger_path(bridge[0]))) as db:
        assert db.execute("SELECT instance_uuid FROM remote_targets").fetchone() == (original,)
    assert call("peer_chat_submit", user="bob", run_id="other", **args)["error"] == "session_scope_conflict"
    assert call("peer_chat_submit", user="alice", run_id="owner-next", **args)["state"] == "running"
    assert len(probes) == 3 and posts == ["owner", "owner-next"]


def test_legacy_unknown_and_archived_owner_survive_ledger_migration(bridge, monkeypatch):
    import hashlib

    target = install(allowed_users=["alice", "bob"])
    alias = install(url="http://alternate.example.test", allowed_users=["bob"])
    path = ledger_path(bridge[0])
    path.parent.mkdir()
    with closing(sqlite3.connect(path)) as db, db:
        db.executescript("""CREATE TABLE submissions (run_id TEXT PRIMARY KEY, username TEXT NOT NULL,
                           target_id TEXT NOT NULL, session_id TEXT NOT NULL, prompt_sha256 TEXT NOT NULL,
                           receipt TEXT NOT NULL);
                           CREATE TABLE archived_session_owners (target_id TEXT NOT NULL, session_id TEXT NOT NULL,
                           username TEXT NOT NULL, PRIMARY KEY(target_id, session_id));""")
        db.execute("INSERT INTO submissions VALUES (?,?,?,?,?,?)", (
            "legacy-run", "alice", target, "legacy", hashlib.sha256(b"hello").hexdigest(),
            json.dumps({"ok": True, "state": "unknown", "after_event": 0, "text": "", "frames": 0}),
        ))
        db.execute("INSERT INTO archived_session_owners VALUES (?,?,?)", (target, "archived", "alice"))
    chat_requests = []
    mock_http(monkeypatch, chat_requests.append)

    assert call("peer_chat_submit", user="alice", target_id=target, run_id="legacy-run",
                session_id="legacy", prompt="hello")["state"] == "unknown"
    assert call("peer_chat_submit", user="bob", target_id=alias, run_id="new",
                session_id="archived", prompt="hello")["error"] == "session_scope_conflict"
    assert chat_requests == []
    with closing(sqlite3.connect(path)) as db:
        assert db.execute("SELECT send_state FROM submissions").fetchone() == ("sent_unknown",)


def test_expiring_before_post_is_retryable_and_fences_off_the_late_worker(bridge, monkeypatch):
    import bridge_client

    target = install()
    arrived, released, settled = threading.Event(), threading.Event(), threading.Event()
    claim = bridge_client._SendAttempt.claim
    worker = bridge_client._worker
    now = time.monotonic()
    expired = False
    posts = []

    def start_worker(function, target, deadline, **kwargs):
        nonlocal now, expired
        future = worker(function, target, deadline, **kwargs)
        if kwargs.get("send") is not None and not expired:
            assert arrived.wait(10), "first worker did not reach the pre-write hook"
            # Expire the caller's real Future wait only after the first worker is blocked.
            now = deadline
            expired = True
        return future

    def pause_first(attempt, deadline):
        if arrived.is_set():
            return claim(attempt, deadline)
        arrived.set()
        try:
            assert released.wait(10)
            return claim(attempt, deadline)
        finally:
            settled.set()

    def chat(request):
        assert request.method == "POST"
        posts.append(json.loads(request.content)["run_id"])
        return sse(posts[-1], 'data: {"type":"accepted"}\n\n')

    monkeypatch.setattr(bridge_client, "time", SimpleNamespace(
        monotonic=lambda: now, time=time.time, sleep=time.sleep,
    ))
    monkeypatch.setattr(bridge_client, "_worker", start_worker)
    monkeypatch.setattr(bridge_client._SendAttempt, "claim", pause_first)
    mock_http(monkeypatch, chat)
    args = dict(target_id=target, session_id="reserved-session", run_id="reserved-run", prompt="once only")
    try:
        assert call("peer_chat", **args, max_wait_seconds=0.5) == {
            "ok": False, "error": "budget_exhausted_before_sent", "run_id": "reserved-run",
        }
        assert arrived.is_set() and posts == []
        assert call("peer_chat_query", target_id=target, run_id="reserved-run") == {
            "ok": False, "error": "run_not_submitted", "run_id": "reserved-run", "after_event": 0,
        }
        assert call("peer_chat_submit", **{**args, "prompt": "another prompt"})["error"] == "run_prompt_conflict"
        with closing(sqlite3.connect(ledger_path(bridge[0]))) as db:
            assert db.execute("SELECT send_state FROM submissions").fetchone() == ("reserved",)
    finally:
        released.set()
    assert settled.wait(10) and posts == []
    assert call("peer_chat_submit", **args)["state"] == "running"
    assert posts == ["reserved-run"]


def test_budget_expiring_at_send_claim_commit_never_posts(bridge, monkeypatch):
    import bridge_client

    target = install()
    run_id = "slow-claim-commit"
    ledger = bridge_client._ledger
    clock_jump = 0
    posts = []

    @contextmanager
    def slow_claim_commit(path):
        nonlocal clock_jump
        with ledger(path) as db:
            yield db
            row = db.execute(
                "SELECT send_state FROM submissions WHERE run_id=?", (run_id,),
            ).fetchone() if db.in_transaction and not clock_jump else None
        if row and row["send_state"] == "sent_unknown":
            clock_jump = 10

    def chat(request):
        assert request.method == "POST"
        posts.append(json.loads(request.content)["run_id"])
        return sse(run_id, 'data: {"type":"accepted"}\n\n')

    monkeypatch.setattr(bridge_client, "_ledger", slow_claim_commit)
    monkeypatch.setattr(bridge_client, "time", SimpleNamespace(
        monotonic=lambda: time.monotonic() + clock_jump, time=time.time, sleep=time.sleep,
    ))
    mock_http(monkeypatch, chat)
    args = dict(target_id=target, session_id="slow-commit", run_id=run_id, prompt="once only")
    assert call("peer_chat", **args, max_wait_seconds=2) == {
        "ok": False, "error": "budget_exhausted_before_sent", "run_id": run_id,
    }
    assert clock_jump and posts == []
    with closing(sqlite3.connect(ledger_path(bridge[0]))) as db:
        assert db.execute("SELECT send_state FROM submissions WHERE run_id=?", (run_id,)).fetchone() == ("reserved",)
    assert call("peer_chat_submit", **args)["state"] == "running"
    assert posts == [run_id]


@pytest.mark.parametrize("elapsed", [0, 10], ids=["before-deadline", "deadline-crossed"])
def test_connect_timeout_before_write_keeps_the_same_run_retryable(bridge, monkeypatch, elapsed):
    import bridge_client

    target = install()
    run_id = "connect-timeout"
    failed_worker = None
    posts = []

    def connect():
        nonlocal failed_worker
        if failed_worker is None:
            failed_worker = threading.current_thread()
            raise httpx.ConnectTimeout("connection not established")

    def monotonic():
        # Let the failing worker observe the deadline before the caller's wait expires.
        return time.monotonic() + (elapsed if threading.current_thread() is failed_worker else 0)

    def chat(request):
        assert request.method == "POST"
        posts.append(json.loads(request.content)["run_id"])
        return sse(run_id, 'data: {"type":"accepted"}\n\n')

    monkeypatch.setattr(bridge_client, "time", SimpleNamespace(
        monotonic=monotonic, time=time.time, sleep=time.sleep,
    ))
    mock_http(monkeypatch, chat, before_write=connect)
    args = dict(target_id=target, run_id=run_id, session_id="connect-timeout", prompt="once only")
    assert call("peer_chat", **args, max_wait_seconds=2) == {
        "ok": False, "error": "budget_exhausted_before_sent" if elapsed else "upstream_unreachable",
        "run_id": run_id,
    }
    assert posts == []
    assert call("peer_chat_query", target_id=target, run_id=run_id)["error"] == "run_not_submitted"
    assert call("peer_chat_submit", **args)["state"] == "running"
    assert posts == [run_id]


def test_chat_second_page_error_rewinds_to_the_last_delivered_cursor(bridge, monkeypatch):
    from run.extensions.expand_errors import _operation_failure_reason

    target = install()
    attempts = []

    def chat(request):
        if request.method == "POST":
            return sse("page-error", 'data: {"type":"accepted"}\n\n')
        after = int(request.url.params["after_event"])
        attempts.append(after)
        if after == 0:
            return sse("page-error", 'id: 1\ndata: {"type":"text_delta","content":"first "}\n\n'
                                     'data: {"type":"page","after_event":1}\n\n')
        if attempts == [0, 1]:
            return httpx.Response(503)
        return sse("page-error", 'id: 2\ndata: {"type":"text_delta","content":"second"}\n\n'
                                 'id: 3\ndata: {"type":"done","status":"completed"}\n\n')

    mock_http(monkeypatch, chat)
    error = call("peer_chat", target_id=target, run_id="page-error", session_id="s", prompt="hello")
    assert not error["ok"] and error["error"] == "upstream_http_error" and error["after_event"] == 0
    assert "text" not in error and "frames" not in error
    assert "run_id=page-error、after_event=0" in _operation_failure_reason(error)
    first = call("peer_chat_query", target_id=target, run_id=error["run_id"], after_event=error["after_event"])
    second = call("peer_chat_query", target_id=target, run_id=error["run_id"], after_event=first["after_event"])
    assert first["text"] + second["text"] == "first second"
    assert second["state"] == "completed" and attempts == [0, 1, 0, 1]


@pytest.mark.parametrize("large_event", [False, True], ids=["128-events", "one-oversized-event"])
def test_peer_replay_is_bounded_by_utf8_sse_size_and_preserves_all_text(bridge, monkeypatch, large_event):
    from bridge_config import PEER_PAGE_BYTES

    module, listener = bridge
    monkeypatch.setattr(module.EVENTS, "start", lambda: None)
    peer = module.PEERS.create("agent", "alice")
    target = install(peer_id=peer["peer_id"], secret=peer["secret"])
    sample = '测\n"\\😀'  # JSON escaping and non-ASCII both affect the wire size.
    texts = [sample * 110_000] if large_event else [f"{i}:" + sample * 1500 for i in range(128)]
    page_sizes = []

    async def upstream(*args, **kwargs):
        events = [{"type": "text_delta", "content": text} for text in texts]
        events.append({"type": "done", "status": "completed"})
        return httpx.Response(200, text="".join(f"data: {json.dumps(e, ensure_ascii=False)}\n\n" for e in events))

    def forward(request):
        reply = listener.request(request.method, request.url.raw_path.decode(), headers=request.headers,
                                 content=request.content)
        if request.method == "GET" and request.url.path == "/peer/v1/chat":
            page_sizes.append(len(reply.content))
        return httpx.Response(reply.status_code, headers=reply.headers, content=reply.content)

    monkeypatch.setattr(module.UPSTREAM, "open_stream", upstream)
    mock_http(monkeypatch, forward, version=forward)
    with listener:
        result = call("peer_chat", target_id=target, session_id="long", run_id="large", prompt="hello")
    assert result["state"] == "completed" and result["text"] == "".join(texts)
    if large_event:
        assert result["frames"] > 2
    else:
        assert result["frames"] == 129
    assert len(page_sizes) > 1 and max(page_sizes) <= PEER_PAGE_BYTES


def test_oversized_legacy_journal_event_is_explicit_and_does_not_advance_cursor(bridge, monkeypatch):
    from agent_routes import _chat_keys
    from bridge_config import PEER_PAGE_BYTES

    module, listener = bridge
    row = module.PEERS.create("agent", "alice")
    headers = peer_headers(row)
    peer = module.PEERS.authenticate(headers["Authorization"], headers["X-Kemo-Peer-Id"], endpoint="/peer/v1/chat")
    session_id, run_id = _chat_keys(peer, "legacy", "large-event")
    module.RUNS.store.create(peer.peer_id, {"run_id": run_id, "session_id": session_id})
    for content in ("before", "x" * PEER_PAGE_BYTES):
        module.RUNS.store.append(peer.peer_id, run_id, json.dumps({"type": "text_delta", "content": content}))
    route_headers = {**headers, "X-Kemo-Run-Id": "large-event"}
    first = listener.get("/peer/v1/chat", params={"session_id": "legacy"}, headers=route_headers)
    assert first.status_code == 200 and '"after_event": 1' in first.text
    assert '"content": "before"' in first.text
    next_page = listener.get("/peer/v1/chat", params={"session_id": "legacy", "after_event": 1}, headers=route_headers)
    assert next_page.status_code == 413 and next_page.json() == {"detail": "peer_event_too_large"}
    assert next_page.headers["X-Kemo-Run-Id"] == "large-event"
    module.RUNS.store.set_status(peer.peer_id, run_id, "completed")

    def forward(request):
        reply = listener.request(request.method, request.url.raw_path.decode(), headers=request.headers,
                                 content=request.content)
        return httpx.Response(reply.status_code, headers=reply.headers, content=reply.content)

    target = install(peer_id=row["peer_id"], secret=row["secret"])
    mock_http(monkeypatch, forward, version=forward)
    assert call("peer_chat_submit", target_id=target, run_id="large-event", session_id="legacy",
                prompt="hello")["state"] == "running"
    assert call("peer_chat_query", target_id=target, run_id="large-event", after_event=1) == {
        "ok": False, "error": "peer_event_too_large", "run_id": "large-event", "after_event": 1,
    }


def test_peer_replay_catches_terminal_written_while_sending_previous_frame(bridge):
    from agent_routes import _chat_keys
    from bridge_config import PEER_CHAT_PATH, PEER_RUN_HEADER

    module, _ = bridge
    peer = module.PEERS.create("agent", "alice")
    headers = peer_headers(peer)
    peer_id = peer["peer_id"]
    identity = module.PEERS.authenticate(headers["Authorization"], peer_id, endpoint=PEER_CHAT_PATH)
    session_id, run_id = _chat_keys(identity, "catch-up", "r")
    store = module.RUNS.store
    store.create(peer_id, {"run_id": run_id, "session_id": session_id})
    store.append(peer_id, run_id, '{"type":"text_delta","content":"previous"}')

    async def app(scope, receive, send):
        async def on_send(message):
            if message["type"] == "http.response.body" and b'"content": "previous"' in message["body"]:
                store.append(peer_id, run_id, '{"type":"done"}')
                await module.RUNS._notify(run_id)
            await send(message)

        await module.app(scope, receive, on_send)

    async def query():
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://bridge.test") as client:
            return await asyncio.wait_for(client.get(
                PEER_CHAT_PATH, params={"session_id": "catch-up"}, headers={**headers, PEER_RUN_HEADER: "r"},
            ), timeout=3)

    reply = asyncio.run(query())
    assert reply.status_code == 200
    assert 'id: 2\ndata: {"type": "done", "status": "completed"}' in reply.text


def test_repeated_chat_polling_audits_auth_in_windows_and_text_once_per_run(bridge, monkeypatch):
    import agent_routes

    module, listener = bridge
    monkeypatch.setattr(module.EVENTS, "start", lambda: None)
    monkeypatch.setattr(agent_routes, "_PAGE_EVENTS", 1)
    peer = module.PEERS.create("agent", "alice")
    headers = peer_headers(peer)
    released = threading.Event()

    async def upstream(*args, **kwargs):
        while not released.is_set():
            await asyncio.sleep(0.01)
        return httpx.Response(200, text='data: {"type":"done","status":"completed"}\n\n')

    def counts():
        actions = [audit["action"] for audit in module.PEERS.audit_events(peer_id=peer["peer_id"])]
        return tuple(actions.count(action) for action in ("auth_ok", "message_received", "message_sent"))

    def poll(after=0):
        response = listener.get("/peer/v1/chat", params={"session_id": "polling", "after_event": after},
                                headers={**headers, "X-Kemo-Run-Id": "slow"})
        assert response.status_code == 200
        return response.text

    monkeypatch.setattr(module.UPSTREAM, "open_stream", upstream)
    with listener:
        try:
            for _ in range(2):
                receipt = listener.post("/peer/v1/chat", headers={**headers, "X-Kemo-Chat-Ack": "1"},
                                        json={"run_id": "slow", "session_id": "polling", "prompt": "no audit text"})
                assert '"accepted"' in receipt.text
            assert counts() == (1, 1, 0)
            identity = module.PEERS.authenticate(headers["Authorization"], peer["peer_id"], endpoint="/peer/v1/chat")
            _, run_id = agent_routes._chat_keys(identity, "polling", "slow")
            for i in range(1, 5):
                module.RUNS.store.append(peer["peer_id"], run_id, json.dumps({"type": "text_delta", "content": str(i)}))
                for _ in range(2):
                    assert f'"content": "{i}"' in poll(i - 1)
            assert counts() == (1, 1, 1)
            with module.PEERS.connection(write=True) as db:
                db.execute("UPDATE peer_audit SET created_at='2020-01-01T00:00:00+00:00' WHERE action='auth_ok'")
            released.set()
            assert '"status": "completed"' in poll(4)
            assert counts() == (2, 1, 1)
        finally:
            released.set()


def test_audit_retention_deletes_expired_rows_in_batches_but_keeps_live_run_audits(bridge, monkeypatch):
    import peer_store

    module, _ = bridge
    peers, store = module.PEERS, module.RUNS.store
    headers = peer_headers(peers.create("agent", "alice"))
    identity = peers.authenticate(headers["Authorization"], headers["X-Kemo-Peer-Id"], endpoint="/peer/v1/chat")
    user = identity.peer_id
    for run_id in ("still-running", "ended"):
        store.create(user, {"run_id": run_id, "session_id": "audit"})
        peers.audit("message_received", identity, run_id=run_id)
        peers.audit("message_sent", identity, run_id=run_id)
    peers.audit("message_received", identity)  # Old audit entries did not have a run ID.
    store.set_status(user, "ended", "completed")
    with peers.connection(write=True) as db:
        db.execute("UPDATE peer_audit SET created_at='2020-01-01T00:00:00+00:00' "
                   "WHERE action IN ('message_received','message_sent')")

    monkeypatch.setattr(peer_store, "_AUDIT_PRUNE_BATCH", 1)
    assert peers.prune_audit(store.path) is True
    assert sum(row["run_id"] == "ended" for row in peers.audit_events(peer_id=user)) == 1
    assert peers.prune_audit(store.path) is True
    assert peers.prune_audit(store.path) is False
    rows = {(row["action"], row["run_id"]) for row in peers.audit_events(peer_id=user)}
    assert rows == {("peer_create", None), ("auth_ok", None), ("message_received", None),
                    ("message_received", "still-running"), ("message_sent", "still-running")}
    assert store.get(user, "still-running")["status"] == "starting"
    peers.audit("message_sent", identity, run_id="ended")
    assert all(row["run_id"] != "ended" for row in peers.audit_events(peer_id=user))
    store.set_status(user, "still-running", "completed")
    monkeypatch.setattr(peer_store, "_AUDIT_PRUNE_BATCH", 256)
    peers.prune_audit(store.path)
    assert [row["action"] for row in peers.audit_events(peer_id=user)] == ["auth_ok", "peer_create"]


def test_peer_chat_total_wait_uses_effective_budget(bridge, monkeypatch):
    target = install()
    run_id = "wait-hint"

    def running(request):
        if request.method == "POST":
            return sse(run_id, 'data: {"type":"accepted"}\n\n')
        return sse(run_id, 'data: {"type":"page","after_event":0}\n\n')

    mock_http(monkeypatch, running)
    args = dict(target_id=target, session_id="wait", run_id=run_id, prompt="still running")
    result = call("peer_chat", **args, max_wait_seconds=0.6)
    assert result["state"] == "running"
    assert 0.59 <= result["waited_seconds"] < 1.5
    assert result["budget_remaining_seconds"] == 0
    assert result["next_action"] == {"command": "peer_chat_query", "params": {
        "target_id": target, "run_id": run_id, "after_event": 0,
    }}

    mock_http(monkeypatch, lambda request: running(request) if request.method == "POST" else
              sse(run_id, 'id: 1\ndata: {"type":"done","status":"completed"}\n\n'))
    result = call("peer_chat", **args, max_wait_seconds=900)
    assert result["state"] == "completed"
    assert result["budget_remaining_seconds"] == pytest.approx(600 - result["waited_seconds"], abs=0.001)


def test_retention_prunes_only_expired_peer_terminals_and_preserves_session_owner(bridge, monkeypatch):
    from bridge_client import _TERMINAL_RETENTION_SECONDS

    module, _ = bridge
    target = install(allowed_users=["alice", "bob"])
    posts = []

    def remote(request):
        if request.method == "POST":
            run_id = json.loads(request.content)["run_id"]
            posts.append(run_id)
            if run_id == "unknown":
                raise httpx.ReadTimeout("lost ACK")
            return sse(run_id, 'data: {"type":"accepted"}\n\n')
        run_id = request.headers["X-Kemo-Run-Id"]
        if run_id == "expired":
            return sse(run_id, 'id: 1\ndata: {"type":"done","status":"completed"}\n\n')
        if run_id == "recent":
            return sse(run_id, 'data: {"type":"page","after_event":0,"terminal":'
                              '{"type":"done","status":"failed","code":"bridge_internal",'
                              '"transient":false,"phase":"stream"}}\n\n')
        if run_id == "revoked":
            return httpx.Response(401)
        if run_id == "truncated":
            return sse(run_id, 'id: 1\ndata: {"type":"done","status":"completed"}')
        return sse(run_id, 'data: {"type":"page","after_event":0}\n\n')

    mock_http(monkeypatch, remote)

    def submit(run_id, *, user="alice", session_id=None):
        return call("peer_chat_submit", user=user, target_id=target, session_id=session_id or run_id,
                    run_id=run_id, prompt="run once")

    def query(run_id):
        return call("peer_chat_query", user="alice", target_id=target, run_id=run_id)

    expired = submit("expired")
    for run_id in ("recent", "truncated", "revoked", "running"):
        assert submit(run_id)["state"] == "running"
    assert submit("unknown")["state"] == "unknown"
    assert query("expired")["state"] == "completed"
    assert query("recent")["state"] == "failed"
    assert query("revoked")["error"] == "upstream_auth_rejected"
    assert query("truncated")["delivery_error"]["code"] == "upstream_stream_incomplete"

    path = module.BASE_DIR.parents[2] / "runtime" / "kemo_bridge_outbound.sqlite3"
    old = int(time.time()) - _TERMINAL_RETENTION_SECONDS - 1
    with closing(sqlite3.connect(path)) as db:
        assert set(db.execute("SELECT run_id FROM submission_terminals")) == {("expired",), ("recent",)}
        with db:
            db.execute("UPDATE submission_terminals SET observed_at=? WHERE run_id='expired'", (old,))
        # Pending queries still read while another transaction holds the writer lock.
        with db:
            db.execute("BEGIN IMMEDIATE")
            assert query("running")["state"] == "running"
        assert query("expired")["state"] == "completed"
        assert db.execute("SELECT observed_at FROM submission_terminals WHERE run_id='expired'").fetchone() == (old,)
        assert submit("expired") == expired
        assert posts.count("expired") == 1
        assert submit("new")["state"] == "running"
        assert set(db.execute("SELECT run_id FROM submissions")) == {
            ("recent",), ("truncated",), ("revoked",), ("running",), ("unknown",), ("new",),
        }
        assert set(db.execute("SELECT run_id FROM submission_terminals")) == {("recent",)}

    assert query("expired")["error"] == "run_not_found"
    assert submit("unknown")["state"] == "unknown"
    assert posts.count("unknown") == 1
    assert submit("new-bob", user="bob", session_id="expired")["error"] == "session_scope_conflict"


@pytest.mark.parametrize("finish, budget", [(14, 20), (18, 13)], ids=["terminal", "resume"])
def test_panel_and_peer_chat_wait_across_real_subscriptions(bridge, monkeypatch, finish, budget):
    import uvicorn

    from bridge_config import PEER_CHAT_PATH, peer_sse
    from plugins.expand_call.tool import run as expand_call
    from provider.schema import ChatResponse, ToolCall
    from run.engine import iter_request_events
    from tests.media_input_support import PROJECT, MediaProvider, make_root
    from web.app import create_app
    from web.auth import WebAuthConfig
    from web.service import WebRunService
    from web.services import module_panels

    resume = finish > budget
    if os.environ.get("KEMO_BRIDGE_LONG_WAIT_TESTS") == "1":
        finish, budget = (200 if resume else 60), 120
    module, _ = bridge
    root = module.BASE_DIR.parents[2]
    config, _ = make_root(root)
    config["expand"] = {"global_whitelist": ["kemo_bridge"]}
    (root / "config/global_config.yaml").write_text(json.dumps(config), "utf-8")
    shutil.copytree(PROJECT / "plugins/expand_call", root / "plugins/expand_call")
    config_path = module.BASE_DIR / "config.json"
    config = json.loads(config_path.read_text("utf-8"))
    config["port"] = 0  # Do not probe the real Bridge port from the panel status action.
    config_path.write_text(json.dumps(config), "utf-8")
    web = create_app(service=WebRunService(root), auth_config=WebAuthConfig())
    # This test compares panel access against a 12s subscription, not process
    # startup against the production panel's separate 0.5s deadline.
    monkeypatch.setattr(module_panels, "_STATUS_WAIT_SECONDS", 2.0)
    monkeypatch.setattr(module.EVENTS, "start", lambda: None)
    subscribed = threading.Event()
    remote_done = threading.Event()
    cursors = []
    subscriptions = []
    posts = []
    parts = ["开头。", "中段。", "倒数。", "结尾。"]

    class ReplyStream(httpx.AsyncByteStream):
        async def __aiter__(self):
            started = time.monotonic()
            for offset, part in zip((0, 9, finish - 2, finish), parts):
                await asyncio.sleep(max(0, started + offset - time.monotonic()))
                yield peer_sse({"type": "text_delta", "content": part})
            remote_done.set()
            yield peer_sse({"type": "done", "metadata": {"status": "completed", "committed": True,
                                                        "final_item_ids": ["end"], "text": parts[-1]}})

    async def upstream(method, path, *, json_body, sse):
        posts.append(json_body)
        return httpx.Response(200, stream=ReplyStream())

    async def app(scope, receive, send):
        if scope["type"] != "http" or scope["method"] != "GET" or scope["path"] != PEER_CHAT_PATH:
            app = web if scope["type"] == "http" and scope["path"].startswith("/api/") else module.app
            await app(scope, receive, send)
            return
        start = time.monotonic()
        params = parse_qs(scope["query_string"].decode())
        cursors.append((params["session_id"][0], int(params["after_event"][0])))
        subscribed.set()
        try:
            await module.app(scope, receive, send)
        finally:
            subscriptions.append(time.monotonic() - start)

    monkeypatch.setattr(module.UPSTREAM, "open_stream", upstream)
    peer = module.PEERS.create("agent", "alice")
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        _, port = sock.getsockname()
        server = uvicorn.Server(uvicorn.Config(app, ws="none", log_level="error", timeout_graceful_shutdown=1))
        worker = threading.Thread(target=server.run, kwargs={"sockets": [sock]}, daemon=True)
        worker.start()

        def invoke(command, timeout, **params):
            return expand_call(
                "global", "kemo_bridge", command, params, timeout, context={"root": root, "user": "alice"},
            )["result"]

        def from_agent(timeout, **params):
            provider = MediaProvider([
                ChatResponse(text="", tool_calls=[ToolCall("remote-task", "expand_call", {
                    "scope": "global", "module": "kemo_bridge", "command": "peer_chat",
                    "timeout": timeout, "params": params,
                })]),
                ChatResponse(text="收到对端正式答复。"),
            ])
            events = list(iter_request_events({
                "user": "alice", "source": "cli", "session_id": "outbound", "prompt": "让对端完成任务",
            }, root=root, provider_factory=lambda _: provider))
            results = [event for event in events if event.type == "tool_call_result" and event.tool_name == "expand_call"]
            assert [event.metadata["status"] for event in results] == ["running", "completed"]
            assert events[-1].metadata["text"] == "收到对端正式答复。"
            assert len(provider.requests) == 2
            follow_up = provider.requests[1].model_dump_json()
            assert "final_text" in follow_up and parts[-1] in follow_up
            return results[-1].result["result"]["result"]

        try:
            deadline = time.monotonic() + 5
            while not server.started and worker.is_alive() and time.monotonic() < deadline:
                time.sleep(0.02)
            assert server.started
            url = f"http://127.0.0.1:{port}"
            target = install(url=url, allowed_users=["alice"], peer_id=peer["peer_id"], secret=peer["secret"])
            with ThreadPoolExecutor(max_workers=1) as threads, httpx.Client(base_url=url, timeout=3, trust_env=False) as client:
                idle = client.get("/api/users/alice/module-workspaces/expand/global/kemo_bridge/panel")
                idle.raise_for_status()
                assert idle.json()["panel"]["containers"][0]["data"]["bridge_state"] == "待配置"
                args = {"target_id": target, "run_id": "slow-run", "session_id": "original", "prompt": "long task"}
                submitted = (threads.submit(invoke, "peer_chat", budget + 10, **args, max_wait_seconds=budget)
                             if resume else threads.submit(from_agent, budget + 10, **args))
                assert subscribed.wait(8), "real control subprocess did not subscribe"
                for prefix in ("expand", "module-workspaces/expand"):
                    started = time.monotonic()
                    response = client.get(f"/api/users/alice/{prefix}/global/kemo_bridge/panel")
                    elapsed = time.monotonic() - started
                    response.raise_for_status()
                    panel = response.json()
                    assert panel["panel_error"] == "" and panel["config_revision"]
                    status = panel["panel"]["containers"][0]
                    if prefix.startswith("module-workspaces"):
                        assert status["data_error"] == "" and status["data"]["bridge_state"] == "待配置"
                    else:
                        assert elapsed < 1
                    assert not submitted.done() and not remote_done.is_set()
                    print(f"panel {prefix} during {budget}s peer_chat: HTTP {response.status_code}, {elapsed * 1000:.2f} ms", flush=True)
                result = submitted.result(timeout=budget + 5)
            if resume:
                assert result["waited_seconds"] == pytest.approx(budget, abs=1.5)
            else:
                # The host measures both subprocesses as well as the remote wait.
                assert finish <= result["waited_seconds"] < budget + 5
            text = result["text"]
            print(f"peer run {finish}s: state={result['state']}, waited={result['waited_seconds']}s, "
                  f"cursor={result['after_event']}, next_action={result['next_action']}", flush=True)
            if resume:
                assert (result["state"], text, result["after_event"]) == ("running", "".join(parts[:2]), 2)
                assert result["budget_remaining_seconds"] == 0 and not remote_done.is_set()
                assert result["next_action"] == {"command": "peer_chat_query", "params": {
                    "target_id": target, "run_id": "slow-run", "after_event": 2,
                }}
                started = time.monotonic()
                follow = result["next_action"]
                params = dict(follow["params"])
                while result["state"] == "running":
                    assert time.monotonic() - started < finish - budget + 15
                    result = invoke(follow["command"], 20, **params)
                    params["after_event"] = result["after_event"]
                    text += result["text"]
                print(f"resume: state={result['state']}, elapsed={time.monotonic() - started:.3f}s, "
                      f"cursor={result['after_event']}, text={text}", flush=True)
            else:
                assert result["next_action"] is None
            assert (result["state"], text, result["after_event"]) == ("completed", "".join(parts), 5)
            assert result["final_text"] == parts[-1]
            assert all(session == "original" for session, _ in cursors)
            assert cursors[0][1] == 0 and 2 <= cursors[1][1] < 5 and len(subscriptions) == len(cursors)
            assert max(subscriptions) < 15
            if not resume:
                assert max(subscriptions) >= 11
            else:
                assert subscriptions[0] < budget
            print(f"SSE subscriptions: {len(cursors)}, longest={max(subscriptions):.3f}s", flush=True)
            assert len(posts) == 1
        finally:
            server.should_exit = True
            worker.join(timeout=5)
            assert not worker.is_alive()
