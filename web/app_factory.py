"""Assemble the Web API without mutating module globals during startup."""
from __future__ import annotations

import asyncio
from contextlib import AsyncExitStack, asynccontextmanager
import json
import logging
from pathlib import Path
import threading
from typing import Any, Iterator, Protocol, TypedDict, cast

from fastapi import Depends, FastAPI, Request
from fastapi.exceptions import RequestValidationError, ResponseValidationError
from fastapi.responses import FileResponse, JSONResponse, RedirectResponse, StreamingResponse
from starlette.middleware.sessions import SessionMiddleware

from events import RunEvent, TERMINAL_EVENTS
from run.config import project_root
from run.conversation import CredentialInputError
from web.access import check_access, require_profile
from web.auth import (
    AuthFailureLimiter, WEB_SESSION_MAX_AGE_SECONDS, WebAuthConfig,
    WebAuthError, WebAuthenticator, resolve_client_ip,
)
from web.errors import ConflictError, InvalidRequestError, WebServiceError
from web.routes.files import register_file_routes
from web.routes.identity import register_identity_routes
from web.routes.modules import register_module_routes
from web.routes.sessions import register_session_routes
from web.routes.settings import register_setting_routes
from web.routes.tasks import register_task_routes
from web.schemas import (
    ChatBody, GuidanceBody, GuidanceHandoffBody, LoginBody, PackageReferenceIntent, RestartBody,
    RunCancelBody, TokenLoginBody,
)
from web.auth_middleware import WebAuthMiddleware
from web.request_policy import RequestTrace, check_user_input, error_body, log_failure, server_error
from web.operation_contracts import AuthStatusResponse, AuthLogoutResponse
from web.service import WebRunService
from web.routes.workspace import register_workspace_routes
from web.routes.module_workspaces import register_module_workspace_routes
from web.routes.decisions import register_decision_routes
from web.routes.store import register_store_routes
from web.streaming import (
    ClosingStreamingResponse,
    DEFAULT_SSE_HEARTBEAT_SECONDS,
    DISCONNECT_POLL_SECONDS,
    HEARTBEAT_FRAME,
    StreamCleanup,
)


class HealthBackend(Protocol):
    def health(self) -> dict[str, Any]: ...


def create_app(
    *,
    root: Path | None = None,
    service: WebRunService | HealthBackend | None = None,
    auth_config: WebAuthConfig | None = None,
) -> FastAPI:
    """Create the FastAPI application and compose domain route registrars."""

    base = (root or project_root()).resolve()
    backend = service or WebRunService(base)
    market = getattr(backend, "market", None)
    stream_cleanup = StreamCleanup()
    app = FastAPI(dependencies=[Depends(check_access)], title="kemo-agent Web API", version="2", lifespan=_lifespan(backend, market, stream_cleanup))
    app.state.web_service = backend
    app.state.web_stream_cleanup = stream_cleanup
    configured_auth = auth_config or WebAuthConfig()
    _register_errors(app)
    _register_system(app, base, backend, market, configured_auth)
    _register_auth(app, configured_auth)
    app.add_middleware(RequestTrace)
    web = cast(WebRunService, backend)
    # Domain routers keep HTTP declarations aligned with service boundaries.
    register_identity_routes(app, web)
    register_file_routes(app, web)
    register_module_routes(app, web)
    register_module_workspace_routes(app, web)
    register_session_routes(app, web)
    register_decision_routes(app, web)
    register_task_routes(app, web)
    register_setting_routes(app, web, configured_auth)
    register_workspace_routes(app, web)
    if market is not None:
        register_store_routes(app, web, market)
    _register_chat(app, web, stream_cleanup)
    _register_frontend(app, (base / "web" / "frontend" / "dist").resolve())
    return app


def _sse(event: RunEvent) -> bytes:
    payload = json.dumps(event.to_dict(), ensure_ascii=False, separators=(",", ":"))
    return f"event: {event.type}\ndata: {payload}\n\n".encode("utf-8")


