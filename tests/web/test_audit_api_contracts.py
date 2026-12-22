"""Exercise validation at the HTTP boundary, before service-side effects."""
from __future__ import annotations

import asyncio
import json
from unittest.mock import Mock

import httpx
import pytest

from web.api_contracts import RuntimeResponse
from web.app import create_app
from web.service import WebRunService
from web.auth import WebAuthConfig, local_unauthenticated_request
from run.scheduler import CronStore, normalize_task


@pytest.fixture
def backend(tmp_path):
    (tmp_path / "config").mkdir()
    (tmp_path / "config/global_config.yaml").write_text("{}", encoding="utf-8")
    (tmp_path / "users/alice").mkdir(parents=True)
    (tmp_path / "users/alice/user_config.yaml").write_text("{}", encoding="utf-8")
    return WebRunService(tmp_path)


@pytest.mark.parametrize("method,path,body,service_method", [
    ("POST", "/tasks/plans", {"title": ["not a string"]}, "create_plan"),
    ("PATCH", "/tasks/plans/p/edit", {"revision": "2"}, "edit_plan"),
    ("POST", "/tasks/plans/p/steps/s/retry", {"revision": 0}, "retry_plan_step"),
    ("POST", "/tasks/plans/p/rollback", {"revision": 1}, "rollback_plan"),
    ("POST", "/tasks/cleanup", {"category": "unknown", "items": []}, "cleanup_completed_tasks"),
    ("POST", "/tasks/crons", {"type": "unknown"}, "create_cron"),
])
def test_invalid_bodies_are_rejected_before_side_effects(backend, monkeypatch, method, path, body, service_method):
    target = Mock(side_effect=AssertionError("invalid request reached service"))
    monkeypatch.setattr(backend, service_method, target)

    async def request():
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=create_app(service=backend)), base_url="http://localhost") as client:
            response = await client.request(method, "/api/users/alice" + path, json=body)
        assert response.status_code == 400, response.text
        assert response.json()["error"]["code"] == "invalid_request"
    asyncio.run(request())
    target.assert_not_called()


@pytest.mark.parametrize(
    "method,path",
    [
        ("PUT", "/tasks/plans/plan_missing/edit"),
        ("PATCH", "/tasks/plans/plan_missing"),
        ("PUT", "/tasks/plans/plan_missing"),
    ],
)
def test_retired_plan_mutation_methods_remain_unavailable(backend, method, path):
    async def request():
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=create_app(service=backend)),
            base_url="http://localhost",
        ) as client:
            response = await client.request(
                method,
                "/api/users/alice" + path,
                json={"revision": 1},
            )
        assert response.status_code == 405, response.text

    asyncio.run(request())


@pytest.mark.parametrize("sections", ["prompt", "tokens", "api", "external", "maintenance", "congestion", "summary", "storage", "", None])
def test_every_lazy_runtime_section_preserves_response_contract(backend, sections):
    payload = backend.runtime_status("alice") if sections is None else backend.runtime_status("alice", sections=sections)
    assert payload["included_sections"] == (
        [sections] if sections else ["api", "congestion", "external", "maintenance", "prompt", "summary", "tokens"]
    )
    result = RuntimeResponse.model_validate(payload)
    assert ("storage" in payload) == (sections == "storage")
    assert result.tokens.timezone == "Asia/Shanghai"
    assert not any(key.startswith("_status_") for key in result.tokens.model_dump())


