"""HTTP request boundaries shared by the Web API and its static host."""

from __future__ import annotations

import ipaddress
import logging
from traceback import walk_tb
from typing import Any
from urllib.parse import urlsplit
from uuid import uuid4

from starlette.datastructures import MutableHeaders
from starlette.requests import ClientDisconnect, Request
from starlette.responses import JSONResponse
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from run.config import read_yaml_object
from run.conversation import check_conversation_text
from web.auth import WebAuthConfig
from web.errors import InvalidRequestError
from web.constants import (AVATAR_MAX_BYTES, COMPLETION_SOUND_MAX_BYTES, FAILURE_SOUND_MAX_BYTES,
                           FILE_UPLOAD_MAX_BYTES, SKILL_ARCHIVE_MAX_BYTES)


def check_user_input(backend: Any, text: str) -> None:
    """Apply the instance policy only to newly submitted Web user text."""
    root = getattr(backend, "root", None)
    if not text or root is None:
        return
    config = read_yaml_object(root / "config" / "global_config.yaml", allow_empty=True)
    web = config.get("web", {})
    enabled = web.get("sensitive_input_check", False) if isinstance(web, dict) else None
    if type(enabled) is not bool:
        raise InvalidRequestError("web.sensitive_input_check 必须是布尔值")
    if enabled:
        check_conversation_text(text)


def _origin(value: str) -> tuple[str, str, int] | None:
    if not value or any(c.isspace() or c in "@\\/?#," for c in value.partition("://")[2]):
        return None
    try:
        url = urlsplit(value)
        port = url.port
    except ValueError:
        return None
    if url.scheme not in ("http", "https") or not url.hostname or url.netloc.endswith(":") or port == 0:
        return None
    return url.scheme, url.hostname, port or (443 if url.scheme == "https" else 80)


def request_error(request: Request, config: WebAuthConfig) -> str | None:
    hosts = request.headers.getlist("host")
    scheme = request.scope["scheme"]
    address = _origin(f"{scheme}://{hosts[0]}") if len(hosts) == 1 else None
    if address is None:
        return "host_not_allowed"
    host = address[1]
    if host != "localhost" and host not in config.allowed_hosts and config.allowed_hosts != ("*",):
        try:
            ip = ipaddress.ip_address(host)
        except ValueError:
            return "host_not_allowed"
        server = request.scope.get("server")
        if not ip.is_loopback and not (config.enabled and server and host == server[0] and not ip.is_unspecified):
            return "host_not_allowed"
    if request.method in {"GET", "HEAD", "OPTIONS"}:
        return None
    if request.headers.get("sec-fetch-site", "").lower() == "cross-site":
        return "origin_not_allowed"
    origins = request.headers.getlist("origin")
    if origins:
        origin = _origin(origins[0]) if len(origins) == 1 else None
        if origin is None or (origin != address and not any(origin == _origin(v) for v in config.allowed_origins)):
            return "origin_not_allowed"
    return None


def body_limit(request: Request, config: WebAuthConfig) -> int:
    if request.headers.get("content-type", "").split(";")[0].strip().lower() != "multipart/form-data":
        return config.max_json_body_bytes
    path = request.scope["path"]
    if path.endswith("/background"):
        from web.services.background_media import BACKGROUND_MAX_BYTES
        size = BACKGROUND_MAX_BYTES
    elif path.endswith("/skills/user-created/upload"):
        size = SKILL_ARCHIVE_MAX_BYTES
    elif path.endswith("/import/preview"):
        from web.services.module_import import ARCHIVE_MAX_BYTES
        size = ARCHIVE_MAX_BYTES
    elif path.endswith(("/packages/local/preview", "/backup/preview")):
        from store.runtime.packages import ZIP_MAX
        size = ZIP_MAX
    elif path.endswith("/upload"):
        size = FILE_UPLOAD_MAX_BYTES
    else:
        size = {"avatar": AVATAR_MAX_BYTES, "completion-sound": COMPLETION_SOUND_MAX_BYTES,
                "failure-sound": FAILURE_SOUND_MAX_BYTES}.get(path.rsplit("/", 1)[-1])
        if size is None:
            return config.max_json_body_bytes
    return size + 32768


def error_body(code: str, message: str, status: int) -> dict[str, Any]:
    return {"error": {"code": code, "message": message, "status": status}}


def server_error(request: Request, exc: Exception, message: str) -> JSONResponse:
    request_id = log_failure(request, exc)
    body = error_body("internal_error", message, 500)
    body["error"]["request_id"] = request_id
    return JSONResponse(status_code=500, content=body)


class RequestTrace:
    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        request_id = "web_" + uuid4().hex
        scope.setdefault("state", {})["request_id"] = request_id

        started = disconnected = False

        async def incoming() -> Message:
            nonlocal disconnected
            try:
                message = await receive()
            except Exception:
                disconnected = True
                raise
            if message["type"] == "http.disconnect":
                disconnected = True
            return message

        async def traced(message: Message) -> None:
            nonlocal started
            if message["type"] == "http.response.start":
                started = True
                MutableHeaders(scope=message)["X-Request-Id"] = request_id
            await send(message)

        try:
            await self.app(scope, incoming, traced)
        except ClientDisconnect:
            raise
        except Exception as exc:
            if started or disconnected:
                raise
            # Handle before Starlette's outer error middleware re-raises to the server.
            response = server_error(Request(scope), exc, "Web 服务处理请求失败")
            await response(scope, receive, traced)


def log_failure(request: Request, exc: Exception) -> str:
    request_id = request.state.request_id
    # Concrete paths, exception text and source lines may contain private data.
    route = getattr(request.scope.get("route"), "path", "<unmatched>")
    frames = [f"{frame.f_globals.get('__name__')}.{frame.f_code.co_name}:{line}"
              for frame, line in walk_tb(exc.__traceback__)]
    logging.getLogger(__name__).error(
        "request_id=%s %s %s %s %s", request_id, request.method, route,
        type(exc).__name__, " > ".join(frames),
    )
    return request_id
