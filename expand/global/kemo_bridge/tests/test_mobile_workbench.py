from pathlib import Path
from uuid import uuid4

import httpx
import pytest

from conftest import peer_headers


@pytest.fixture
def framework(bridge, tmp_path, monkeypatch):
    from web.app import create_app
    from web.service import WebRunService

    config = tmp_path / "config"
    config.mkdir()
    (config / "global_config.yaml").write_text("{}", encoding="utf-8")
    service = WebRunService(tmp_path)
    web = create_app(root=tmp_path, service=service)
    upstream = httpx.AsyncClient(base_url="http://localhost", transport=httpx.ASGITransport(app=web))
    monkeypatch.setattr(bridge[0].UPSTREAM, "client", upstream)
    return service


def test_phone_health_checks_upstream_not_just_device_auth(bridge, framework, monkeypatch):
    module, client = bridge
    headers = peer_headers(module.PEERS.create("device", "alice"))
    agent = peer_headers(module.PEERS.create("agent", "alice"))
    assert client.get("/v1/health", headers=agent).status_code == 403
    assert client.get("/v1/health", headers=headers).json()["upstream"] == "online"

    async def down():
        raise httpx.ConnectError("synthetic network failure")

    monkeypatch.setattr(module.UPSTREAM, "health", down)
    assert client.get("/v1/health", headers=headers).json()["upstream"] == "offline"


def test_history_rename_and_delete_with_real_cardstream_presence(bridge, framework, tmp_path):
    from run.history import find_record
    from run.history.web_lifecycle import active_session_lease_clients

    module, client = bridge
    phone = module.PEERS.create("device", "alice")
    headers = peer_headers(phone)
    another = peer_headers(module.PEERS.create("device", "alice"))
    endpoint = "/v1/conversations/active"
    active = client.get(endpoint, headers=headers).json()
    sid = active["session"]["session_id"]
    assert client.get(endpoint + "?client_id=forged_id", headers=headers).json()["session"]["session_id"] == sid
    assert client.get(endpoint, headers=another).json()["session"]["session_id"] != sid
    path = f"/v1/conversations/{sid}"
    with client.websocket_connect(f"/v1/ws?session_id={sid}", headers=headers) as sock:
        assert sock.receive_json()["type"] == "connected"
        leases = active_session_lease_clients(tmp_path, "alice", "app", sid)
        assert leases == [active["client_id"]]
        assert client.patch(path, json={"title": "Phone QA"}, headers=headers).json()["session"]["title"] == "Phone QA"
        assert client.patch(path, json={"title": "X", "pinned": True}, headers=headers).status_code == 422
        assert client.delete(path, headers=another).status_code == 409
        assert find_record(tmp_path, "alice", "app", sid) is not None
        assert client.delete(path, headers=headers).json()["deleted"] is True
    assert find_record(tmp_path, "alice", "app", sid) is None


def test_bulk_delete_skips_live_phone_sessions_and_preserves_other_channels(bridge, framework, tmp_path):
    from run.history import find_record, reserve_session

    module, client = bridge
    headers = peer_headers(module.PEERS.create("device", "alice"))
    for source, sid in (("app", "idle-phone"), ("app", "running-phone"),
                        ("app", "kb_external"), ("web", "web-stays")):
        reserve_session(tmp_path, "alice", source, sid)
    run_id = uuid4().hex
    module.RUNS.store.create("alice", {"run_id": run_id, "session_id": "running-phone", "prompt": "synthetic"})
    module.RUNS.store.create("alice", {"run_id": "completed-run", "session_id": "idle-phone", "prompt": "synthetic"})
    module.RUNS.store.set_status("alice", "completed-run", "completed")
    assert client.delete("/v1/conversations/running-phone", headers=headers).status_code == 409
    assert client.delete("/v1/conversations/kb_external", headers=headers).status_code == 404
    assert client.patch("/v1/conversations/kb_external", json={"title": "X"}, headers=headers).status_code == 404
    assert client.post("/v1/conversations/kb_external/compress", headers=headers).status_code == 404
    assert client.post("/v1/chat", json={"session_id": "kb_external", "prompt": "X"}, headers=headers).status_code == 404
    assert {row["session_id"] for row in client.get("/v1/conversations", headers=headers).json()["sessions"]} == {
        "idle-phone", "running-phone",
    }
    assert client.delete("/v1/conversations", headers=headers).status_code == 403
    result = client.post("/v1/conversations/bulk-delete", headers=headers)
    assert result.json() == {"deleted_session_ids": ["idle-phone"], "skipped_sessions": 1, "failed_sessions": 0}
    assert module.RUNS.store.get("alice", run_id)["session_id"] == "running-phone"
    with pytest.raises(KeyError):
        module.RUNS.store.get("alice", "completed-run")
    for source, sid in (("app", "running-phone"), ("app", "kb_external"), ("web", "web-stays")):
        assert find_record(tmp_path, "alice", source, sid) is not None