def _frontend_media_type(path: Path) -> str | None:
    return {
        ".css": "text/css",
        ".js": "text/javascript",
        ".json": "application/json",
        ".mjs": "text/javascript",
        ".svg": "image/svg+xml",
        ".wasm": "application/wasm",
    }.get(path.suffix.lower())


def _lifespan(backend: HealthBackend, market, stream_cleanup: StreamCleanup):
    @asynccontextmanager
    async def lifespan(_app):
        stop = threading.Event()

        def sweep():
            try:
                delay = max(0.0, float(getattr(backend, 'startup_inspection_delay_seconds', 90.0)))
            except (TypeError, ValueError):
                delay = 90.0
            if stop.wait(delay):
                return
            try:
                inspector = getattr(backend, 'inspect_conversation_spaces_on_startup', None)
                if callable(inspector):
                    inspector(stop)
                else:
                    getattr(backend, "cleanup_empty_web_sessions")(stop)
            except Exception:
                logging.getLogger(__name__).warning('Startup Web session inspection unavailable')
            while not stop.wait(60):
                try:
                    inspector = getattr(backend, 'inspect_conversation_spaces_on_startup', None)
                    if callable(inspector):
                        inspector(
                            stop,
                            queue_reason='offline_session_expired',
                            event_name='offline_session_inspection',
                        )
                    else:
                        getattr(backend, "cleanup_empty_web_sessions")(stop)
                except Exception:
                    # A failed inspection must not kill the lifecycle worker.
                    logging.getLogger(__name__).warning('Web session lifecycle inspection unavailable')

        recover_decisions = getattr(backend, "recover_decision_runs", None)

        async with AsyncExitStack() as cleanup:
            try:
                if callable(getattr(backend, 'cleanup_empty_web_sessions', None)):
                    worker = threading.Thread(target=sweep, name='web-empty-session-cleanup', daemon=True)
                    worker.start()
                    cleanup.push_async_callback(asyncio.to_thread, worker.join, 5)
                if callable(recover_decisions):
                    def recover_questions():
                        while not stop.is_set():
                            try:
                                recover_decisions()
                            except Exception as error:
                                logging.getLogger(__name__).warning("交互式决策恢复扫描失败 (%s)", type(error).__name__)
                            stop.wait(2)
                    decisions = threading.Thread(target=recover_questions, name="decision-recovery", daemon=True)
                    decisions.start()
                    cleanup.push_async_callback(asyncio.to_thread, decisions.join, 5)
                cleanup.push_async_callback(stream_cleanup.drain)
                if market is not None:
                    cleanup.push_async_callback(asyncio.to_thread, market.queue.close)
                    if (market.state.directory / "market.sqlite3").is_file():
                        market.queue.start()
                yield
            finally:
                stop.set()

    return lifespan


def _register_errors(app: FastAPI) -> None:
    @app.exception_handler(CredentialInputError)
    async def credential_input_error(_: Request, exc: CredentialInputError) -> JSONResponse:
        return JSONResponse(status_code=400, content=error_body(exc.code, str(exc), 400))

    @app.exception_handler(WebServiceError)
    async def web_service_error(request: Request, exc: WebServiceError) -> JSONResponse:
        body = error_body(exc.code, str(exc), exc.status)
        if exc.status >= 500:
            body["error"]["request_id"] = log_failure(request, exc)
        return JSONResponse(
            status_code=exc.status,
            content=body,
            headers=exc.headers,
        )

    @app.exception_handler(WebAuthError)
    async def web_auth_error(_: Request, exc: WebAuthError) -> JSONResponse:
        return JSONResponse(
            status_code=exc.status,
            content=error_body(exc.code, str(exc), exc.status),
            headers=exc.headers,
        )

    @app.exception_handler(RequestValidationError)
    async def validation_error(_: Request, exc: RequestValidationError) -> JSONResponse:
        return JSONResponse(
            status_code=400,
            content=error_body("invalid_request", "请求字段无效", 400),
        )

    @app.exception_handler(ResponseValidationError)
    async def response_validation_error(request: Request, exc: ResponseValidationError) -> JSONResponse:
        return server_error(request, exc, "服务响应不符合接口契约")


