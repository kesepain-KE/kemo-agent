import asyncio
from unittest.mock import patch

import httpx
import pytest
from fastapi import FastAPI
from starlette.requests import Request

from web.auth import AuthFailureLimiter, WebAuthenticator, WebAuthConfig, WebAuthError
from web.auth_middleware import WebAuthMiddleware


def test_web_request_boundaries_and_chunked_body():
    config = WebAuthConfig.from_env({"WEB_MAX_JSON_BODY_BYTES": "8", "WEB_ALLOWED_HOSTS": "desk.example",
                                     "WEB_ALLOWED_ORIGINS": "https://desk.example"})
    app = FastAPI()
    app.add_middleware(WebAuthMiddleware, authenticator=WebAuthenticator(config))

    @app.post("/api/data")
    async def data(request: Request):
        return len(await request.body())

    async def exercise():
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://localhost:1457") as client:
            for host in ("127.0.0.1:1457", "localhost:24680", "[::1]:1457", "desk.example"):
                assert (await client.post("/api/data", headers={"host": host, "origin": f"http://{host}"})).status_code == 200
            for headers in ({"host": "unlisted.example"}, {"host": "[::1"}, {"origin": "null"},
                            {"origin": "http://localhost:1357"}, {"sec-fetch-site": "cross-site"}):
                assert (await client.post("/api/data", headers=headers)).status_code == 403
            assert (await client.post("/api/data", headers={"origin": "https://desk.example"})).status_code == 200
            assert (await client.post("/api/data", content=b"12345678")).json() == 8
            assert (await client.post("/api/data", content=b"123456789")).status_code == 413

            upload = {"content-type": "multipart/form-data; boundary=abc"}
            assert (await client.post("/api/data", headers=upload, content=b"123456789")).status_code == 413

            async def chunks():
                yield b"12345678"
                yield b"9"
                pytest.fail("must stop reading after overflow")

            assert (await client.post("/api/data", content=chunks())).status_code == 413

    asyncio.run(exercise())


def test_limiter_reserves_locked_keys_and_reclaims_expired_records():
    limiter = AuthFailureLimiter(WebAuthConfig(ip_max_failures=2, ip_max_keys=2, ip_window_seconds=5, ip_lock_seconds=10))
    with patch("web.auth.time.monotonic", return_value=100) as clock:
        limiter.failure("one", "login")
        limiter.failure("two", "login")
        with pytest.raises(WebAuthError) as locked:
            limiter.failure("one", "login")
        assert locked.value.code == "auth_rate_limited"
        with pytest.raises(WebAuthError) as full:
            limiter.check("three", "login")
        assert full.value.code == "auth_limiter_saturated"
        clock.return_value = 106
        limiter.failure("three", "login")
        with pytest.raises(WebAuthError):
            limiter.check("one", "login")
        clock.return_value = 111
        limiter.check("one", "login")


def test_web_error_trace_is_correlated_without_request_or_exception_text(caplog):
    from web.app import create_app

    class Backend:
        def health(self):
            raise RuntimeError("private failure detail")

    async def exercise():
        transport = httpx.ASGITransport(app=create_app(service=Backend()), raise_app_exceptions=True)
        async with httpx.AsyncClient(transport=transport, base_url="http://localhost") as client:
            failed = await client.get("/api/health?private=query", headers={"x-request-id": "untrusted"})
            rejected = await client.post("/api/data", headers={"origin": "null"})
            trace = failed.headers["x-request-id"]
            assert failed.status_code == 500 and trace == failed.json()["error"]["request_id"]
            assert rejected.status_code == 403 and rejected.headers["x-request-id"] != trace
            assert trace.startswith("web_") and trace in caplog.text and "RuntimeError" in caplog.text
            assert "private failure detail" not in caplog.text + failed.text
            assert "private=query" not in caplog.text

    asyncio.run(exercise())


@pytest.mark.parametrize("started", [False, True])
def test_trace_preserves_transport_and_started_stream_failures(started):
    from web.request_policy import RequestTrace

    sent = []

    async def receive():
        raise ConnectionError("receive failed")

    async def send(message):
        sent.append(message["type"])

    async def stream(scope, receive, send):
        if not started:
            await receive()
        await send({"type": "http.response.start", "status": 200, "headers": []})
        raise RuntimeError("stream failed")

    with pytest.raises(RuntimeError if started else ConnectionError):
        asyncio.run(RequestTrace(stream)({"type": "http", "method": "GET"}, receive, send))
    assert sent == (["http.response.start"] if started else [])