def test_file_copy_rename_trash_respects_device_grants(bridge, framework, tmp_path):
    module, client = bridge
    phone = module.PEERS.create("device", "alice")
    headers = peer_headers(phone)
    other_peer = module.PEERS.create("device", "alice")
    another = peer_headers(other_peer)
    agent = peer_headers(module.PEERS.create("agent", "alice"))
    download = tmp_path / "users/alice/download"
    download.mkdir()
    (download / "QA.txt").write_bytes(b"synthetic data")
    grant = module.GRANTS.register(phone["peer_id"], str(download / "QA.txt"), "file")["grant_id"]
    change = "/v1/files/download/change"
    lookup = "/v1/files/download/grant"
    preview = "/v1/files/download/preview"
    args = {"params": {"path": "QA.txt"}}
    for path in (lookup, preview):
        assert client.get(path, **args, headers=another).json()["error"] == "artifact_not_granted"
        assert client.get(path, **args, headers=agent).status_code == 403
    assert client.get(preview, **args, headers=headers).content == b"synthetic data"
    assert client.get(lookup, **args, headers=headers).json()["grant_id"] == grant
    stale = download / "copy.txt"
    stale.write_bytes(b"previous synthetic file")
    stale_grant = module.GRANTS.register(other_peer["peer_id"], str(stale), "file")["grant_id"]
    stale.unlink()
    copy = {"action": "copy", "name": "copy.txt"}
    assert client.post(change, **args, json=copy, headers=another).status_code == 403
    assert client.post(change, **args, json=copy, headers=headers).json()["path"] == "copy.txt"
    assert client.post(change, **args, json=copy, headers=headers).status_code == 409
    assert (download / "copy.txt").read_bytes() == b"synthetic data"
    assert client.get(f"/v1/artifacts/{stale_grant}/content", headers=another).status_code == 403
    copy_grant = client.get(lookup, params={"path": "copy.txt"}, headers=headers).json()["grant_id"]
    assert client.get(f"/v1/artifacts/{copy_grant}/content", headers=another).status_code == 403
    assert client.post(change, **args, json={"action": "rename", "name": "new.txt"}, headers=headers).status_code == 200
    content = f"/v1/artifacts/{grant}/content"
    assert client.get(content, headers=headers).content == b"synthetic data"
    assert client.post(change, params={"path": "new.txt"}, json={"action": "trash"}, headers=headers).json()["trashed"]
    assert not (download / "new.txt").exists()
    assert next((download / ".mobile-trash").glob("*/new.txt")).read_bytes() == b"synthetic data"
    (download / "new.txt").write_bytes(b"new file")
    assert client.get(content, headers=headers).status_code == 403
    assert client.get("/v1/files/download", **args, headers=headers).status_code == 403


def test_knowledge_and_upload_are_bound_user_areas(bridge, framework, tmp_path):
    module, client = bridge
    headers = peer_headers(module.PEERS.create("device", "alice"))
    other = peer_headers(module.PEERS.create("device", "bob"))
    for root in ("users/alice/knowledge", "users/bob/knowledge", "knowledge/share", "knowledge/global"):
        path = tmp_path / root
        path.mkdir(parents=True)
        (path / "notes.md").write_text(root, encoding="utf-8")
    for scope, expected in (("user", "users/alice/knowledge"), ("shared", "knowledge/share"), ("global", "knowledge/global")):
        path = f"/v1/knowledge/{scope}"
        params = {"path": "notes.md", "user": "bob"}
        assert client.get(path + "/download", params=params, headers=headers).text == expected
        result = client.post(path + "/change", params=params, json={"action": "trash"}, headers=headers)
        assert result.status_code == (200 if scope == "user" else 403)
    (tmp_path / "users/alice/knowledge/kemo-graph-storage").mkdir()
    (tmp_path / "users/alice/knowledge/kemo-graph-storage/internal.txt").write_text("internal", encoding="utf-8")
    for path in ("../bob/knowledge/notes.md", ".mobile-trash", "kemo-graph-storage/internal.txt", "C:/notes.md"):
        assert client.get("/v1/knowledge/user/preview", params={"path": path}, headers=headers).status_code == 400
    uploaded = client.post("/v1/upload", files={"file": ("document.txt", b"phone")}, headers=headers).json()
    assert uploaded["relative_path"] == "document.txt"
    params = {"path": uploaded["relative_path"], "user": "bob"}
    assert client.get("/v1/files/upload/preview", params=params, headers=headers).content == b"phone"
    assert client.get("/v1/files/upload/content", params=params, headers=other).status_code == 404
    assert (tmp_path / Path("users/bob/knowledge/notes.md")).read_text() == "users/bob/knowledge"