def _register_system(app: FastAPI, base: Path, backend: HealthBackend, market, configured_auth: WebAuthConfig) -> None:
    restart_lock = threading.Lock()
    app.state.restart_requested = False

    @app.get("/api/health")
    async def health() -> dict[str, Any]:
        result = backend.health()
        if configured_auth.allowed_hosts == ("*",):
            return {**result, "unrestricted_host": True}
        return result

    @app.post("/api/system/restart")
    async def restart_system(body: RestartBody) -> dict[str, Any]:
        active_run_checker = getattr(backend, "has_active_runs", None)
        if not body.force and callable(active_run_checker) and active_run_checker():
            raise ConflictError("存在正在运行的对话，请结束当前响应后再重启智能体")
        if market is not None and await asyncio.to_thread(market.state.queue_active):
            raise ConflictError("能力市场队列仍有任务，不能重启")
        with restart_lock:
            if app.state.restart_requested:
                return {"ok": True, "port": body.port, "already_requested": True}
            from web.app import _spawn_restart_helper
            helper_pid = _spawn_restart_helper(base, body.port)
            app.state.restart_requested = True
        return {"ok": True, "port": body.port, "helper_pid": helper_pid}


def _register_auth(app: FastAPI, configured_auth: WebAuthConfig) -> None:
    authenticator = WebAuthenticator(configured_auth)
    auth_limiter = AuthFailureLimiter(configured_auth)
    app.state.web_auth = configured_auth
    app.state.web_auth_limiter = auth_limiter

    # SessionMiddleware must wrap the auth guard so request.session is available.
    app.add_middleware(WebAuthMiddleware, authenticator=authenticator)
    if configured_auth.enabled:
        app.add_middleware(
            SessionMiddleware,
            secret_key=configured_auth.session_secret,
            session_cookie=configured_auth.cookie_name,
            max_age=WEB_SESSION_MAX_AGE_SECONDS,
            same_site="lax",
            https_only=configured_auth.cookie_secure,
        )

    @app.get("/api/auth/status", response_model=AuthStatusResponse)
    async def auth_status(request: Request) -> dict[str, Any]:
        session = request.session if configured_auth.enabled else None
        return authenticator.status(session)

    def auth_client_ip(request: Request) -> str:
        peer = request.client.host if request.client is not None else "unknown"
        return resolve_client_ip(
            peer,
            request.headers.get("x-forwarded-for", ""),
            configured_auth.trusted_proxies,
        )

    @app.post("/api/auth/token", response_model=AuthStatusResponse)
    async def auth_token(body: TokenLoginBody, request: Request) -> dict[str, Any]:
        client_ip = auth_client_ip(request)
        auth_limiter.check(client_ip, "token")
        try:
            authenticator.authenticate_token(body.token)
        except WebAuthError as exc:
            if exc.code == "invalid_credentials":
                auth_limiter.failure(client_ip, "token")
            raise
        auth_limiter.success(client_ip, "token")
        if configured_auth.requires_both:
            authenticator.establish_token_stage(request.session)
        else:
            authenticator.establish(request.session, "token")
            auth_limiter.clear_ip(client_ip)
        return authenticator.status(request.session)

    @app.post("/api/auth/login", response_model=AuthStatusResponse)
    async def auth_login(body: LoginBody, request: Request) -> dict[str, Any]:
        if configured_auth.requires_both and not authenticator.token_stage_verified(
            request.session
        ):
            raise WebAuthError(
                "auth_stage_required",
                "请先完成访问令牌验证",
                409,
            )
        client_ip = auth_client_ip(request)
        auth_limiter.check(client_ip, "password")
        try:
            actor = await asyncio.to_thread(authenticator.authenticate_password, body.username, body.password)
        except WebAuthError as exc:
            if exc.code == "invalid_credentials":
                auth_limiter.failure(client_ip, "password")
            raise
        auth_limiter.success(client_ip, "password")
        method = "token+password" if configured_auth.requires_both else "password"
        authenticator.establish(request.session, method, actor)
        auth_limiter.clear_ip(client_ip)
        return authenticator.status(request.session)

    @app.post("/api/auth/logout", response_model=AuthLogoutResponse)
    async def auth_logout(request: Request) -> dict[str, bool]:
        if configured_auth.enabled:
            authenticator.logout(request.session)
        return {"authenticated": False}


