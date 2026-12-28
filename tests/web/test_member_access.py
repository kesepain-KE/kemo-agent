import asyncio

import httpx
import pytest
import yaml

from web.accounts import password_hash
from web.app import create_app
from web.auth import WebAuthConfig
from tests.web import test_audit_api_contracts

backend = test_audit_api_contracts.backend


def accounts(root):
    (root / "users/bob").mkdir()
    data = {"manager": {"role": "owner", "profile": "bob", "password_hash": password_hash("fixture-owner")},
            "reader": {"role": "member", "profile": "alice", "password_hash": password_hash("fixture-member")}}
    (root / "accounts.yaml").write_text(yaml.safe_dump(data), "utf-8")
    return data


def test_member_mode_requires_explicit_owner(backend):
    data = accounts(backend.root)
    data["manager"]["role"] = "member"
    (backend.root / "accounts.yaml").write_text(yaml.safe_dump(data), "utf-8")
    with pytest.raises(ValueError, match="主人"):
        WebAuthConfig.from_env({"WEB_ACCOUNTS_FILE": "accounts.yaml"}, root=backend.root)


def test_profile_is_bound_to_login_across_web_operations(backend):
    accounts(backend.root)
    config = WebAuthConfig.from_env({"WEB_ACCOUNTS_FILE": "accounts.yaml"}, root=backend.root)
    app = create_app(root=backend.root, service=backend, auth_config=config)

    async def exercise():
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://localhost") as client:
            assert (await client.get("/api/users")).status_code == 401
            login = await client.post("/api/auth/login", json={"username": "reader", "password": "fixture-member"})
            assert login.json()["profile"] == "alice" and login.json()["role"] == "member"
            assert (await client.get("/api/users")).json() == {"users": [{"name": "alice"}]}
            assert (await client.get("/api/users/alice/soul")).status_code == 403
            assert (await client.get("/api/users/alice/sessions")).status_code == 200
            assert (await client.get("/api/users/alice/background/status")).status_code == 200
            assert (await client.get("/api/users/alice/workspace/agents?source=web&session_id=s")).status_code == 200
            denied = await client.get("/api/users/bob/sessions")
            assert denied.status_code == 403 and denied.json()["error"]["code"] == "user_scope_denied"
            denied = await client.get("/api/global-config")
            assert denied.status_code == 403 and denied.json()["error"]["code"] == "owner_required"
            for path in ("/api/users/alice/workspace/agents?source=store", "/api/users/alice/workspace/agents",
                         "/api/runs/r?user=bob&session_id=s",
                         "/api/runs/r/events?user=bob&session_id=s", "/api/users/alice/runtime/status?sections=tokens", "/api/tmp",
                         "/api/users/alice/store/settings", "/api/users/alice/runtime/logs"):
                result = await client.get(path)
                assert result.status_code == 403, (path, result.text)
            for path, extra in [("/api/chat", {"prompt": "hello"}), ("/api/runs/r/cancel", {}),
                                ("/api/runs/r/guidance", {"guidance": "hello"}),
                                ("/api/runs/r/guidance/handoff", {"guidance_id": "g", "execution_id": "e", "action": "wait"}),
                                ("/api/users/bob/sessions/s/execution/stop", {})]:
                result = await client.post(path, json={"user": "bob", "session_id": "s", **extra})
                assert result.status_code == 403, (path, result.text)
            assert (await client.post("/api/system/restart", json={"port": 1457})).status_code == 403
            assert (await client.put("/api/global-soul", json={"content": "other"})).status_code == 403
            assert (await client.post("/api/auth/logout")).status_code == 200
            owner = await client.post("/api/auth/login", json={"username": "manager", "password": "fixture-owner"})
            assert owner.json()["role"] == "owner"
            assert len((await client.get("/api/users")).json()["users"]) == 2
            assert (await client.get("/api/global-config")).status_code == 200
    asyncio.run(exercise())


def test_optional_user_input_check_precedes_web_side_effects(backend, monkeypatch):
    from events import RunEvent

    prompts = []

    def stream(user, session_id, prompt, **kwargs):
        prompts.append(prompt)
        return iter([RunEvent(type="done", metadata={"status": "completed"})])

    monkeypatch.setattr(backend, "stream_chat", stream)
    app = create_app(root=backend.root, service=backend)
    value = "sk-" + "testonly" * 5

    async def exercise():
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://localhost") as client:
            chat = {"user": "alice", "session_id": "s", "prompt": value}
            assert (await client.post("/api/chat", json=chat)).status_code == 200
            assert prompts == [value]
            enabled = {"web": {"sensitive_input_check": True}}
            assert (await client.patch("/api/users/alice/config", json=enabled)).status_code == 400
            for invalid in ("false", 1, None):
                result = await client.patch("/api/global-config", json={"web": {"sensitive_input_check": invalid}})
                assert result.status_code == 400
            assert (await client.patch("/api/global-config", json=enabled)).status_code == 200
            saved = await client.get("/api/global-config")
            assert saved.json()["config"]["web"]["sensitive_input_check"] is True
            for path, body in [("/api/chat", {"prompt": value}),
                               ("/api/chat", {"prompt": value[:10], "content": [{"type": "text", "text": value[10:]}]}),
                               ("/api/chat", {"content": [{"type": "text", "text": value}]}),
                               ("/api/runs/r/guidance", {"guidance": value}),
                               ("/api/users/alice/workspace/agents/a/guide?source=web&session_id=s", {"guidance": value}),
                               ("/api/users/alice/sessions/s/decisions/d/answer", {"text": value})]:
                if not path.startswith("/api/users/"):
                    body.update(user="alice", session_id="s")
                result = await client.post(path, json=body)
                assert result.status_code == 400 and result.json()["error"]["code"] == "credential_in_chat"
                assert value not in result.text
            assert prompts == [value]
            disabled = {"web": {"sensitive_input_check": False}}
            assert (await client.patch("/api/global-config", json=disabled)).status_code == 200
            assert (await client.post("/api/chat", json=chat)).status_code == 200
            assert prompts == [value, value]
    asyncio.run(exercise())
    assert not (backend.root / "users/alice/history/cards.sqlite3").exists()