@pytest.mark.parametrize("prompt", ["A synthetic prompt", ""])
def test_retry_uses_cardstream_integration_id_and_count_and_preserves_raw(bridge, framework, tmp_path, prompt):
    from run.cards import CardStore, IntegrationStore

    module, client = bridge
    headers = peer_headers(module.PEERS.create("device", "alice"))
    sid = client.get("/v1/conversations/active", headers=headers).json()["session"]["session_id"]
    store = CardStore(tmp_path, "alice")
    original = IntegrationStore(store, "app", sid, "qa-retry")
    original.start()
    attachments = [] if prompt else [{"name": "phone.txt", "scope": "file_upload", "relative_path": "phone.txt"}]
    store.append("app", sid, original.id, "user_text", {"text": prompt, "attachments": attachments}, level="initial")
    original.finish("failed", final_payload={"text": "The original partial response"})
    endpoint = f"/v1/conversations/{sid}/withdraw-integration"
    history = client.get(f"/v1/conversations/{sid}/messages", headers=headers).json()
    body = {"expected_integration_count": history["pagination"]["integration_count"], "prompt": prompt}
    assert client.post(endpoint, headers=headers, json=body).status_code == 422
    body["expected_integration_id"] = history["cards"][0]["integration_id"]
    for invalid in ({"expected_integration_count": 2}, {"prompt": "Wrong prompt"}, {"expected_integration_id": "stale"}):
        assert client.post(endpoint, headers=headers, json={**body, **invalid}).status_code == 409
    missing = {**body, "uploaded_files": ["missing.txt"]}
    assert client.post(endpoint, headers=headers, json=missing).status_code == 404
    result = client.post(endpoint, headers=headers, json=body)
    assert result.status_code == 200
    assert result.json()["integration_id"] == original.id
    assert client.post(endpoint, headers=headers, json=body).status_code == 409
    assert result.json()["withdrawn"] is True and result.json()["raw_preserved"] is True
    assert [card.raw_payload["text"] for card in store.raw_page("app", sid, limit=10)] == [
        prompt, "The original partial response",
    ]


def test_active_run_discovery_uses_verified_device_and_can_recover_by_stored_session(bridge):
    module, client = bridge
    device = module.PEERS.create("device", "alice")
    other = module.PEERS.create("device", "bob")
    identity = module.PEERS.authenticate("Bearer " + device["secret"], device["peer_id"], endpoint="test")
    module.RUNS.store.create("alice", {
        "run_id": "active-mobile-run", "session_id": "current-session",
        "client_id": module.device_lease_id(identity), "prompt": "synthetic",
    })
    module.RUNS.store.create("alice", {
        "run_id": "older-mobile-run", "session_id": "old-session",
        "client_id": "app_legacy-id", "prompt": "synthetic",
    })
    current = client.get("/v1/runs/active?client_id=app_legacy-id", headers=peer_headers(device)).json()
    assert [row["run_id"] for row in current["runs"]] == ["active-mobile-run"]
    restored = client.get("/v1/runs/active?session_id=old-session", headers=peer_headers(device)).json()
    assert [row["run_id"] for row in restored["runs"]] == ["older-mobile-run"]
    assert client.get("/v1/runs/active?session_id=old-session", headers=peer_headers(other)).json() == {"runs": []}


