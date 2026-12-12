"""FastAPI application assembly extracted from :mod:`web.app`."""

from __future__ import annotations

from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any, Iterator, Protocol, cast

from fastapi import FastAPI
from fastapi.exceptions import ResponseValidationError
from web.auth import WebAuthConfig
from web.auth_middleware import WebAuthMiddleware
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

from web.schemas import ChatBody as _AnnotationChatBody
from web.schemas import GuidanceBody as _AnnotationGuidanceBody
from web.schemas import GuidanceHandoffBody as _AnnotationGuidanceHandoffBody
from fastapi.responses import JSONResponse as _AnnotationJSONResponse
from web.schemas import LoginBody as _AnnotationLoginBody
from fastapi import Request as _AnnotationRequest
from fastapi.exceptions import RequestValidationError as _AnnotationRequestValidationError
from web.schemas import RestartBody as _AnnotationRestartBody
from web.schemas import RunCancelBody as _AnnotationRunCancelBody
from events import RunEvent as _AnnotationRunEvent
from fastapi.responses import StreamingResponse as _AnnotationStreamingResponse
from web.schemas import TokenLoginBody as _AnnotationTokenLoginBody
from web.auth import WebAuthError as _AnnotationWebAuthError
from web.service import WebServiceError as _AnnotationWebServiceError

class HealthBackend(Protocol):
    def health(self) -> dict[str, Any]: ...


