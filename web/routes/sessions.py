"""会话生命周期、历史和会话级运行状态路由。"""

from __future__ import annotations

from web.api_contracts import (
    DeleteHistoryTagResponse, HistoryTagAssignmentResponse, HistoryTagResponse,
    HistoryTagsResponse, RuntimeResponse, SessionTagsResponse, TokenReport,
)
from web.operation_contracts import (
    DeleteSessionResponse, DeleteSessionsResponse, SessionExecutionStopResponse,
)

import asyncio
from typing import Annotated, Any, Literal

from fastapi import FastAPI, Path, Query, Request, Response

from run.conversation import session_todo
from web.services.history import summary_card
from web.schemas import (
    HistoryTagAssignmentBody,
    HistoryTagNameBody,
    SessionClientBody,
    SessionRenameBody,
    SessionMarksBody,
    SessionWithdrawIntegrationBody,
)
from web.errors import InvalidRequestError
from web.service import WebRunService

HistoryTagId = Annotated[int, Path(ge=1, le=9_007_199_254_740_991)]


def register_session_routes(app: FastAPI, backend: WebRunService) -> None:
    @app.get("/api/users/{user}/sessions")
    async def sessions(
        request: Request,
        user: str,
        source: str = Query(default="web"),
        query: str = Query(default=""),
        limit: int = Query(default=50, ge=1, le=100),
        before: str = Query(default=""),
        archive_date: str = Query(default="", alias="date"),
        favorites_only: bool = Query(default=False),
        recent_first: bool = Query(default=False),
        pinned_only: bool = Query(default=False),
        tag_id: int | None = Query(default=None, ge=1, le=9_007_199_254_740_991),
    ) -> dict[str, Any]:
        tag_ids = request.query_params.getlist("tag_id")
        if tag_ids and (len(tag_ids) != 1 or not tag_ids[0].isascii() or not tag_ids[0].isdecimal()):
            raise InvalidRequestError("tag_id 必须是单个正整数")
        options: dict[str, Any] = {}
        if favorites_only:
            options["favorites_only"] = True
        if recent_first:
            options["recent_first"] = True
        if pinned_only:
            options["pinned_only"] = True
        if tag_id is not None:
            options["tag_id"] = tag_id
        return await asyncio.to_thread(
            backend.sessions, user, source=source, query=query, limit=limit,
            before=before, archive_date=archive_date, **options,
        )

    @app.get("/api/users/{user}/history/tags", response_model=HistoryTagsResponse)
    async def history_tags(user: str, response: Response, query: str = Query("", max_length=160),
                           limit: int = Query(100, ge=1, le=200),
                           offset: int = Query(0, ge=0, le=1_000_000)) -> dict[str, Any]:
        response.headers["Cache-Control"] = "private, no-store"
        return await asyncio.to_thread(backend.history_tags, user, query=query, limit=limit, offset=offset)

    @app.post("/api/users/{user}/history/tags", response_model=HistoryTagResponse)
    async def create_history_tag(user: str, body: HistoryTagNameBody) -> dict[str, Any]:
        return await asyncio.to_thread(backend.create_history_tag, user, body.name)

    @app.patch("/api/users/{user}/history/tags/{tag_id}", response_model=HistoryTagResponse)
    async def rename_history_tag(user: str, tag_id: HistoryTagId, body: HistoryTagNameBody) -> dict[str, Any]:
        return await asyncio.to_thread(backend.rename_history_tag, user, tag_id, body.name)

    @app.delete("/api/users/{user}/history/tags/{tag_id}", response_model=DeleteHistoryTagResponse)
    async def delete_history_tag(user: str, tag_id: HistoryTagId) -> dict[str, Any]:
        return await asyncio.to_thread(backend.delete_history_tag, user, tag_id)

    @app.get("/api/users/{user}/sessions/{session_id}/tags", response_model=SessionTagsResponse)
    async def session_tags(user: str, session_id: str, response: Response,
                           source: str = Query("web")) -> dict[str, Any]:
        response.headers["Cache-Control"] = "private, no-store"
        return await asyncio.to_thread(backend.session_tags, user, source, session_id)

    @app.put("/api/users/{user}/history/tags/{tag_id}/assignment", response_model=HistoryTagAssignmentResponse)
    async def assign_history_tag(user: str, tag_id: HistoryTagId,
                                 body: HistoryTagAssignmentBody) -> dict[str, Any]:
        return await asyncio.to_thread(backend.set_session_tag, user, tag_id, **body.model_dump())

    @app.delete("/api/users/{user}/sessions", response_model=DeleteSessionsResponse)
    async def delete_all_sessions(
        user: str,
        source: str = Query(default="web"),
        client_id: str = Query(default=""),
    ) -> dict[str, Any]:
        return await asyncio.to_thread(
            backend.delete_all_sessions, user, source=source, client_id=client_id
        )

    @app.get("/api/users/{user}/sessions/active")
    async def active_session(
        user: str,
        client_id: str = Query(default=""),
        source: str = Query(default="web"),
    ) -> dict[str, Any]:
        return await asyncio.to_thread(
            backend.active_session,
            user,
            client_id,
            source=source,
        )

    @app.post("/api/users/{user}/sessions")
    async def create_session(
        user: str,
        body: SessionClientBody | None = None,
    ) -> dict[str, Any]:
        return await asyncio.to_thread(
            backend.create_session,
            user,
            body.client_id if body is not None else "",
        )

    @app.post("/api/users/{user}/sessions/{session_id}/close")
    async def close_session(
        user: str,
        session_id: str,
        source: str = Query(default="web"),
        client_id: str = Query(default=""),
    ) -> dict[str, Any]:
        return await asyncio.to_thread(
            backend.close_session,
            user,
            session_id,
            source=source,
            client_id=client_id,
        )

    @app.post("/api/users/{user}/sessions/{session_id}/summary/retry")
    async def retry_session_summary(
        user: str,
        session_id: str,
        source: str = Query(default="web"),
    ) -> dict[str, Any]:
        return await asyncio.to_thread(
            backend.retry_session_summary,
            user,
            session_id,
            source=source,
        )

    @app.post("/api/users/{user}/sessions/{session_id}/lease")
    async def session_lease(
        user: str,
        session_id: str,
        body: SessionClientBody,
        source: str = Query(default="web"),
    ) -> dict[str, Any]:
        return await asyncio.to_thread(
            backend.session_lease, user, session_id, body.client_id, source=source,
            **({"lease_sequence": body.lease_sequence} if body.lease_sequence is not None else {}),
        )

    @app.post("/api/users/{user}/sessions/{session_id}/reopen")
    async def reopen_session(
        user: str,
        session_id: str,
        body: SessionClientBody | None = None,
        source: str = Query(default="web"),
    ) -> dict[str, Any]:
        return await asyncio.to_thread(
            backend.reopen_session,
            user,
            session_id,
            body.client_id if body is not None else "",
            source=source,
        )

    @app.post("/api/users/{user}/sessions/{session_id}/lease/release")
    async def release_session_lease(
        user: str,
        session_id: str,
        body: SessionClientBody,
        source: str = Query(default="web"),
    ) -> dict[str, Any]:
        return await asyncio.to_thread(
            backend.release_session_lease,
            user,
            session_id,
            body.client_id,
            source=source,
            **({"lease_sequence": body.lease_sequence} if body.lease_sequence is not None else {}),
        )

    @app.patch("/api/users/{user}/sessions/{session_id}/marks")
    async def mark_session(
        user: str, session_id: str, body: SessionMarksBody,
        source: str = Query(default="web"),
    ) -> dict[str, Any]:
        return await asyncio.to_thread(
            backend.mark_session, user, session_id, source=source,
            pinned=body.pinned, favorite=body.favorite,
        )

    @app.patch("/api/users/{user}/sessions/{session_id}")
    async def rename_session(
        user: str,
        session_id: str,
        body: SessionRenameBody,
        source: str = Query(default="web"),
    ) -> dict[str, Any]:
        return backend.rename_session(user, session_id, body.title, source=source)

    @app.delete("/api/users/{user}/sessions/{session_id}", response_model=DeleteSessionResponse)
    async def delete_session(
        user: str,
        session_id: str,
        source: str = Query(default="web"),
        client_id: str = Query(default=""),
    ) -> dict[str, Any]:
        return await asyncio.to_thread(
            backend.delete_session,
            user,
            session_id,
            source=source,
            client_id=client_id,
        )

    @app.post("/api/users/{user}/sessions/{session_id}/compress")
    async def compress_session(
        user: str,
        session_id: str,
        source: str = Query(default="web"),
    ) -> dict[str, Any]:
        return await asyncio.to_thread(
            backend.compress_session,
            user,
            session_id,
            source=source,
        )

    @app.post(
        "/api/users/{user}/sessions/{session_id}/execution/stop",
        response_model=SessionExecutionStopResponse,
    )
    async def stop_session_execution(
        user: str,
        session_id: str,
        source: str = Query(default="web"),
    ) -> dict[str, Any]:
        return await asyncio.to_thread(
            backend.stop_session_execution,
            user,
            session_id,
            source=source,
        )

    @app.post("/api/users/{user}/sessions/{session_id}/extract-memory")
    async def extract_session_memory(
        user: str,
        session_id: str,
        source: str = Query(default="web"),
    ) -> dict[str, Any]:
        return await asyncio.to_thread(
            backend.extract_session_memory,
            user,
            session_id,
            source=source,
        )

    @app.post("/api/users/{user}/sessions/{session_id}/withdraw-integration")
    async def withdraw_integration(
        user: str,
        session_id: str,
        body: SessionWithdrawIntegrationBody,
        source: str = Query(default="web"),
    ) -> dict[str, Any]:
        return await asyncio.to_thread(
            backend.withdraw_integration,
            user,
            session_id,
            body.expected_integration_count,
            body.prompt,
            expected_integration_id=body.expected_integration_id,
            source=source,
            uploaded_files=body.uploaded_files,
            upload_checksums=body.upload_checksums,
        )




    @app.get("/api/users/{user}/sessions/{session_id}/history")
    async def history(
        user: str,
        session_id: str,
        source: str = Query(default="web"),
        limit: int | None = Query(default=None, ge=1, le=100),
        before: int | None = Query(default=None, ge=1),
        view: Literal["raw", "turns", "process", "tool", "recovery"] = "raw",
        integration_id: str | None = Query(default=None, min_length=1, max_length=256),
        after: int | None = Query(default=None, ge=0),
        tool_seq: int | None = Query(default=None, ge=1),
    ) -> dict[str, Any]:
        options: dict[str, Any] = {"source": source}
        if view != "raw":
            options.update(view=view, integration_id=integration_id, after=after, tool_seq=tool_seq)
        if limit is not None:
            options["limit"] = limit
        if before is not None:
            options["before"] = before
        return await asyncio.to_thread(backend.history, user, session_id, **options)

    @app.get("/api/users/{user}/overview")
    async def overview(
        user: str,
        session_id: str = Query(default=""),
        source: str = Query(default="web"),
    ) -> dict[str, Any]:
        return await asyncio.to_thread(backend.overview, user, session_id=session_id, source=source)

    @app.get("/api/users/{user}/sessions/{session_id}/summary-card")
    async def session_summary_card(user: str, session_id: str, response: Response,
                                   source: str = Query(default="web")):
        response.headers["Cache-Control"] = "private, no-store"
        name = backend.require_user(user)
        identity = backend.require_session_id(session_id)
        origin = backend.require_source(source)
        return await asyncio.to_thread(summary_card, backend.root, name, origin, identity)

    @app.get("/api/users/{user}/sessions/{session_id}/todo")
    async def todo(user: str, session_id: str, response: Response,
                   source: str = Query(default="web"), integration_id: str = Query("", max_length=128)):
        response.headers["Cache-Control"] = "private, no-store"
        name = backend.require_user(user)
        identity = backend.require_session_id(session_id)
        origin = backend.require_source(source)
        board = await asyncio.to_thread(session_todo, backend.root, name, origin, identity,
                                        integration_id=integration_id)
        return {"board": board}

    @app.get("/api/users/{user}/sessions/{session_id}/run")
    async def current_run(user: str, session_id: str, source: str = "web"):
        return await asyncio.to_thread(backend.current_run, user, session_id, source=source)

    @app.get("/api/runs/{run_id}/events")
    async def run_events(run_id: str, user: str, session_id: str, source: str = "web",
                         after: int = Query(default=0, ge=0),
                         history_seq: int = Query(default=0, ge=0)):
        return await asyncio.to_thread(
            backend.run_events, user, run_id, source=source, session_id=session_id,
            after=after, history_seq=history_seq,
        )

    @app.get("/api/runs/{run_id}")
    async def run_snapshot(run_id: str, user: str, session_id: str, source: str = "web"):
        return await asyncio.to_thread(
            backend.run_snapshot, user, run_id, session_id=session_id, source=source,
        )

    @app.get("/api/users/{user}/runtime/logs")
    async def runtime_logs(
        user: str,
        category: Literal["all", "backend", "threads", "terminal", "message"] = "all",
        page: int = Query(default=1, ge=1),
        page_size: int = Query(default=25, ge=1, le=100),
        refresh: bool = False,
    ) -> dict[str, Any]:
        return await asyncio.to_thread(backend.runtime_logs, user, category=category,
                                       page=page, page_size=page_size, refresh=refresh)

    @app.get("/api/users/{user}/runtime/tokens", response_model=TokenReport)
    async def token_consumption(
        user: str,
        period: Literal["today", "7d", "30d", "year", "all"] = "today",
        dimension: Literal["session", "turn", "agent", "task", "root", "tool", "call", "execution", "model", "purpose", "request"] = "session",
        page: int = Query(default=1, ge=1, le=10_000_000),
        page_size: int = Query(default=15, ge=1, le=100),
        session: str | None = Query(None, max_length=2048),
        turn: str | None = Query(None, max_length=256),
        agent: str | None = Query(None, max_length=256),
        task: str | None = Query(None, max_length=256),
        root: str | None = Query(None, max_length=256),
        tool: str | None = Query(None, max_length=256),
        call: str | None = Query(None, max_length=128),
        execution: str | None = Query(None, max_length=128),
        model: str | None = Query(None, max_length=512),
        purpose: str | None = Query(None, max_length=64),
    ) -> dict[str, Any]:
        return await asyncio.to_thread(
            backend.token_consumption, user, period=period, dimension=dimension, page=page,
            page_size=page_size, filters=dict(session=session, turn=turn, agent=agent,
                                             task=task, root=root, tool=tool, call=call,
                                             execution=execution, model=model, purpose=purpose),
        )

    @app.get("/api/users/{user}/runtime/status", response_model=RuntimeResponse, response_model_exclude_unset=True)
    async def runtime_status(
        user: str,
        session_id: str = Query(default=""),
        source: str = Query(default="web"),
        sections: str = Query(default=""),
    ) -> dict[str, Any]:
        return await asyncio.to_thread(
            backend.runtime_status,
            user,
            session_id=session_id,
            source=source,
            sections=sections,
        )