def test_phone_history_pages_and_tool_detail_stay_in_bound_app_session(bridge, framework, tmp_path):
    from run.cards import CardStore, IntegrationStore

    module, client = bridge
    headers = peer_headers(module.PEERS.create("device", "alice"))
    other = peer_headers(module.PEERS.create("device", "bob"))
    sid = client.get("/v1/conversations/active", headers=headers).json()["session"]["session_id"]
    store = CardStore(tmp_path, "alice")
    receipt = None
    for iid in ("phone-turn-one", "phone-turn-two"):
        turn = IntegrationStore(store, "app", sid, iid)
        turn.start()
        store.append("app", sid, iid, "user_text", {"text": iid}, level="initial", event_key=f"{iid}:initial")
        if receipt is None:
            call, _ = turn.register_tool("phone-call", {"name": "file", "arguments": {"path": "x" * 300}})
            receipt = turn.tool_result(call["execution_id"], {"ok": True, "result": "detail-only"},
                                       status="completed", duration_ms=40)
        turn.request_started()
        turn.request_finished(accepted_seq=store.snapshot("app", sid).last_seq)
        turn.finish("completed", final_payload={"text": f"reply {iid}"})

    url = f"/v1/conversations/{sid}/messages"
    response = client.get(url, params={"view": "turns", "limit": 1, "source": "web", "user": "bob"}, headers=headers)
    assert response.status_code == 200 and response.headers["Cache-Control"] == "private, no-store"
    tail = response.json()
    assert "user_messages" not in tail and "integration_traces" not in tail
    assert tail["pagination"]["cursor_unit"] == "integration"
    assert [row["integration_id"] for row in tail["integrations"]] == ["phone-turn-two"]
    first = client.get(url, headers=headers, params={"view": "turns", "limit": 1,
                      "before": tail["pagination"]["next_before"]}).json()
    assert first["integrations"][0]["has_process"] is True
    process = client.get(url, headers=headers, params={"view": "process", "integration_id": "phone-turn-one"}).json()
    assert "detail-only" not in str(process)
    seq = next(card["tool"]["detail_seq"] for card in process["cards"] if "tool" in card)
    assert seq == receipt.seq
    detail = {"view": "tool", "tool_seq": seq, "integration_id": "phone-turn-one"}
    assert "detail-only" in client.get(url, headers=headers, params=detail).json()["cards"][0]["tool"]["result_text"]
    assert client.get(url, headers=headers, params={**detail, "integration_id": "phone-turn-two"}).status_code == 404
    assert client.get(url, headers=other, params=detail).status_code == 404
    assert client.get(url, headers=headers, params={"view": "process", "integration_id": "phone-turn-one",
                                                    "before": 3, "after": 0}).status_code == 422


def test_phone_status_snapshot_is_scoped_to_the_selected_app_session(bridge, framework):
    module, client = bridge
    headers = peer_headers(module.PEERS.create("device", "alice"))
    other = peer_headers(module.PEERS.create("device", "bob"))
    sid = client.get("/v1/conversations/active", headers=headers).json()["session"]["session_id"]
    params = {"sections": "summary", "session_id": sid}
    response = client.get("/v1/status", params=params, headers=headers)
    assert response.status_code == 200
    assert response.headers["cache-control"] == "private, no-store"
    context = response.json()["runtime"]["context"]
    assert context["available"] is True
    snapshot = context["context_snapshot"]
    assert snapshot["total_tokens"] == context["used_tokens"]
    assert snapshot["input_limit_tokens"] == context["max_tokens"]
    assert snapshot["total_tokens"] == sum(snapshot[key] for key in (
        "system_prompt_tokens", "tool_schema_tokens", "conversation_tokens", "summary_tokens", "other_tokens",
    ))
    assert snapshot["context_policy"]["scope"] == "default"
    assert client.get("/v1/status", params=params, headers=other).json()["runtime"]["context"] == {"available": False}