def create_app(
    *,
    root: Path | None = None,
    service: WebRunService | HealthBackend | None = None,
    auth_config: WebAuthConfig | None = None,
) -> FastAPI:
    """Create the FastAPI application and compose domain route registrars."""

    import importlib
    _app_module = importlib.import_module("web.app")
    AuthFailureLimiter = _app_module.AuthFailureLimiter
    ChatBody = _app_module.ChatBody
    ConflictError = _app_module.ConflictError
    FastAPI = _app_module.FastAPI
    FileResponse = _app_module.FileResponse
    GuidanceBody = _app_module.GuidanceBody
    InvalidRequestError = _app_module.InvalidRequestError
    JSONResponse = _app_module.JSONResponse
    LoginBody = _app_module.LoginBody
    Path = _app_module.Path
    Request = _app_module.Request
    RequestValidationError = _app_module.RequestValidationError
    RestartBody = _app_module.RestartBody
    RunCancelBody = _app_module.RunCancelBody
    RunEvent = _app_module.RunEvent
    SessionMiddleware = _app_module.SessionMiddleware
    StreamingResponse = _app_module.StreamingResponse
    TERMINAL_EVENTS = _app_module.TERMINAL_EVENTS
    TokenLoginBody = _app_module.TokenLoginBody
    WEB_SESSION_MAX_AGE_SECONDS = _app_module.WEB_SESSION_MAX_AGE_SECONDS
    WebAuthConfig = _app_module.WebAuthConfig
    WebAuthError = _app_module.WebAuthError
    WebAuthenticator = _app_module.WebAuthenticator
    WebRunService = _app_module.WebRunService
    WebServiceError = _app_module.WebServiceError
    _error_body = _app_module._error_body
    _frontend_media_type = _app_module._frontend_media_type
    _safe_internal_message = _app_module._safe_internal_message
    _spawn_restart_helper = _app_module._spawn_restart_helper
    _sse = _app_module._sse
    asyncio = _app_module.asyncio
    project_root = _app_module.project_root
    register_file_routes = _app_module.register_file_routes
    register_identity_routes = _app_module.register_identity_routes
    register_module_routes = _app_module.register_module_routes
    register_session_routes = _app_module.register_session_routes
    register_setting_routes = _app_module.register_setting_routes
    register_task_routes = _app_module.register_task_routes
    resolve_client_ip = _app_module.resolve_client_ip
    threading = _app_module.threading
    # FastAPI resolves nested route annotations against the defining module's
    # globals, not this function's local scope.  Publish the compatibility
    # aliases before registering any routes so Pydantic sees the same models as
    # it did in web.app.
    globals().update(
        {
            name: value
            for name, value in {
                "Any": Any,
                "AuthFailureLimiter": AuthFailureLimiter,
                "ChatBody": ChatBody,
                "ConflictError": ConflictError,
                "FastAPI": FastAPI,
                "FileResponse": FileResponse,
                "GuidanceBody": GuidanceBody,
                "InvalidRequestError": InvalidRequestError,
                "Iterator": Iterator,
                "JSONResponse": JSONResponse,
                "LoginBody": LoginBody,
                "Path": Path,
                "Request": Request,
                "RequestValidationError": RequestValidationError,
                "RestartBody": RestartBody,
                "RunCancelBody": RunCancelBody,
                "RunEvent": RunEvent,
                "SessionMiddleware": SessionMiddleware,
                "StreamingResponse": StreamingResponse,
                "TERMINAL_EVENTS": TERMINAL_EVENTS,
                "TokenLoginBody": TokenLoginBody,
                "WEB_SESSION_MAX_AGE_SECONDS": WEB_SESSION_MAX_AGE_SECONDS,
                "WebAuthConfig": WebAuthConfig,
                "WebAuthError": WebAuthError,
                "WebAuthenticator": WebAuthenticator,
                "WebRunService": WebRunService,
                "WebServiceError": WebServiceError,
                "_error_body": _error_body,
                "_frontend_media_type": _frontend_media_type,
                "_safe_internal_message": _safe_internal_message,
                "_spawn_restart_helper": _spawn_restart_helper,
                "_sse": _sse,
                "asyncio": asyncio,
                "project_root": project_root,
                "register_file_routes": register_file_routes,
                "register_identity_routes": register_identity_routes,
                "register_module_routes": register_module_routes,
                "register_session_routes": register_session_routes,
                "register_setting_routes": register_setting_routes,
                "register_task_routes": register_task_routes,
                "resolve_client_ip": resolve_client_ip,
                "threading": threading,
            }.items()
        }
    )
    base = (root or project_root()).resolve()
    backend = service or WebRunService(base)
    market = getattr(backend, "market", None)
    stream_cleanup = StreamCleanup()
    frontend_dist = (base / "web" / "frontend" / "dist").resolve()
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
                import logging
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
                    import logging
                    logging.getLogger(__name__).warning('Web session lifecycle inspection unavailable')

        worker = None
        if callable(getattr(backend, 'cleanup_empty_web_sessions', None)):
            worker = threading.Thread(target=sweep, name='web-empty-session-cleanup', daemon=True)
            worker.start()
        decision_worker = None
        recover_decisions = getattr(backend, "recover_decision_runs", None)
        if callable(recover_decisions):
            def recover_questions():
                import logging
                while not stop.is_set():
                    try:
                        recover_decisions()
                    except Exception:
                        logging.getLogger(__name__).exception("交互式决策恢复扫描失败")
                    stop.wait(2)
            decision_worker = threading.Thread(
                target=recover_questions, name="decision-recovery", daemon=True,
            )
            decision_worker.start()
        if market is not None and (market.state.directory / "market.sqlite3").is_file():
            market.queue.start()
        try:
            yield
        finally:
            stop.set()
            if market is not None:
                await asyncio.to_thread(market.queue.close)
            await stream_cleanup.drain()
            if worker is not None:
                await asyncio.to_thread(worker.join, 5)
            if decision_worker is not None:
                await asyncio.to_thread(decision_worker.join, 5)

    app = FastAPI(title="kemo-agent Web API", version="2", lifespan=lifespan)
    app.state.web_service = backend
    app.state.web_stream_cleanup = stream_cleanup
    configured_auth = auth_config or WebAuthConfig()
    authenticator = WebAuthenticator(configured_auth)
    auth_limiter = AuthFailureLimiter(configured_auth)
    app.state.web_auth = configured_auth
    app.state.web_auth_limiter = auth_limiter
    restart_lock = threading.Lock()
    app.state.restart_requested = False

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

    @app.exception_handler(WebServiceError)
    async def web_service_error(_: _AnnotationRequest, exc: _AnnotationWebServiceError) -> _AnnotationJSONResponse:
        return JSONResponse(
            status_code=exc.status,
            content=_error_body(exc.code, str(exc), exc.status),
            headers=exc.headers,
        )

    @app.exception_handler(WebAuthError)
    async def web_auth_error(_: _AnnotationRequest, exc: _AnnotationWebAuthError) -> _AnnotationJSONResponse:
        return JSONResponse(
            status_code=exc.status,
            content=_error_body(exc.code, str(exc), exc.status),
            headers=exc.headers,
        )

    @app.exception_handler(RequestValidationError)
    async def validation_error(_: _AnnotationRequest, exc: _AnnotationRequestValidationError) -> _AnnotationJSONResponse:
        return JSONResponse(
            status_code=400,
            content=_error_body("invalid_request", "请求字段无效", 400),
        )

    @app.exception_handler(ResponseValidationError)
    async def response_validation_error(_: _AnnotationRequest, exc: ResponseValidationError) -> _AnnotationJSONResponse:
        # Validation errors contain the rejected payload. Never expose it to
        # clients or generic exception formatting (which may include secrets).
        import logging
        paths = [list(error.get("loc", ())) for error in exc.errors()[:20]]
        logging.getLogger(__name__).error("Web response contract failed at fields: %s", paths)
        return JSONResponse(
            status_code=500,
            content=_error_body("internal_error", "服务响应不符合接口契约", 500),
        )

    @app.exception_handler(Exception)
    async def internal_error(_: _AnnotationRequest, exc: Exception) -> _AnnotationJSONResponse:
        return JSONResponse(
            status_code=500,
            content=_error_body("internal_error", _safe_internal_message(exc), 500),
        )

    @app.get("/api/health")
    async def health() -> dict[str, Any]:
        return backend.health()

    @app.post("/api/system/restart")
    async def restart_system(body: _AnnotationRestartBody) -> dict[str, Any]:
        active_run_checker = getattr(backend, "has_active_runs", None)
        if not body.force and callable(active_run_checker) and active_run_checker():
            raise ConflictError("存在正在运行的对话，请结束当前响应后再重启智能体")
        if market is not None and await asyncio.to_thread(market.state.queue_active):
            raise ConflictError("能力市场队列仍有任务，不能重启")
        with restart_lock:
            if app.state.restart_requested:
                return {"ok": True, "port": body.port, "already_requested": True}
            # Resolve the launcher at request time so tests and embedders can
            # override web.app._spawn_restart_helper after app construction,
            # preserving the original module-global lookup semantics.
            helper = getattr(
                importlib.import_module("web.app"),
                "_spawn_restart_helper",
                _spawn_restart_helper,
            )
            helper_pid = helper(base, body.port)
            app.state.restart_requested = True
        return {"ok": True, "port": body.port, "helper_pid": helper_pid}

    @app.get("/api/auth/status", response_model=AuthStatusResponse)
    async def auth_status(request: _AnnotationRequest) -> dict[str, Any]:
        session = request.session if configured_auth.enabled else None
        return authenticator.status(session)

    def auth_client_ip(request: _AnnotationRequest) -> str:
        peer = request.client.host if request.client is not None else "unknown"
        return resolve_client_ip(
            peer,
            request.headers.get("x-forwarded-for", ""),
            configured_auth.trusted_proxies,
        )

    @app.post("/api/auth/token", response_model=AuthStatusResponse)
    async def auth_token(body: _AnnotationTokenLoginBody, request: _AnnotationRequest) -> dict[str, Any]:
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
    async def auth_login(body: _AnnotationLoginBody, request: _AnnotationRequest) -> dict[str, Any]:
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
            authenticator.authenticate_password(body.username, body.password)
        except WebAuthError as exc:
            if exc.code == "invalid_credentials":
                auth_limiter.failure(client_ip, "password")
            raise
        auth_limiter.success(client_ip, "password")
        method = "token+password" if configured_auth.requires_both else "password"
        authenticator.establish(request.session, method)
        auth_limiter.clear_ip(client_ip)
        return authenticator.status(request.session)

    @app.post("/api/auth/logout", response_model=AuthLogoutResponse)
    async def auth_logout(request: _AnnotationRequest) -> dict[str, bool]:
        if configured_auth.enabled:
            authenticator.logout(request.session)
        return {"authenticated": False}

    # Domain routers keep HTTP declarations aligned with service boundaries.
    register_identity_routes(app, backend)
    register_file_routes(app, backend)
    register_module_routes(app, backend)
    register_module_workspace_routes(app, cast(WebRunService, backend))
    register_session_routes(app, backend)
    register_decision_routes(app, cast(WebRunService, backend))
    register_task_routes(app, backend)
    register_setting_routes(app, backend, configured_auth)
    register_workspace_routes(app, backend)
    if market is not None:
        register_store_routes(app, backend, market)

    @app.post("/api/runs/{run_id}/guidance")
    async def submit_guidance(run_id: str, body: _AnnotationGuidanceBody) -> dict[str, Any]:
        return getattr(backend, "submit_guidance")(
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
    def choose_guidance_handoff(run_id: str, body: _AnnotationGuidanceHandoffBody) -> dict[str, Any]:
        return getattr(backend, "choose_guidance_handoff")(
            body.user, run_id, body.guidance_id, body.execution_id, body.action,
            source=body.source, session_id=body.session_id,
        )

    @app.post("/api/runs/{run_id}/cancel")
    def cancel_run(run_id: str, body: _AnnotationRunCancelBody) -> dict[str, Any]:
        return getattr(backend, "cancel_run")(
            body.user,
            run_id,
            source=body.source,
            session_id=body.session_id,
        )

    @app.post("/api/chat")
    async def chat(body: _AnnotationChatBody, request: _AnnotationRequest) -> _AnnotationStreamingResponse:
        cancel_event = threading.Event()
        events: Iterator[_AnnotationRunEvent] | None = None
        from store.runtime.contracts import StoreError
        try:
            content_options: dict[str, Any] = {"content": body.content} if body.content else {}
            if body.uploaded_files:
                content_options["uploaded_files"] = body.uploaded_files
            if body.capability_references:
                content_options["capability_references"] = body.capability_references
            # stream_chat 可能在用户级并发闸前有界等待；放入工作线程，避免
            # 一个用户的排队请求阻塞 FastAPI 事件循环和其他用户的 API。
            def prepare_stream():
                interval_getter = getattr(backend, "sse_heartbeat_seconds", None)
                interval = (
                    interval_getter(body.user)
                    if callable(interval_getter)
                    else DEFAULT_SSE_HEARTBEAT_SECONDS
                )
                if body.plan_id:
                    prepared = getattr(backend, "stream_plan")(
                        body.user,
                        body.session_id,
                        body.plan_id,
                        cancel_event=cancel_event,
                        run_id=body.run_id,
                        source=body.source,
                        client_id=body.client_id,
                    )
                else:
                    prepared = getattr(backend, "stream_chat")(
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
                                "phase": "web_stream",
                            },
                        )
                    )
            except asyncio.CancelledError:
                raise
            except Exception:
                if not cancel_event.is_set():
                    yield _sse(
                        RunEvent(
                            type="error",
                            error={
                                "message": "Web 流式桥接失败",
                                "exception_type": "WebStreamError",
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

    @app.get("/{full_path:path}", include_in_schema=False)
    async def frontend(full_path: str):
        if full_path == "api" or full_path.startswith("api/"):
            return JSONResponse(
                status_code=404,
                content=_error_body("not_found", "接口不存在", 404),
            )

        index = frontend_dist / "index.html"
        if not index.is_file():
            return JSONResponse(
                status_code=503,
                content=_error_body(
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

    return app