def test_storage_http_only_stats_known_files_including_wal(backend, monkeypatch):
    import web.services.runtime_status_aggregate as aggregate

    folder = backend.root / "users/alice"
    cards = folder / "history/cards.sqlite3"
    cards.parent.mkdir(exist_ok=True)
    cards.write_bytes(b"old format without database header")
    wal = cards.with_name(cards.name + "-wal")
    wal.write_bytes(b"snapshot")
    (folder / "history/cards.sqlite3.bak").write_bytes(b"not counted")
    before = [(file.stat().st_mtime_ns, file.read_bytes()) for file in (cards, wal)]
    app = create_app(service=backend)
    sample = Mock(wraps=aggregate.storage_status)
    monkeypatch.setattr(aggregate, "storage_status", sample)

    async def snapshot():
        transport = httpx.ASGITransport(app=app, client=("127.0.0.1", 4321))
        async with httpx.AsyncClient(transport=transport, base_url="http://localhost") as client:
            url = "/api/users/alice/runtime/status?sections="
            ordinary = await client.get(url + "api")
            assert ordinary.status_code == 200 and "storage" not in ordinary.json()
            sample.assert_not_called()
            monkeypatch.setattr(aggregate, "load_config", Mock(side_effect=AssertionError("unexpected config")))
            monkeypatch.setattr(backend, "settings", Mock(side_effect=AssertionError("unexpected settings")))
            response = await client.get(url + "storage")
            assert response.status_code == 200, response.text
            assert response.json()["included_sections"] == ["storage"]
            return response.json()["storage"]

    result = asyncio.run(snapshot())
    sample.assert_called_once()
    items = {item["key"]: item for item in result["databases"]}
    assert set(items) == {"history", "memory", "agents", "plans", "usage", "logs"}
    assert items["history"] == {"key": "history", "state": "available",
                                "main_bytes": cards.stat().st_size, "wal_bytes": wal.stat().st_size}
    assert items["memory"]["state"] == "missing"
    assert items["usage"]["state"] == "missing"
    assert result["total_bytes"] == sum((row["main_bytes"] or 0) + row["wal_bytes"] for row in items.values())
    assert "sqlite3" not in json.dumps(result) and "alice" not in json.dumps(result)
    assert before == [(file.stat().st_mtime_ns, file.read_bytes()) for file in (cards, wal)]
    assert not (folder / "improve/memory.sqlite3").exists()
    assert not (folder / "task_plan/task_plans.sqlite3").exists()
    assert not (folder / "runtime/agent_tasks.sqlite3").exists()


def test_storage_unavailable_never_misreports_zero_or_follows_links(backend, monkeypatch):
    import web.services.storage_status as service

    folder = backend.root / "users/alice/history"
    folder.mkdir(exist_ok=True)
    other = backend.root / "not-managed"
    other.write_bytes(b"sensitive")
    (folder / "cards.sqlite3").hardlink_to(other)
    monkeypatch.setattr(service.psutil, "Process", Mock(side_effect=service.psutil.AccessDenied()))
    monkeypatch.setattr(service.shutil, "disk_usage", Mock(side_effect=OSError()))
    data = service.storage_status(backend.root, "alice")
    assert data["databases"][0] == {"key": "history", "state": "unavailable",
                                     "main_bytes": None, "wal_bytes": None}
    assert all(data[field] is None for field in
               ("total_bytes", "disk_free_bytes", "rss_bytes", "read_bytes", "write_bytes"))


def test_maintenance_does_not_initialize_or_upgrade_memory(backend):
    from contextlib import closing
    import sqlite3
    from run.memory.store import database_path, connection

    path = database_path(backend.root, "alice")
    backend.runtime_status("alice", sections="maintenance")
    assert not path.exists()
    # Build the fixture elsewhere so the observed path has never entered the ready cache.
    path.parent.mkdir(exist_ok=True, parents=True)
    (backend.root / "users/fixture").mkdir()
    with connection(backend.root, "fixture", write=True) as db:
        db.execute("UPDATE memory_meta SET value='4' WHERE key='schema_version'")
    with closing(sqlite3.connect(path)) as db:
        with closing(sqlite3.connect(database_path(backend.root, "fixture"))) as source:
            source.backup(db)
        before = db.execute("PRAGMA data_version").fetchone()
        backend.runtime_status("alice", sections="maintenance")
        assert db.execute("PRAGMA data_version").fetchone() == before
        assert db.execute("SELECT value FROM memory_meta WHERE key='schema_version'").fetchone() == ("4",)


def test_maintenance_exposes_interrupted_system_task_count(backend):
    store = CronStore(backend.root, "__system__", system=True)
    task = normalize_task(
        task_id="memory_promotion",
        title="记忆碎片到期晋升检查",
        prompt="",
        user="",
        type="recurring",
        interval_seconds=30,
        next_run_at="",
        exec_mode="system",
        action="memory_promotion",
        status="paused",
    )
    task["last_stop_reason"] = "interrupted_pending_confirmation"
    store.create(task)

    result = backend.runtime_status("alice", sections="maintenance")

    assert result["system_cron"]["pending_confirmation_count"] == 1


