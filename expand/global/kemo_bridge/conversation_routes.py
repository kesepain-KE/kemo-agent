"""Device conversation, replay and internal service health routes."""
from __future__ import annotations

from datetime import date
from typing import TYPE_CHECKING, Any, Literal
import uuid
from weakref import WeakValueDictionary

import httpx

from fastapi import Path as FastAPIPath
from fastapi import Request, Response
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, ConfigDict, Field

from agent_routes import public_event
from bridge_auth import device_lease_id
from peer_store import BridgeError
from upstream import UpstreamError

if TYPE_CHECKING:
    from bridge_auth import BranchRoutes
    from app import (
        APP_SOURCE as APP_SOURCE,
        ChatRequest as ChatRequest,
        Depends as Depends,
        EVENTS as EVENTS,
        GuidanceRequest as GuidanceRequest,
        HTTPException as HTTPException,
        INSTANCE_ID as INSTANCE_ID,
        PEERS as PEERS,
        PeerIdentity as PeerIdentity,
        Query as Query,
        RUNS as RUNS,
        SERVICE_ID as SERVICE_ID,
        SERVICE_NAME as SERVICE_NAME,
        SESSION_ID_MAX_LENGTH as SESSION_ID_MAX_LENGTH,
        UPSTREAM as UPSTREAM,
        WithdrawIntegrationRequest as WithdrawIntegrationRequest,
        VERSION as VERSION,
        _run_sse as _run_sse,
        asyncio as asyncio,
        os as os,
        quote as quote,
        require_session as require_session,
        run_in_threadpool as run_in_threadpool,
        time as time,
    )


