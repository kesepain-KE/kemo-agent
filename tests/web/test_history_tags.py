"""History tag API and CardStream lifecycle against isolated user databases."""
import asyncio
from typing import Any, cast
from datetime import datetime, timezone

import httpx
import pytest

from run.cards import CardStore, session_key
from run.history import cleanup_cron_history, close_session, reopen_session, reserve_session
from web.app import create_app
from web.auth import WebAuthConfig
from web.service import WebRunService


@pytest.fixture
def api(tmp_path):
    for user in ("alice", "bob"):
        (tmp_path / "users" / user).mkdir(parents=True)
    service = WebRunService(tmp_path)
    app = create_app(service=service)

    def request(method, path="/history/tags", *, user="alice", **kwargs):
        async def send():
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://localhost") as client:
                return await client.request(method, f"/api/users/{user}{path}", **kwargs)
        return asyncio.run(send())

    return service, request


def seed(service, identity, source="web", user="alice", stamp="2026-10-20T16:30:00+00:00", text="示例正文", **metadata):
    reserve_session(service.root, user, source, identity, **metadata)
    store = CardStore(service.root, user)
    if text:
        store.append(source, identity, "unit-history", "user_text", {"text": text}, level="initial")
    with store.db(write=True) as db:
        db.execute("UPDATE card_sessions SET updated_at=? WHERE session_key=?", (stamp, session_key(source, identity)))
    return store


def create(request, name, **kwargs):
    response = request("POST", json={"name": name}, **kwargs)
    assert response.status_code == 200, response.text
    return response.json()["tag"]


def read_tags(request, identity, source="web", **kwargs):
    return request("GET", f"/sessions/{identity}/tags", params={"source": source}, **kwargs)


def assign(request, tag, archive, *, selected=True, **kwargs):
    return request("PUT", f"/history/tags/{tag['id']}/assignment", json={
        **{key: archive[key] for key in ("source", "session_id", "generation")}, "selected": selected,
    }, **kwargs)


def test_tag_crud_normalization_pagination_and_user_scope(api):
    service, request = api
    assert request("GET").json()["tags"] == []
    for name in ("", "　 ", "字" * 41, "a\0b", "a\nb", "a\tb", 1):
        assert request("POST", json={"name": name}).status_code == 400
    first = create(request, "  Kemo　 开发  ")
    assert first["name"] == "Kemo 开发"
    assert create(request, "kemo 开发") == first
    second = create(request, "机械臂")
    assert create(request, "kemo 开发", user="bob")["name"] == "kemo 开发"
    assert request("GET", user="bob").json()["total"] == 1
    assert request("PATCH", f"/history/tags/{second['id']}", user="bob", json={"name": "陌生的标签"}).status_code == 404
    assert request("GET", user="missing").status_code == 404
    page = request("GET", params={"limit": 1}).json()
    assert page["tags"] == [first] and page["next_offset"] == 1 and page["has_more"]
    assert request("GET", params={"query": "KEMO   开", "limit": 1}).json()["tags"] == [first]
    assert request("GET", params={"offset": 1}).json()["tags"] == [second]
    assert request("GET", params={"limit": 201}).status_code == 400
    assert request("PATCH", f"/history/tags/{first['id']}", json={"name": "机械臂"}).status_code == 409
    renamed = request("PATCH", f"/history/tags/{first['id']}", json={"name": "kemo 开发"}).json()["tag"]
    assert renamed == {**first, "name": "kemo 开发"}
    assert request("GET").headers["cache-control"] == "private, no-store"
    assert CardStore(service.root, "alice").path.parent.name == "history"


def test_assignments_are_generation_scoped_and_do_not_write_session_metadata(api):
    service, request = api
    store = seed(service, "same")
    seed(service, "same", source="cli")
    seed(service, "same", user="bob")
    seed(service, "empty", text="")
    first, second = create(request, "开发"), create(request, "设计")
    service.mark_session("alice", "same", favorite=True, pinned=True)
    before, raw = store.session("web", "same"), store.raw_page("web", "same")
    web = read_tags(request, "same").json()
    cli = read_tags(request, "same", source="cli").json()
    assert set(web) == {"user", "source", "session_id", "generation", "tags"}
    assert web["generation"] != cli["generation"]
    assert assign(request, first, web, selected=cast(Any, "true")).status_code == 400
    assert assign(request, first, {**web, "source": "all"}).status_code == 400
    assert assign(request, first, {**web, "generation": ""}).status_code == 400
    assert assign(request, first, {**web, "generation": cli["generation"]}).status_code == 409
    assert assign(request, first, {**web, "session_id": "empty"}).status_code == 404
    assert read_tags(request, "empty").status_code == 404
    assert assign(request, first, web, user="bob").status_code == 404
    assert assign(request, first, web).status_code == 200
    assert assign(request, first, web).json()["tags"] == [{"id": first["id"], "name": "开发"}]
    assert {tag["name"] for tag in assign(request, second, web).json()["tags"]} == {"开发", "设计"}
    assert assign(request, first, cli).status_code == 200
    assert read_tags(request, "same", user="bob").json()["tags"] == []
    assert assign(request, second, web, selected=False).json()["tags"] == [{"id": first["id"], "name": "开发"}]
    assert store.session("web", "same") == before and store.raw_page("web", "same") == raw
    close_session(service.root, "alice", "web", "same")
    assert read_tags(request, "same").json()["tags"][0]["id"] == first["id"]
    reopen_session(service.root, "alice", "web", "same")
    assert read_tags(request, "same").json()["generation"] == web["generation"]
    renamed = request("PATCH", f"/history/tags/{first['id']}", json={"name": "项目开发"}).json()["tag"]
    assert renamed["archive_count"] == 2
    deleted = request("DELETE", f"/history/tags/{first['id']}")
    assert deleted.json()["removed_links"] == 2
    assert store.raw_page("web", "same") == raw
    record = service.sessions("alice", query="same")["sessions"][0]
    assert record["favorite"] and record["pinned"]
    assert request("GET", "/sessions", params={"tag_id": first["id"]}).json()["error"]["code"] == "history_tag_not_found"
    assert request("DELETE", "/sessions/same?source=cli").status_code == 400


