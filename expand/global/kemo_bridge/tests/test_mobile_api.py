"""Contracts for the 3.1 mobile facade; no Android code is involved."""
from conftest import peer_headers


def test_runtime_tokens_forwards_filters_and_rejects_unknown_enums(bridge, monkeypatch):
    module, client = bridge
    phone = module.PEERS.create("device", "alice")
    agent = module.PEERS.create("agent", "alice")
    calls = []

    async def upstream(method, path, **options):
        calls.append((method, path, options["params"]))
        return {"tokens": {"total_tokens": 7}, "rows": [], "more": False, "retention_days": 30}

    monkeypatch.setattr(module.UPSTREAM, "request_json", upstream)
    path = "/v1/runtime/tokens"
    assert client.get(path, headers=peer_headers(agent)).status_code == 403
    assert client.get(path + "?period=bad", headers=peer_headers(phone)).status_code == 422
    assert client.get(path + "?dimension=bad", headers=peer_headers(phone)).status_code == 422
    assert client.get(path + "?page=0", headers=peer_headers(phone)).status_code == 422
    response = client.get(path + "?period=7d&dimension=tool&page=2&page_size=10&tool=shell&model=m", headers=peer_headers(phone))
    assert response.status_code == 200
    assert response.headers["cache-control"] == "private, no-store"
    assert calls == [("GET", "/api/users/alice/runtime/tokens", {
        "period": "7d", "dimension": "tool", "page": 2, "page_size": 10, "tool": "shell", "model": "m",
    })]


def test_status_sections_project_private_fields_and_allow_no_active_session(bridge, monkeypatch):
    module, client = bridge
    phone = module.PEERS.create("device", "alice")
    calls = []

    async def upstream(method, path, **options):
        calls.append((method, path, options.get("params")))
        assert path == "/api/users/alice/runtime/status"
        return {
            "included_sections": ["api", "storage", "summary", "tokens"], "generated_at": "now",
            "user": "alice", "session_id": "",
            "context": {"available": True, "context_snapshot": {
                "total_tokens": 42, "prompt": "private", "context_policy": {"mode": "auto", "run_id": "private"},
            }},
            "api": {"type": "kemo", "model": "m", "configured": True, "base_url": "https://private",
                    "api_key": "secret", "thinking_effort": "medium"},
            "tokens": {"total_tokens": 3}, "prompt": {"content": "private prompt"},
            "storage": {"databases": [
                {"key": "usage", "state": "available", "main_bytes": 12, "wal_bytes": 0},
                {"key": "logs", "state": "available", "main_bytes": 99, "wal_bytes": 0},
            ], "disk_free_bytes": 999, "rss_bytes": 888},
        }

    monkeypatch.setattr(module.UPSTREAM, "request_json", upstream)
    response = client.get("/v1/status?sections=summary,api,tokens,storage", headers=peer_headers(phone))
    assert response.status_code == 200
    assert response.json() == {"resolved_session_id": None, "runtime": {
        "included_sections": ["api", "storage", "summary", "tokens"], "generated_at": "now",
        "context": {"available": False},
        "api": {"type": "kemo", "model": "m", "configured": True, "thinking_effort": "medium"},
        "tokens": {"total_tokens": 3},
        "storage": {"databases": [{"key": "usage", "state": "available", "main_bytes": 12, "wal_bytes": 0}]},
    }}
    assert calls == [("GET", "/api/users/alice/runtime/status", {
        "source": "app", "sections": "api,storage,summary,tokens", "session_id": "",
    })]
    assert client.get("/v1/status?sections=prompt", headers=peer_headers(phone)).status_code == 422
    assert client.get("/v1/status?session_id=kb_external", headers=peer_headers(phone)).status_code == 404
    selected = client.get("/v1/status?sections=summary&session_id=chat", headers=peer_headers(phone))
    assert selected.json()["runtime"]["context"] == {
        "available": True, "context_snapshot": {"total_tokens": 42, "context_policy": {"mode": "auto"}},
    }