def test_congestion_http_snapshots_follow_shared_slots_without_building_prompts(backend, monkeypatch):
    import provider.factory as factory
    import web.services.runtime_status_aggregate as status_module

    config = {"provider_runtime": {"max_concurrent_requests": 2}}
    (backend.root / "config/global_config.yaml").write_text(json.dumps(config), encoding="utf-8")
    monkeypatch.setattr(factory, "_provider_semaphore", None)
    monkeypatch.setattr(factory, "_provider_semaphore_limit", 0)
    prompt = Mock(side_effect=AssertionError("congestion-only polling must not build prompts"))
    monkeypatch.setattr(status_module, "build_prompt_bundle", prompt)
    app = create_app(service=backend)

    async def snapshot():
        transport = httpx.ASGITransport(app=app, client=("127.0.0.1", 4321))
        async with httpx.AsyncClient(transport=transport, base_url="http://localhost") as client:
            response = await client.get("/api/users/alice/runtime/status?session_id=pool-space&sections=congestion")
        assert response.status_code == 200, response.text
        assert response.json()["included_sections"] == ["congestion"]
        return response.json()["congestion"]["provider"]

    def check(active):
        assert asyncio.run(snapshot()) == {
            "active_requests": active, "max_requests": 2,
            "available_requests": 2 - active, "waiting_estimate": 0,
        }

    check(0)
    with factory.provider_request_slot(config):
        check(1)
        with factory.provider_request_slot(config):
            check(2)
        check(1)
    check(0)
    prompt.assert_not_called()


def test_direct_asgi_entry_rejects_remote_unauthenticated_access(backend, monkeypatch):
    target = Mock(side_effect=AssertionError("remote no-auth request reached service"))
    monkeypatch.setattr(backend, "users", target)

    async def request():
        transport = httpx.ASGITransport(app=create_app(service=backend), client=("203.0.113.8", 4321))
        async with httpx.AsyncClient(transport=transport, base_url="http://localhost") as client:
            denied = await client.get("/api/users")
            health = await client.get("/api/health")
        assert denied.status_code == 403
        assert denied.json()["error"]["code"] == "local_auth_required"
        assert health.status_code == 200
    asyncio.run(request())
    target.assert_not_called()


@pytest.mark.parametrize("headers,trusted,expected", [
    ({}, (), 200),
    ({"x-forwarded-for": "203.0.113.8"}, (), 403),
    ({"x-real-ip": "203.0.113.8"}, (), 403),
    ({"forwarded": "for=203.0.113.8"}, (), 403),
    ({"x-forwarded-proto": "https"}, (), 403),
    ({"x-forwarded-for": "203.0.113.8"}, ("127.0.0.1/32",), 403),
    ({"x-forwarded-for": "127.0.0.2"}, ("127.0.0.1/32",), 200),
    ({"x-real-ip": "::1"}, ("127.0.0.1/32",), 200),
    ({"x-forwarded-for": "127.0.0.1", "x-real-ip": "203.0.113.8"}, ("127.0.0.1/32",), 403),
    ({"x-forwarded-for": "unknown"}, ("127.0.0.1/32",), 403),
    ({"x-forwarded-for": ""}, ("127.0.0.1/32",), 403),
    ({"x-forwarded-for": "127.0.0.1,"}, ("127.0.0.1/32",), 403),
    ({"x-forwarded-for": "10.0.0.5"}, ("127.0.0.0/8", "10.0.0.0/8"), 403),
])
def test_no_auth_proxy_boundary_is_fail_closed(backend, headers, trusted, expected):
    async def request():
        app = create_app(service=backend, auth_config=WebAuthConfig(trusted_proxies=trusted))
        transport = httpx.ASGITransport(app=app, client=("127.0.0.1", 4321))
        async with httpx.AsyncClient(transport=transport, base_url="http://localhost") as client:
            assert (await client.get("/api/users", headers=headers)).status_code == expected
            assert (await client.get("/api/auth/status")).status_code == 200
    asyncio.run(request())


@pytest.mark.parametrize("peer", [None, "testclient", "unknown", "203.0.113.8"])
def test_no_auth_unknown_peer_is_not_assumed_local(peer):
    assert not local_unauthenticated_request(peer, {}, ())


def test_duplicate_forwarded_headers_cannot_hide_the_remote_hop(backend):
    async def request():
        app = create_app(service=backend, auth_config=WebAuthConfig(trusted_proxies=("127.0.0.1",)))
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://localhost") as client:
            response = await client.get("/api/users", headers=[
                ("x-forwarded-for", "127.0.0.1"), ("x-forwarded-for", "203.0.113.8"),
            ])
            assert response.status_code == 403
    asyncio.run(request())