class ConversationTitle(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    title: str = Field(min_length=1, max_length=80)


class DecisionAnswer(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    option_id: str = Field(default="", max_length=80)
    text: str = Field(default="", max_length=8000)


def is_phone_session(session_id: str) -> bool:
    return bool(session_id) and not session_id.startswith("kb_")


def register_conversation_routes(routes: BranchRoutes, context: dict[str, Any]) -> None:
    globals().update(context)
    session_locks = WeakValueDictionary()

    def session_lock(peer, session_id):
        return session_locks.setdefault((peer.username, session_id), asyncio.Lock())

    def conversation_path(peer, session_id):
        if not is_phone_session(session_id):
            raise HTTPException(404, "conversation_not_found")
        return f"/api/users/{quote(peer.bound_user, safe='')}/sessions/{quote(session_id, safe='')}"

    async def stream(peer, run_id, session_id, *, after: int, endpoint: str):
        logged = False
        async for event in RUNS.stream(peer.username, run_id, after=after, session_id=session_id):
            if event is None:
                yield b": kemo-keep-alive\n\n"
                continue
            yield _run_sse(event)
            if not logged and (value := public_event(event.data)) and value.get("content"):
                await run_in_threadpool(PEERS.audit, "message_sent", peer, endpoint=endpoint)
                logged = True

    @routes.app.get("/internal/health")
    async def health() -> dict[str, Any]:
        upstream: dict[str, Any] | None = None
        try:
            upstream = await asyncio.wait_for(UPSTREAM.health(), timeout=1)
        except Exception:
            pass
        connections = EVENTS.connection_snapshot()
        return {
            "status": "ok",
            "service": SERVICE_ID,
            "display_name": SERVICE_NAME,
            "version": VERSION,
            "instance_id": INSTANCE_ID,
            "process_pid": os.getpid(),
            "upstream": "online" if upstream else "offline",
            "websocket_connections": connections["websocket_connections"],
            "connected_devices": connections["connected_devices"],
            "ts": int(time.time()),
        }


    @routes.route("GET", "/health", "status")
    async def device_health(session: PeerIdentity = Depends(require_session)) -> dict[str, str]:
        try:
            await asyncio.wait_for(UPSTREAM.ensure_authenticated(), timeout=4)
            health = await asyncio.wait_for(UPSTREAM.health(), timeout=4)
            online = isinstance(health, dict) and health.get("status") == "ok"
        except (UpstreamError, httpx.RequestError, TimeoutError):
            online = False
        return {"status": "ok", "service": SERVICE_ID, "version": VERSION,
                "upstream": "online" if online else "offline"}


    @routes.route("POST", "/chat", "chat")
    async def chat(body: ChatRequest, session: PeerIdentity = Depends(require_session)) -> StreamingResponse:
        requested_session = str(body.session_id or "").strip()
        if not requested_session:
            raise HTTPException(400, "session_id_required")
        if not is_phone_session(requested_session):
            raise HTTPException(404, "conversation_not_found")
        # Older App clients did not send a run id.  Keep that compatibility
        # contract while ensuring the broker and the SSE subscriber use the same
        # durable identifier.
        run_id = str(body.run_id or "").strip() or f"run_{uuid.uuid4().hex}"
        payload = {
            **body.model_dump(exclude={"reasoning_effort"}),
            "user": session.username,
            "source": APP_SOURCE,
            "session_id": requested_session,
            "run_id": run_id,
            "client_id": device_lease_id(session),
        }
        try:
            async with session_lock(session, requested_session):
                record = await RUNS.start(session.username, payload)
        except PermissionError as exc:
            raise HTTPException(403, str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from exc
        await run_in_threadpool(PEERS.audit, "message_received", session, endpoint="/v1/chat")

        headers = {"Cache-Control": "no-cache", "X-Accel-Buffering": "no"}
        headers["X-Kemo-Run-Id"] = str(record["run_id"])
        return StreamingResponse(
            stream(session, str(record["run_id"]), requested_session, after=0, endpoint="/v1/chat"),
            media_type="text/event-stream", headers=headers,
        )


    @routes.route("GET", "/runs/active", "run_status")
    async def active_runs(
        session_id: str = Query("", max_length=SESSION_ID_MAX_LENGTH),
        session: PeerIdentity = Depends(require_session),
    ) -> dict[str, Any]:
        requested_session = str(session_id or "").strip()
        if requested_session and not is_phone_session(requested_session):
            raise HTTPException(404, "conversation_not_found")
        return {
            "runs": RUNS.active(
                session.username,
                client_id="" if requested_session else device_lease_id(session),
                session_id=requested_session,
            ),
        }


    @routes.route("GET", "/runs/{run_id}/snapshot", "run_status")
    async def run_snapshot(
        run_id: str,
        after: int = Query(0, ge=0),
        session_id: str = Query("", max_length=SESSION_ID_MAX_LENGTH),
        session: PeerIdentity = Depends(require_session),
    ) -> dict[str, Any]:
        requested_session = str(session_id or "").strip()
        if not is_phone_session(requested_session):
            raise HTTPException(404, "run_not_found")
        try:
            return RUNS.snapshot(
                session.username,
                run_id,
                after,
                session_id=requested_session,
            )
        except KeyError as exc:
            raise HTTPException(404, "run_not_found") from exc


    @routes.route("GET", "/runs/{run_id}/stream", "run_status")
    async def resume_run_stream(
        run_id: str,
        after: int = Query(0, ge=0),
        session_id: str = Query("", max_length=SESSION_ID_MAX_LENGTH),
        session: PeerIdentity = Depends(require_session),
    ) -> StreamingResponse:
        requested_session = str(session_id or "").strip()
        if not is_phone_session(requested_session):
            raise HTTPException(404, "run_not_found")
        try:
            RUNS.snapshot(
                session.username,
                run_id,
                after,
                session_id=requested_session,
            )
        except KeyError as exc:
            raise HTTPException(404, "run_not_found") from exc

        return StreamingResponse(
            stream(session, run_id, requested_session, after=after, endpoint="/v1/runs/{run_id}/stream"),
            media_type="text/event-stream",
            headers={
                "Cache-Control": "no-cache",
                "X-Accel-Buffering": "no",
                "X-Kemo-Run-Id": run_id,
            },
        )


    @routes.route("POST", "/guidance", "chat")
    async def guidance(body: GuidanceRequest, session: PeerIdentity = Depends(require_session)) -> Any:
        try:
            scope = RUNS.scope(session.username, body.run_id)
        except KeyError as exc:
            raise HTTPException(404, "run_not_found") from exc
        requested_session = str(body.session_id or "").strip()
        stored_session = str(scope.get("session_id") or "").strip()
        if not is_phone_session(requested_session) or requested_session != stored_session:
            raise HTTPException(404, "run_not_found")
        result = await UPSTREAM.request_json(
            "POST",
            f"/api/runs/{quote(body.run_id, safe='')}/guidance",
            json_body={
                "user": session.username,
                "source": APP_SOURCE,
                "session_id": requested_session,
                "guidance": body.guidance,
                "guidance_id": body.guidance_id,
                "uploaded_files": body.uploaded_files,
            },
        )
        await run_in_threadpool(PEERS.audit, "message_received", session, endpoint="/v1/guidance")
        return result


    @routes.route("POST", "/runs/{run_id}/cancel", "chat")
    async def cancel_run(
        run_id: str,
        session_id: str = Query("", max_length=SESSION_ID_MAX_LENGTH),
        session: PeerIdentity = Depends(require_session),
    ) -> Any:
        requested_session = str(session_id or "").strip()
        if not is_phone_session(requested_session):
            raise HTTPException(404, "run_not_found")
        try:
            scope = RUNS.scope(session.username, run_id)
        except KeyError as exc:
            raise HTTPException(404, "run_not_found") from exc
        stored_session = str(scope.get("session_id") or "").strip()
        if not stored_session or stored_session != requested_session:
            raise HTTPException(404, "run_not_found")
        result = await UPSTREAM.request_json(
            "POST",
            f"/api/runs/{quote(run_id, safe='')}/cancel",
            json_body={
                "user": session.username,
                "source": APP_SOURCE,
                "session_id": requested_session,
            },
        )
        try:
            RUNS.mark_cancelling(session.username, run_id)
        except KeyError:
            pass
        return result


    async def conversation_page(peer, query, limit, before, **filters):
        params = {"source": APP_SOURCE, "query": query, "limit": limit, **filters}
        if before:
            params["before"] = before
        result = await UPSTREAM.request_json(
            "GET", f"/api/users/{quote(peer.bound_user, safe='')}/sessions", params=params,
        )
        return {**result, "sessions": [item for item in result["sessions"] if is_phone_session(item["session_id"])]}

    @routes.route("GET", "/conversations", "chat")
    async def conversations(
        request: Request, response: Response,
        source: str = Query("app"), query: str = Query(""), limit: int = Query(50, ge=1, le=100), before: str = Query(""),
        session: PeerIdentity = Depends(require_session),
        archive_date: str = Query("", pattern=r"^(?:[0-9]{4}-[0-9]{2}-[0-9]{2})?$"),
        tag_id: str | None = Query(None, pattern=r"^[0-9]{1,16}$"),
    ) -> Any:
        filters: dict[str, Any] = {}
        if archive_date:
            try:
                date.fromisoformat(archive_date)
            except ValueError:
                raise BridgeError(422, "invalid_request") from None
            filters["archive_date"] = archive_date
        if tag_id is not None:
            if len(request.query_params.getlist("tag_id")) != 1 or not 1 <= int(tag_id) <= 9_007_199_254_740_991:
                raise BridgeError(422, "invalid_request")
            filters["tag_id"] = int(tag_id)
        response.headers["Cache-Control"] = "private, no-store"
        return await conversation_page(session, query, limit, before, **filters)

    @routes.route("GET", "/history/tags", "chat")
    async def history_tags(
        response: Response, query: str = Query("", max_length=160), limit: int = Query(100, ge=1, le=200),
        offset: int = Query(0, ge=0, le=1_000_000), session: PeerIdentity = Depends(require_session),
    ) -> Any:
        response.headers["Cache-Control"] = "private, no-store"
        path = f"/api/users/{quote(session.bound_user, safe='')}/history/tags"
        payload = await UPSTREAM.request_json("GET", path, params={"query": query, "limit": limit, "offset": offset})
        return {
            **{key: payload[key] for key in ("total", "offset", "next_offset", "has_more")},
            "tags": [{"id": tag["id"], "name": tag["name"]} for tag in payload["tags"]],
        }


    @routes.route("GET", "/conversations/active", "chat")
    async def conversation_active(session: PeerIdentity = Depends(require_session)) -> Any:
        return await UPSTREAM.request_json(
            "GET",
            f"/api/users/{quote(session.username, safe='')}/sessions/active",
            params={"source": APP_SOURCE, "client_id": device_lease_id(session)},
        )


    @routes.route("POST", "/conversations/bulk-delete", "chat")
    async def conversations_delete_all(session: PeerIdentity = Depends(require_session)) -> Any:
        # Get the exact set first, so a failure to read a page cannot partially delete history.
        sessions = []
        cursor = ""
        while True:
            page = await conversation_page(session, "", 100, cursor)
            sessions.extend(item["session_id"] for item in page["sessions"])
            if not page["has_more"]:
                break
            next_cursor = page["next_cursor"]
            if not next_cursor or next_cursor == cursor:
                raise HTTPException(502, "invalid_conversation_page")
            cursor = next_cursor
        deleted, skipped, failed = [], 0, 0
        for index, session_id in enumerate(sessions):
            try:
                await delete_one(session, session_id)
                deleted.append(session_id)
            except (HTTPException, UpstreamError) as exc:
                status = exc.status_code if isinstance(exc, HTTPException) else exc.status
                if status == 409:
                    skipped += 1
                else:
                    failed = len(sessions) - index
                    break
            except httpx.RequestError:
                failed = len(sessions) - index
                break
        return {"deleted_session_ids": deleted, "skipped_sessions": skipped, "failed_sessions": failed}

    @routes.route("GET", "/conversations/{session_id}/messages", "chat")
    async def conversation_messages(
        response: Response,
        session_id: str = FastAPIPath(..., min_length=1, max_length=SESSION_ID_MAX_LENGTH),
        source: str = Query("app"), limit: int | None = Query(None, ge=1, le=100),
        before: int | None = Query(None, ge=1), after: int | None = Query(None, ge=0),
        view: Literal["raw", "turns", "process", "tool"] = Query("raw"),
        integration_id: str | None = Query(None, min_length=1, max_length=256),
        tool_seq: int | None = Query(None, ge=1),
        session: PeerIdentity = Depends(require_session),
    ) -> Any:
        path = conversation_path(session, session_id) + "/history"
        if ((view in {"process", "tool"}) != bool(integration_id)
                or (view == "tool") != (tool_seq is not None)
                or (view == "tool" and before is not None)
                or (after is not None and (view != "process" or before is not None))):
            raise BridgeError(422, "invalid_request")
        size = 1 if view == "tool" else limit or (100 if view == "raw" else 20)
        params: dict[str, Any] = {"source": APP_SOURCE, "limit": size}
        if before is not None:
            params["before"] = before
        if view == "raw":
            return await UPSTREAM.request_json("GET", path, params=params)
        params.update(view=view)
        params.update({key: value for key, value in (
            ("integration_id", integration_id), ("after", after), ("tool_seq", tool_seq),
        ) if value is not None})
        payload = await UPSTREAM.request_json("GET", path, params=params)
        response.headers["Cache-Control"] = "private, no-store"
        return {key: payload[key] for key in ("session_id", "state", "cards", "messages", "integrations", "pagination")}

    @routes.route("GET", "/conversations/{session_id}/summary-card", "chat")
    async def conversation_summary(
        response: Response, session_id: str = FastAPIPath(..., min_length=1, max_length=SESSION_ID_MAX_LENGTH),
        session: PeerIdentity = Depends(require_session),
    ) -> Any:
        response.headers["Cache-Control"] = "private, no-store"
        return await UPSTREAM.request_json("GET", conversation_path(session, session_id) + "/summary-card",
                                           params={"source": APP_SOURCE})

    @routes.route("GET", "/conversations/{session_id}/todo", "chat")
    async def conversation_todo(
        response: Response, session_id: str = FastAPIPath(..., min_length=1, max_length=SESSION_ID_MAX_LENGTH),
        integration_id: str = Query("", max_length=128), session: PeerIdentity = Depends(require_session),
    ) -> Any:
        response.headers["Cache-Control"] = "private, no-store"
        return await UPSTREAM.request_json("GET", conversation_path(session, session_id) + "/todo",
                                           params={"source": APP_SOURCE, "integration_id": integration_id})

    @routes.route("GET", "/conversations/{session_id}/decisions", "chat")
    async def conversation_decisions(
        response: Response, session_id: str = FastAPIPath(..., min_length=1, max_length=SESSION_ID_MAX_LENGTH),
        session: PeerIdentity = Depends(require_session),
    ) -> Any:
        response.headers["Cache-Control"] = "private, no-store"
        return await UPSTREAM.request_json("GET", conversation_path(session, session_id) + "/decisions",
                                           params={"source": APP_SOURCE})

    @routes.route("POST", "/conversations/{session_id}/decisions/{decision_id}/answer", "chat")
    async def answer_decision(
        body: DecisionAnswer, response: Response,
        session_id: str = FastAPIPath(..., min_length=1, max_length=SESSION_ID_MAX_LENGTH),
        decision_id: str = FastAPIPath(..., min_length=1, max_length=128),
        session: PeerIdentity = Depends(require_session),
    ) -> Any:
        if bool(body.option_id) == bool(body.text.strip()):
            raise BridgeError(422, "invalid_request")
        response.headers["Cache-Control"] = "private, no-store"
        path = conversation_path(session, session_id) + f"/decisions/{quote(decision_id, safe='')}/answer"
        return await UPSTREAM.request_json("POST", path, params={"source": APP_SOURCE}, json_body=body.model_dump())


    async def delete_one(session: PeerIdentity, session_id: str) -> Any:
        async with session_lock(session, session_id):
            if RUNS.store.active(session.username, session_id=session_id):
                raise HTTPException(409, "conversation_in_use")
            try:
                result = await UPSTREAM.request_json(
                    "DELETE",
                    f"/api/users/{quote(session.username, safe='')}/sessions/{quote(session_id, safe='')}",
                    params={"source": APP_SOURCE, "client_id": device_lease_id(session)},
                )
            except UpstreamError as exc:
                if exc.status != 404:
                    raise
                result = {"deleted": True, "session_id": session_id}
            if not isinstance(result, dict) or result.get("deleted") is not True:
                raise HTTPException(502, "conversation_delete_not_confirmed")
            RUNS.delete_session(session.username, session_id)
            return result

    @routes.route("DELETE", "/conversations/{session_id}", "chat")
    async def conversation_delete(
        session_id: str = FastAPIPath(..., min_length=1, max_length=SESSION_ID_MAX_LENGTH),
        session: PeerIdentity = Depends(require_session),
    ) -> Any:
        if not is_phone_session(session_id):
            raise HTTPException(404, "conversation_not_found")
        return await delete_one(session, session_id)

    @routes.route("PATCH", "/conversations/{session_id}", "chat")
    async def conversation_rename(
        body: ConversationTitle,
        session_id: str = FastAPIPath(..., min_length=1, max_length=SESSION_ID_MAX_LENGTH),
        session: PeerIdentity = Depends(require_session),
    ) -> Any:
        if not is_phone_session(session_id):
            raise HTTPException(404, "conversation_not_found")
        return await UPSTREAM.request_json(
            "PATCH",
            f"/api/users/{quote(session.username, safe='')}/sessions/{quote(session_id, safe='')}",
            params={"source": APP_SOURCE}, json_body=body.model_dump(),
        )

    @routes.route("POST", "/conversations/{session_id}/close", "chat")
    async def conversation_close(
        session_id: str = FastAPIPath(..., min_length=1, max_length=SESSION_ID_MAX_LENGTH),
        session: PeerIdentity = Depends(require_session),
    ) -> Any:
        if not is_phone_session(session_id):
            raise HTTPException(404, "conversation_not_found")
        return await UPSTREAM.request_json(
            "POST",
            f"/api/users/{quote(session.username, safe='')}/sessions/{quote(session_id, safe='')}/close",
            params={"source": APP_SOURCE, "client_id": device_lease_id(session)},
        )


    @routes.route("POST", "/conversations/{session_id}/reopen", "chat")
    async def conversation_reopen(
        session_id: str = FastAPIPath(..., min_length=1, max_length=SESSION_ID_MAX_LENGTH),
        session: PeerIdentity = Depends(require_session),
    ) -> Any:
        session_id = session_id.strip()
        path = conversation_path(session, session_id) + "/reopen"
        async with session_lock(session, session_id):
            if RUNS.store.active(session.username, session_id=session_id):
                raise HTTPException(409, "conversation_in_use")
            return await UPSTREAM.request_json(
                "POST", path, params={"source": APP_SOURCE},
                json_body={"client_id": device_lease_id(session)},
            )


    @routes.route("POST", "/conversations/{session_id}/compress", "chat")
    async def conversation_compress(session_id: str = FastAPIPath(..., min_length=1, max_length=SESSION_ID_MAX_LENGTH), session: PeerIdentity = Depends(require_session)) -> Any:
        if not is_phone_session(session_id):
            raise HTTPException(404, "conversation_not_found")
        return await UPSTREAM.request_json(
            "POST",
            f"/api/users/{quote(session.username, safe='')}/sessions/{quote(session_id, safe='')}/compress",
            params={"source": APP_SOURCE},
        )


    @routes.route("POST", "/conversations/{session_id}/withdraw-integration", "chat")
    async def conversation_withdraw_integration(
        body: WithdrawIntegrationRequest,
        session_id: str = FastAPIPath(..., min_length=1, max_length=SESSION_ID_MAX_LENGTH),
        session: PeerIdentity = Depends(require_session),
    ) -> Any:
        if not is_phone_session(session_id):
            raise HTTPException(404, "conversation_not_found")
        async with session_lock(session, session_id):
            if RUNS.store.active(session.username, session_id=session_id):
                raise HTTPException(409, "conversation_in_use")
            return await UPSTREAM.request_json(
                "POST",
                f"/api/users/{quote(session.username, safe='')}/sessions/{quote(session_id, safe='')}/withdraw-integration",
                params={"source": APP_SOURCE},
                json_body=body.model_dump(),
            )