def test_history_views_forward_cursor_units_and_project_private_lists(bridge, monkeypatch):
    module, client = bridge
    phone = module.PEERS.create("device", "alice")
    agent = module.PEERS.create("agent", "alice")
    calls = []

    async def upstream(method, path, **options):
        calls.append(options["params"])
        return {"session_id": "chat", "state": "closed", "cards": [], "messages": [], "integrations": [],
                "pagination": {"has_more_before": True, "next_before": 2}, "user_messages": ["private"]}

    monkeypatch.setattr(module.UPSTREAM, "request_json", upstream)
    path = "/v1/conversations/chat/messages"
    assert client.get(path, headers=peer_headers(agent)).status_code == 403
    for query in ("view=process", "view=tool&integration_id=i", "view=process&integration_id=i&before=2&after=1",
                  "view=turns&integration_id=i", "view=turns&after=1", "view=tool&integration_id=i&tool_seq=1&before=2"):
        assert client.get(path + "?" + query, headers=peer_headers(phone)).status_code == 422
    assert client.get("/v1/conversations/kb_external/messages", headers=peer_headers(phone)).status_code == 404
    assert calls == []
    response = client.get(path + "?view=process&integration_id=i&after=9&limit=40", headers=peer_headers(phone))
    assert response.status_code == 200
    assert "user_messages" not in response.json()
    assert response.headers["cache-control"] == "private, no-store"
    assert calls[-1] == {"source": "app", "limit": 40, "view": "process", "integration_id": "i", "after": 9}
    client.get(path + "?view=tool&integration_id=i&tool_seq=5", headers=peer_headers(phone))
    assert calls[-1]["limit"] == 1 and calls[-1]["tool_seq"] == 5
    client.get(path + "?view=turns&before=3", headers=peer_headers(phone))
    assert calls[-1] == {"source": "app", "limit": 20, "before": 3, "view": "turns"}
    # Legacy raw clients keep their default size and old response shape.
    raw = client.get(path, headers=peer_headers(phone))
    assert "user_messages" in raw.json()
    assert calls[-1] == {"source": "app", "limit": 100}


def test_history_tag_filters_are_bound_and_single_valued(bridge, monkeypatch):
    module, client = bridge
    phone = module.PEERS.create("device", "alice")
    calls = []

    async def upstream(method, path, **options):
        calls.append((path, options.get("params")))
        if path.endswith("/history/tags"):
            return {"tags": [{"id": 4, "name": "work", "archive_count": 99}], "total": 1,
                    "offset": 0, "next_offset": None, "has_more": False}
        return {"sessions": [{"session_id": "chat"}, {"session_id": "kb_external"}], "has_more": False}

    monkeypatch.setattr(module.UPSTREAM, "request_json", upstream)
    tags = client.get("/v1/history/tags", headers=peer_headers(phone))
    assert tags.json() == {"tags": [{"id": 4, "name": "work"}], "total": 1,
                           "offset": 0, "next_offset": None, "has_more": False}
    assert client.get("/v1/conversations?archive_date=2026-12-22&tag_id=4&user=bob", headers=peer_headers(phone)).json()["sessions"] == [
        {"session_id": "chat"},
    ]
    assert calls[-1][1] == {"source": "app", "query": "", "limit": 50, "archive_date": "2026-12-22", "tag_id": 4}
    for query in ("archive_date=2026-02-30", "tag_id=0", "tag_id=4&tag_id=5", "tag_id=abc"):
        assert client.get("/v1/conversations?" + query, headers=peer_headers(phone)).status_code == 422


def test_conversation_reference_routes_use_app_source_and_decision_validation(bridge, monkeypatch):
    module, client = bridge
    phone = module.PEERS.create("device", "alice")
    calls = []

    async def upstream(method, path, **options):
        calls.append((method, path, options.get("params"), options.get("json_body")))
        return {"session_id": "chat", "source": "app"}

    monkeypatch.setattr(module.UPSTREAM, "request_json", upstream)
    headers = peer_headers(phone)
    for suffix, params in (("summary-card", {}), ("todo", {"integration_id": "i"}), ("decisions", {})):
        response = client.get(f"/v1/conversations/chat/{suffix}", headers=headers, params=params)
        assert response.status_code == 200
        assert calls[-1][2]["source"] == "app"
    assert calls[1][2]["integration_id"] == "i"
    assert client.get("/v1/conversations/kb_external/todo", headers=headers).status_code == 404
    for body in ({}, {"option_id": "a", "text": "b"}, {"text": " "}):
        assert client.post("/v1/conversations/chat/decisions/d/answer", headers=headers, json=body).status_code == 422
    assert client.post("/v1/conversations/chat/decisions/d/answer", headers=headers, json={"option_id": "a"}).status_code == 200
    assert calls[-1][3] == {"option_id": "a", "text": ""}