class _ChatOptions(TypedDict, total=False):
    content: list[dict[str, object]]
    uploaded_files: list[str]
    upload_checksums: dict[str, str]
    capability_references: list[PackageReferenceIntent]


def _register_chat(app: FastAPI, backend: WebRunService, stream_cleanup: StreamCleanup) -> None:
    @app.post("/api/runs/{run_id}/guidance")
    async def submit_guidance(run_id: str, body: GuidanceBody, request: Request) -> dict[str, Any]:
        require_profile(request, body.user)
        await asyncio.to_thread(check_user_input, backend, body.guidance)
        return backend.submit_guidance(
            body.user,
            run_id,
            body.guidance,
            source=body.source,
            session_id=body.session_id,
            guidance_id=body.guidance_id,
            uploaded_files=body.uploaded_files,
            mode=body.mode,
        )

    @app.post("/api/runs/{run_id}/guidance/handoff")
    def choose_guidance_handoff(run_id: str, body: GuidanceHandoffBody, request: Request) -> dict[str, Any]:
        require_profile(request, body.user)
        return backend.choose_guidance_handoff(
            body.user, run_id, body.guidance_id, body.execution_id, body.action,
            source=body.source, session_id=body.session_id,
        )

    @app.post("/api/runs/{run_id}/cancel")
    def cancel_run(run_id: str, body: RunCancelBody, request: Request) -> dict[str, Any]:
        require_profile(request, body.user)
        return backend.cancel_run(
            body.user,
            run_id,
            source=body.source,
            session_id=body.session_id,
        )

    @app.post("/api/chat")
    async def chat(body: ChatBody, request: Request) -> StreamingResponse:
        require_profile(request, body.user)
        await asyncio.to_thread(check_user_input, backend, body.prompt.strip() + "".join(
            item["text"] for item in body.content if item.get("type") == "text" and isinstance(item.get("text"), str)
        ))
        cancel_event = threading.Event()
        events: Iterator[RunEvent] | None = None
        from store.runtime.contracts import StoreError
        try:
            content_options: _ChatOptions = {"content": body.content} if body.content else {}
            if body.uploaded_files:
                content_options["uploaded_files"] = body.uploaded_files
            if body.upload_checksums:
                content_options["upload_checksums"] = body.upload_checksums
            if body.capability_references:
                content_options["capability_references"] = body.capability_references
            # stream_chat 可能在用户级并发闸前有界等待；放入工作线程，避免
            # 一个用户的排队请求阻塞 FastAPI 事件循环和其他用户的 API。
            def prepare_stream() -> tuple[Iterator[RunEvent], float]:
                interval = (backend.sse_heartbeat_seconds(body.user)
                            if hasattr(backend, "sse_heartbeat_seconds") else DEFAULT_SSE_HEARTBEAT_SECONDS)
                if body.plan_id:
                    prepared = backend.stream_plan(
                        body.user,
                        body.session_id,
                        body.plan_id,
                        cancel_event=cancel_event,
                        run_id=body.run_id,
                        source=body.source,
                        client_id=body.client_id,
                    )
                else:
                    prepared = backend.stream_chat(
                        body.user,
                        body.session_id,
                        body.prompt,
                        cancel_event=cancel_event,
                        run_id=body.run_id,
                        source=body.source,
                        client_id=body.client_id,
                        **content_options,
                    )
                return prepared, interval

            chat_task = asyncio.create_task(asyncio.to_thread(prepare_stream))
            try:
                # Before response headers exist we must preserve real HTTP
                # validation/congestion errors. Poll disconnects rather than
                # starting SSE early and silently converting HTTP 503 to 200.
                while not chat_task.done():
                    if await request.is_disconnected():
                        raise asyncio.CancelledError
                    await asyncio.wait({chat_task}, timeout=DISCONNECT_POLL_SECONDS)
                events, interval = chat_task.result()
            except asyncio.CancelledError:
                cancel_event.set()
                # Keep ownership if the gate concurrently grants admission.
                # close() must also work before the first next().
                await stream_cleanup.abandon_preparation(chat_task)
                raise
        except (WebServiceError, StoreError):
            raise
        except Exception as exc:
            raise InvalidRequestError("无法创建聊天请求") from exc

        assert events is not None

        iterator = iter(events)
        pending = None
        cleanup_started = False

        async def close_stream():
            nonlocal cleanup_started
            if not cleanup_started:
                cleanup_started = True
                await stream_cleanup.close(iterator, pending)

        async def generate():
            nonlocal pending
            terminal = False
            try:
                while True:
                    if await request.is_disconnected():
                        break
                    if pending is None:
                        pending = asyncio.create_task(
                            asyncio.to_thread(next, iterator, None)
                        )
                    # A timeout never cancels or replaces the one real read.
                    done, _ = await asyncio.wait({pending}, timeout=interval)
                    if not done:
                        if await request.is_disconnected():
                            break
                        yield HEARTBEAT_FRAME
                        continue
                    event = pending.result()
                    pending = None
                    if event is None:
                        break
                    if not isinstance(event, RunEvent):
                        event = RunEvent(
                            type="error",
                            error={
                                "message": "Run 服务返回了无效事件",
                                "exception_type": "InvalidRunEvent",
                                "request_id": request.state.request_id,
                                "phase": "web_stream",
                            },
                        )
                    yield _sse(event)
                    if event.type in TERMINAL_EVENTS:
                        terminal = True
                        break
                if not terminal and not cancel_event.is_set():
                    yield _sse(
                        RunEvent(
                            type="error",
                            error={
                                "message": "Run 流在终态事件前结束",
                                "exception_type": "MissingTerminalEvent",
                                "request_id": request.state.request_id,
                                "phase": "web_stream",
                            },
                        )
                    )
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                if not cancel_event.is_set():
                    log_failure(request, exc)
                    yield _sse(
                        RunEvent(
                            type="error",
                            error={
                                "message": "Web 流式桥接失败",
                                "exception_type": "WebStreamError",
                                "request_id": request.state.request_id,
                                "phase": "web_stream",
                            },
                        )
                    )
            finally:
                await close_stream()

        return ClosingStreamingResponse(
            generate(),
            on_close=close_stream,
            media_type="text/event-stream",
            headers={
                "Cache-Control": "no-cache",
                "X-Accel-Buffering": "no",
                "X-Kemo-Run-Id": body.run_id,
                "X-Kemo-Heartbeat-Seconds": f"{interval:g}",
            },
        )