def test_mobile_account_reports_match_framework_without_reserving_a_session(bridge, framework, tmp_path):
    from run.cards import CardStore, IntegrationStore
    from run.cards.usage import counts, identity, record

    module, client = bridge
    headers = peer_headers(module.PEERS.create("device", "alice"))
    agent = peer_headers(module.PEERS.create("agent", "alice"))
    path = "/v1/runtime/tokens"
    params = {"period": "7d", "dimension": "model", "page_size": 5}
    assert client.get(path, headers=agent).status_code == 403
    assert client.get(path, headers=headers, params={"period": "invalid"}).status_code == 422
    report = client.get(path, headers=headers, params={**params, "user": "bob"})
    assert report.status_code == 200 and report.headers["Cache-Control"] == "private, no-store"
    assert report.json() == framework.token_consumption("alice", page=1, **params)
    report = client.get("/v1/status?sections=summary,storage", headers=headers)
    assert report.status_code == 200
    assert report.json()["resolved_session_id"] is None
    status = report.json()["runtime"]
    assert status["context"]["available"] is False
    assert set(status) == {"included_sections", "generated_at", "storage", "context"}
    assert "logs" not in {item["key"] for item in status["storage"]["databases"]}
    assert client.get("/v1/status?sections=bad", headers=headers).status_code == 422
    assert not (tmp_path / "users/alice/history/cards.sqlite3").exists()
    cards = CardStore(tmp_path, "alice")
    turn = IntegrationStore(cards, "app", "usage-session", "usage-turn")
    turn.start()
    with cards.db(write=True) as db:
        record(db, turn.usage_scope, identity("request", turn.id), "request", counts({
            "input_tokens": 100, "output_tokens": 20, "cached_input_tokens": 60,
        }), model="sample-model")
    result = client.get(path, headers=headers, params=params).json()
    assert result == framework.token_consumption("alice", page=1, **params)
    assert result["tokens"]["total_tokens"] == 120 and result["rows"][0]["id"] == "sample-model"


def test_new_optional_reads_are_device_only_and_use_real_framework(bridge, framework, tmp_path, monkeypatch):
    from run.cards import CardStore, IntegrationStore

    module, client = bridge
    headers = peer_headers(module.PEERS.create("device", "alice"))
    agent = peer_headers(module.PEERS.create("agent", "alice"))
    sid = client.get("/v1/conversations/active", headers=headers).json()["session"]["session_id"]
    prefix = f"/v1/conversations/{sid}"
    assert client.get(prefix + "/summary-card", headers=headers).json()["summary"] is None
    assert client.get(prefix + "/todo", headers=headers).json() == {"board": None}
    assert client.get(prefix + "/decisions", headers=headers).json()["source"] == "app"
    answer = prefix + "/decisions/missing/answer"
    assert client.post(answer, json={"option_id": "one", "text": "also text"}, headers=headers).status_code == 422
    assert client.post(answer, json={"text": "answer"}, headers=agent).status_code == 403
    (tmp_path / "users/alice/user_config.yaml").write_text("interactive_decisions: {enabled: true}\n", encoding="utf-8")
    turn = IntegrationStore(CardStore(tmp_path, "alice"), "app", sid, "decision-turn")
    turn.start()
    execution, _ = turn.register_tool("decision-call", {"name": "user_decision", "arguments": {
        "action": "ask", "title": "Choose", "question": "Which option?",
        "options": [{"id": "one", "label": "One"}, {"id": "two", "label": "Two"}],
    }})
    pending = client.get(prefix + "/decisions", headers=headers).json()["decisions"]
    assert pending[0]["decision_id"] == execution["execution_id"] and pending[0]["status"] == "pending"
    answer = prefix + f"/decisions/{execution['execution_id']}/answer"
    result = client.post(answer, json={"option_id": "one"}, headers=headers)
    assert result.status_code == 200 and result.json()["decision"]["status"] == "answered"
    assert client.post(answer, json={"option_id": "two"}, headers=headers).status_code == 409
    assert client.get(prefix + "/decisions", headers=headers).json()["decisions"] == []
    assert client.get("/v1/history/tags", headers=headers).json()["tags"] == []
    assert client.get("/v1/conversations?tag_id=1&tag_id=2", headers=headers).status_code == 422
    assert client.get("/v1/conversations?archive_date=2026-02-30", headers=headers).status_code == 422
    assert client.get("/v1/memory/summary?user=bob", headers=headers).json()["user"] == "alice"
    assert client.post("/v1/memory/summary", json={"query": "absent"}, headers=headers).json()["items"] == []
    assert client.get("/v1/memory/summary", headers=agent).status_code == 403
    assert client.delete("/v1/memory/item?tier=permanent&filename=note.md", headers=headers).status_code == 403

    def models(user):
        assert user == "alice"
        return {"protocol": "chat", "data": [{"id": "model-one"}]}

    monkeypatch.setattr(framework, "chat_provider_models", models)
    assert client.get("/v1/models?user=bob", headers=headers).json()["data"] == [{"id": "model-one"}]