def test_memory_detail_and_sources_are_explicit_reads(bridge, monkeypatch):
    module, client = bridge
    phone = module.PEERS.create("device", "alice")
    agent = module.PEERS.create("agent", "alice")
    calls = []

    async def upstream(method, path, **options):
        calls.append((method, path, options.get("params"), options.get("json_body")))
        if path.endswith("/memory/item"):
            return {"memory_ref": "seven_days:Notes.md", "content": "full memory"}
        if path.endswith("/memory/sources"):
            return {"memory_ref": "seven_days:Notes.md", "status": "available", "archives": [],
                    "has_sources": True, "total_archives": 2, "next_offset": None}
        return {"user": "alice", "summary": {}, "items": []}

    monkeypatch.setattr(module.UPSTREAM, "request_json", upstream)
    headers = peer_headers(phone)
    assert client.get("/v1/memory/sources?memory_ref=seven_days:Notes.md", headers=peer_headers(agent)).status_code == 403
    assert client.get("/v1/memory/item?tier=important&filename=x", headers=headers).status_code == 422
    detail = client.get("/v1/memory/item?tier=seven_days&filename=Notes.md", headers=headers)
    assert detail.json()["content"] == "full memory"
    source = client.get("/v1/memory/sources?memory_ref=seven_days:Notes.md&archive_id=a&offset=5&limit=50", headers=headers)
    assert source.status_code == 200
    assert calls[-1][2] == {"memory_ref": "seven_days:Notes.md", "limit": 50, "offset": 5, "archive_id": "a"}
    searched = client.post("/v1/memory/summary", headers=headers, json={"query": "notes"})
    assert searched.status_code == 200
    assert calls[-1][3] == {"query": "notes"}


def test_chat_protocol_models_use_saved_upstream_catalog(bridge, monkeypatch):
    module, client = bridge
    phone = module.PEERS.create("device", "alice")
    paths = []

    async def upstream(method, path, **options):
        paths.append(path)
        if path.endswith("/config/full"):
            return {"config": {"provider": {"type": "chat"}}}
        assert path == "/api/users/alice/provider/chat-models"
        return {"protocol": "chat", "data": ["m"]}

    monkeypatch.setattr(module.UPSTREAM, "request_json", upstream)
    assert client.get("/v1/models", headers=peer_headers(phone)).json() == {"protocol": "chat", "data": ["m"]}
    assert paths == ["/api/users/alice/config/full", "/api/users/alice/provider/chat-models"]


def test_private_leaf_fields_do_not_cross_mobile_contract(bridge):
    import mobile_api
    assert mobile_api.context_projection({
        "percent": {"private": True}, "context_snapshot": {
            "total_tokens": 7, "measurement": ["omit"], "context_policy": {"mode": "auto", "scope": {"private": 1}},
        },
    }) == {"context_snapshot": {"total_tokens": 7, "context_policy": {"mode": "auto"}}}
    sample = {"total_tokens": 7, "private": "omit"}
    tokens = dict(sample, hourly=[sample], labels=["01"], trend=[7])
    result = mobile_api.report_projection({"tokens": tokens, "rows": [dict(sample, id="a")],
                                           "private": "omit", "page_size": 15})
    assert result == {"tokens": {"total_tokens": 7, "hourly": [{"total_tokens": 7}],
                                 "labels": ["01"], "trend": [7]},
                      "rows": [{"total_tokens": 7, "id": "a"}], "page_size": 15}
    archive = {"archive_id": "id", "cards": [{"seq": 1, "content": "omit"}], "private": "omit"}
    assert mobile_api.sources_projection({"archives": [archive], "private": "omit"}) == {
        "archives": [{"archive_id": "id", "cards": [{"seq": 1}]}]}