def _register_frontend(app: FastAPI, frontend_dist: Path) -> None:
    @app.get("/runtime", include_in_schema=False)
    async def legacy_runtime(request: Request):
        query = request.url.query
        return RedirectResponse("/agents" + ("?" + query if query else ""), status_code=308)

    @app.get("/{full_path:path}", include_in_schema=False)
    async def frontend(full_path: str):
        if full_path == "api" or full_path.startswith("api/"):
            return JSONResponse(
                status_code=404,
                content=error_body("not_found", "接口不存在", 404),
            )

        index = frontend_dist / "index.html"
        if not index.is_file():
            return JSONResponse(
                status_code=503,
                content=error_body(
                    "ui_not_built",
                    "前端尚未构建，请在 web/frontend 执行 npm.cmd run build",
                    503,
                ),
            )

        candidate = (frontend_dist / full_path).resolve()
        try:
            candidate.relative_to(frontend_dist)
        except ValueError:
            candidate = index
        if full_path and candidate.is_file():
            relative = candidate.relative_to(frontend_dist)
            cache_control = (
                "public, max-age=31536000, immutable"
                if relative.parts and relative.parts[0] == "assets"
                else "no-cache"
            )
            return FileResponse(
                candidate,
                media_type=_frontend_media_type(candidate),
                headers={"Cache-Control": cache_control},
            )
        return FileResponse(
            index,
            headers={
                "Cache-Control": "no-store, no-cache, must-revalidate",
                "Pragma": "no-cache",
                "Expires": "0",
            },
        )