def test_tag_filter_is_applied_before_existing_order_and_cursor(api):
    service, request = api
    tag = create(request, "项目")
    rows = [
        ("first", "cli", "2026-10-20T16:01:00+00:00", "检索词", True),
        ("second", "app", "2026-10-21T09:00:00+00:00", "检索词", True),
        ("not-favorite", "web", "2026-10-21T10:00:00+00:00", "检索词", False),
        ("other-day", "web", "2026-10-20T15:59:00+00:00", "检索词", True),
        ("no-match", "web", "2026-10-21T11:00:00+00:00", "不匹配", True),
    ]
    for identity, source, stamp, text, favorite in rows:
        seed(service, identity, source, stamp=stamp, text=text)
        service.mark_session("alice", identity, source=source, pinned=identity == "first", favorite=favorite)
        assert assign(request, tag, read_tags(request, identity, source).json()).status_code == 200
    seed(service, "newer-untagged")
    service.mark_session("alice", "newer-untagged", pinned=True, favorite=True)
    filters = {"source": "all", "tag_id": tag["id"], "date": "2026-10-21",
               "favorites_only": True, "query": "检索词", "limit": 1}
    first = request("GET", "/sessions", params=filters).json()
    assert first["tag_name"] == "项目" and first["tag_id"] == tag["id"] and first["has_more"]
    assert first["sessions"][0]["session_id"] == "first"
    second = request("GET", "/sessions", params={**filters, "before": first["next_cursor"]}).json()
    assert [row["session_id"] for row in second["sessions"]] == ["second"]
    assert not second["has_more"]
    recent = {**filters, "recent_first": True}
    latest = request("GET", "/sessions", params=recent).json()
    assert [row["session_id"] for row in latest["sessions"]] == ["second"]
    assert request("GET", "/sessions", params={**recent, "before": first["next_cursor"]}).status_code == 400
    older = request("GET", "/sessions", params={**recent, "before": latest["next_cursor"]}).json()
    assert [row["session_id"] for row in older["sessions"]] == ["first"]
    assert older["sessions"][0]["pinned"] and not older["has_more"]
    pinned = request("GET", "/sessions", params={**recent, "pinned_only": True}).json()
    assert [row["session_id"] for row in pinned["sessions"]] == ["first"]
    assert not pinned["has_more"]
    assert request("GET").json()["tags"][0]["archive_count"] == len(rows)
    for params in ({"tag_id": 0}, {"tag_id": "1.0"}, [("tag_id", 1), ("tag_id", 1)]):
        assert request("GET", "/sessions", params=params).status_code == 400


def test_hide_single_delete_and_bulk_delete_unlink_but_retain_tag_definitions(api):
    service, request = api
    tag = create(request, "留档")
    cron = "background:cron:cron_1234abcd"
    for identity, source in (("one", "web"), ("cron", cron), ("external", "message:sample")):
        store = seed(service, identity, source, cron_finished_at="2026-10-20T00:00:00+00:00")
        assert assign(request, tag, read_tags(request, identity, source).json()).status_code == 200
    close_session(service.root, "alice", cron, "cron")
    raw = store.raw_page(cron, "cron")
    result = cleanup_cron_history(service.root, "alice", now=datetime(2026, 11, 1, tzinfo=timezone.utc))
    assert result["deleted_sessions"] == 1 and store.raw_page(cron, "cron") == raw
    assert read_tags(request, "cron", cron).status_code == 404
    assert request("GET").json()["tags"][0]["archive_count"] == 2
    old = read_tags(request, "one").json()
    assert request("DELETE", "/sessions/one").status_code == 200
    assert assign(request, tag, old).status_code == 404
    assert request("GET").json()["tags"][0]["archive_count"] == 1
    assert request("DELETE", "/sessions?source=all").status_code == 200
    assert request("GET").json()["tags"] == [tag]
    with store.db() as db:
        assert db.execute("SELECT count(*) FROM history_tag_archives").fetchone()[0] == 0
        assert db.execute("PRAGMA foreign_key_check").fetchall() == []


def test_tag_routes_follow_instance_auth(api):
    service, _ = api
    app = create_app(service=service, auth_config=WebAuthConfig(access_token="test-instance-token"))

    async def send():
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://localhost") as client:
            path = "/api/users/alice/history/tags"
            assert (await client.get(path)).status_code == 401
            assert (await client.post(path, json={"name": "开发"})).status_code == 401
            assert (await client.post("/api/auth/token", json={"token": "test-instance-token"})).status_code == 200
            assert (await client.get(path)).status_code == 200

    asyncio.run(send())
