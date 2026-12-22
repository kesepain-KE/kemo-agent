import httpx

from conftest import peer_headers


def test_authenticated_phone_can_read_its_own_cron_body(bridge, monkeypatch):
    module, client = bridge
    phone = module.PEERS.create("device", "alice")
    agent = module.PEERS.create("agent", "alice")

    async def upstream(method, path):
        assert method == "GET" and path == "/api/users/alice/tasks/crons/cron_0fabba98"
        return {"user": "alice", "cron_task": {"task_id": "cron_0fabba98", "prompt": "Summarize today's notes."}}

    monkeypatch.setattr(module.UPSTREAM, "request_json", upstream)
    path = "/v1/cron/cron_0fabba98?user=bob"
    assert client.get(path).status_code == 401
    assert client.get(path, headers=peer_headers(agent)).status_code == 403
    assert client.get("/v1/cron/invalid-id", headers=peer_headers(phone)).status_code == 422
    response = client.get(path, headers=peer_headers(phone))
    assert response.status_code == 200
    assert response.json()["cron_task"]["prompt"] == "Summarize today's notes."


def test_sense_inventory_keeps_sources_without_injected_markdown(bridge, monkeypatch):
    module, client = bridge
    phone = module.PEERS.create("device", "alice")

    async def upstream(method, path, **options):
        if path == "/api/users/alice/sense":
            return {"sources": [
                {"id": "active", "display_name": "Active", "injected_markdown": " # Seen ",
                 "collected_markdown": "private", "panel": {"config": "private"}},
                {"id": "inactive", "display_name": "Inactive", "injected_markdown": "  ",
                 "active_for_main_agent": True, "collected_markdown": "private"},
            ]}
        assert (method, path) == ("GET", "/api/users/alice/memory/summary")
        return {"user": "alice", "summary": {"total": 1}, "items": [
            {"memory_ref": "seven_days:Notes.md", "filename": "Notes.md", "tier": "seven_days",
             "preview": "safe preview", "classification_state": "ready", "path": "/private/Notes.md",
             "content": "full body must not be in list"},
        ]}

    monkeypatch.setattr(module.UPSTREAM, "request_json", upstream)
    assert client.get("/v1/senses", headers=peer_headers(phone)).json() == {"sources": [
        {"id": "active", "display_name": "Active", "data": "# Seen"},
        {"id": "inactive", "display_name": "Inactive", "active_for_main_agent": True, "data": None},
    ]}
    memory = client.get("/v1/memory/summary", headers=peer_headers(phone))
    assert memory.status_code == 200
    assert memory.json()["items"] == [{
        "memory_ref": "seven_days:Notes.md", "filename": "Notes.md", "tier": "seven_days",
        "preview": "safe preview", "classification_state": "ready",
    }]
    assert memory.headers["cache-control"] == "private, no-store"


def test_disabling_prompt_injection_keeps_inventory_but_omits_preview_data(bridge, monkeypatch):
    module, client = bridge
    headers = peer_headers(module.PEERS.create("device", "alice"))

    async def upstream(method, path, **kwargs):
        assert method == "GET"
        if path == "/api/users/alice/sense":
            return {
                "source_policy": {"perception": {"prompt_injection": False}},
                "sources": [{"id": "clock", "injected_markdown": "preview"}],
            }
        assert path == "/api/users/alice/expand"
        return {
            "source_policy": {"expand": {"prompt_injection": False}},
            "expands": [{"scope": "global", "items": [{"id": "status", "data_injected_markdown": "preview"}]}],
        }

    monkeypatch.setattr(module.UPSTREAM, "request_json", upstream)
    assert client.get("/v1/senses", headers=headers).json() == {"sources": [{"id": "clock", "data": None}]}
    expands = client.get("/v1/expands/data", headers=headers).json()
    assert expands["expands"] == [{"scope": "global", "items": [{"id": "status", "data": None}]}]
    assert expands["summary"]["modules"] == 1 and expands["summary"]["with_data"] == 0


def test_knowledge_preview_uses_only_fixed_scopes_and_bound_user(bridge, monkeypatch):
    module, client = bridge
    phone = module.PEERS.create("device", "alice")
    agent = module.PEERS.create("agent", "alice")
    calls = []

    async def upstream(method, path, *, params, read_timeout):
        calls.append((method, path, params))
        assert read_timeout > 45
        return httpx.Response(200, headers={"content-type": "application/pdf"}, content=b"%PDF-preview")

    monkeypatch.setattr(module.UPSTREAM, "open_stream", upstream)
    params = {"path": "reports/q1.pptx", "user": "bob"}
    assert client.get("/v1/knowledge/user/preview", params=params).status_code == 401
    assert client.get("/v1/knowledge/user/preview", params=params, headers=peer_headers(agent)).status_code == 403
    assert client.get("/v1/knowledge/download/preview", params=params, headers=peer_headers(phone)).status_code == 422
    assert client.get("/v1/knowledge/user/download", params=params, headers=peer_headers(agent)).status_code == 403
    assert calls == []
    response = client.get("/v1/knowledge/user/preview", params=params, headers=peer_headers(phone))
    assert response.status_code == 200 and response.content == b"%PDF-preview"
    assert response.headers["content-type"] == "application/pdf"
    assert response.headers["cache-control"] == "private, no-store"
    original = client.get("/v1/knowledge/user/download", params=params, headers=peer_headers(phone))
    assert original.status_code == 200 and original.headers["content-disposition"].startswith("attachment; ")
    assert calls == [
        ("GET", "/api/users/alice/knowledge/user/preview", {"path": "reports/q1.pptx"}),
        ("GET", "/api/users/alice/knowledge/user/download", {"path": "reports/q1.pptx"}),
    ]


def test_knowledge_preview_does_not_send_html_or_forward_redirects(bridge, monkeypatch):
    module, client = bridge
    phone = module.PEERS.create("device", "alice")
    path = "/v1/knowledge/user/preview?path=notes.txt"

    for status, content_type in ((200, "text/html"), (307, "application/pdf")):
        response = httpx.Response(status, headers={"content-type": content_type}, content=b"not a preview")

        async def upstream(*args, **kwargs):
            return response

        monkeypatch.setattr(module.UPSTREAM, "open_stream", upstream)
        assert client.get(path, headers=peer_headers(phone)).status_code == 502
        assert response.is_closed


def test_phone_version_reads_framework_release_not_web_health_protocol(bridge, monkeypatch):
    module, client = bridge
    phone = module.PEERS.create("device", "alice")
    agent = module.PEERS.create("agent", "alice")
    version = {"name": "kemo-agent", "version": "2.1.0", "components": [{"id": "core", "version": "2.1.0"}]}

    async def upstream(method, path):
        assert (method, path) == ("GET", "/api/version")
        return version

    monkeypatch.setattr(module.UPSTREAM, "request_json", upstream)
    path = "/v1/framework/version"
    assert client.get(path, headers=peer_headers(agent)).status_code == 403
    assert client.get(path, headers=peer_headers(phone)).json() == version
