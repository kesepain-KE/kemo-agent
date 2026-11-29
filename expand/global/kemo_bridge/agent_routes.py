"""The deliberately small external-agent conversation surface."""
from __future__ import annotations

import hashlib
import json
import re
import uuid
from contextlib import aclosing
from dataclasses import replace
from typing import Any, AsyncGenerator, AsyncIterator

import httpx
from fastapi import Depends, Header, HTTPException, Query
from pydantic import BaseModel, ConfigDict, Field
from starlette.concurrency import run_in_threadpool
from starlette.responses import JSONResponse, StreamingResponse

from bridge_auth import BranchRoutes, require_session
from bridge_config import (
    MAX_EVENT_ID, PEER_ACK_HEADER, PEER_CHAT_PATH, PEER_FRAME_BYTES, PEER_RESULT_PATH, PEER_RUN_HEADER, PEER_RUN_PATTERN,
    PEER_TRACE_FIELDS, PEER_TRACE_HEADER, VERSION, peer_sse,
)
from payload_tools import credential_key
from peer_store import PeerIdentity, PeerStore
from run_broker import TERMINAL_STATUSES, RunBroker, StoredEvent, TerminalStatus, _failure, _terminal_data, _terminal_status
from upstream import UpstreamClient, UpstreamError

_PAGE_EVENTS = 128
_KEEP_ALIVE = b": kemo-keep-alive\n\n"
_TRACE_TYPES = {
    "reasoning_delta": "reasoning", "reasoning": "reasoning",
    "tool_call_start": "tool_call", "tool_call": "tool_call",
    "tool_call_result": "tool_result", "tool_result": "tool_result",
}
_FILE_FIELDS = {"content", "new_text", "old_text"}
_FILE_CHARS = 2000
_SECRET = re.compile(
    r"""(?ix)\b(?:sk-[a-z0-9_-]{17,}|ghp_[a-z0-9_-]{16,})"""
    r"""|\b(?:bearer\s+|(?:token|password|secret)["']?\s*[:=]\s*)"""
    r"""(?:"[^"\r\n]{20,}"|'[^'\r\n]{20,}'|[^\s"'<>&,;)}\]]{20,})"""
)
_PATH_START = r"(?:[A-Za-z]:[\\/]|\\\\|/)"
_PATH_FIELDS = ("path", "paths", "directory", "directories", "cwd", "dir")
_PATH = re.compile(
    rf"""(?P<quote>["']){_PATH_START}[^\r\n]*?(?P=quote)"""
    rf"""|(?<![\w:/\\]){_PATH_START}[^\s"'<>|,;)\]}}]+"""
)


class PeerChat(BaseModel):
    model_config = ConfigDict(extra="forbid")
    session_id: str = Field(min_length=1, max_length=128)
    prompt: str = Field(min_length=1)
    run_id: str = Field(default="", max_length=128, pattern=r"^[A-Za-z0-9_-]*$")


def conversation_key(peer: PeerIdentity, key: str) -> str:
    return f"kb_{peer.peer_id.replace('-', '')}_{hashlib.sha256(key.encode()).hexdigest()[:32]}"


def _chat_keys(peer: PeerIdentity, session_id: str, external_id: str) -> tuple[str, str]:
    return conversation_key(peer, session_id.strip()), "run_" + conversation_key(peer, external_id)


def _mask_trace(text: str) -> str:
    return _PATH.sub("<path>", _SECRET.sub("<redacted>", text))


def _trace_event(value: dict, kind: str) -> dict:
    truncated = False

    def clip(text: str, limit: int) -> str:
        nonlocal truncated
        if len(text) > limit:
            truncated = True
        return text[:limit]

    def preview(item: Any) -> str:
        return item if isinstance(item, str) else json.dumps(item, ensure_ascii=False, separators=(",", ":"))

    def scrub(item: Any, field: str = "") -> Any:
        field = field.casefold()
        if isinstance(item, str):
            if field.endswith(_PATH_FIELDS) and re.match(_PATH_START, item.lstrip()):
                return "<path>"
            item = _mask_trace(item)
        elif isinstance(item, dict):
            item = {_mask_trace(key): "<redacted>" if credential_key(key) else scrub(part, key)
                    for key, part in item.items()}
        elif isinstance(item, list):
            item = [scrub(part, "" if field in _FILE_FIELDS else field) for part in item]
        if field in _FILE_FIELDS and len(text := preview(item)) > _FILE_CHARS:
            return clip(text, _FILE_CHARS)
        return item

    field, *labels = PEER_TRACE_FIELDS[kind]
    result: dict[str, Any] = {"type": kind}
    for label in labels:
        if isinstance(text := value.get(label), str):
            result[label] = clip(_mask_trace(text), 256)
    if field in value:
        result[field] = scrub(value[field])
    if truncated:
        result["truncated"] = True
    if len(peer_sse(result, event_id=MAX_EVENT_ID)) > PEER_FRAME_BYTES:
        text = preview(result[field])
        result.update({field: "", "truncated": True})
        budget = PEER_FRAME_BYTES - len(peer_sse(result, event_id=MAX_EVENT_ID))
        # Fit a character prefix by its JSON-escaped UTF-8 size, including SSE overhead.
        lo, hi = 0, min(len(text), budget)
        while lo < hi:
            mid = (lo + hi + 1) // 2
            if len(json.dumps(text[:mid], ensure_ascii=False).encode("utf-8")) - 2 <= budget:
                lo = mid
            else:
                hi = mid - 1
        result[field] = text[:lo]
    return result


def _final_text(raw: str) -> str | None:
    if raw.strip() == "[DONE]":
        return None
    value = json.loads(raw)
    if not isinstance(value, dict) or value.get("type") != "done":
        return None
    metadata = value.get("metadata")
    if not isinstance(metadata, dict) or metadata.get("committed") is not True:
        return None
    items = metadata.get("final_item_ids")
    if isinstance(items, list) and items and isinstance(metadata.get("text"), str):
        return metadata["text"]
    return None


def public_event(raw: str, include_trace: bool = False) -> dict | None:
    terminal = _terminal_status(raw)
    if terminal is not None:
        result: dict[str, Any] = {"type": "done", "status": terminal.status}
        if terminal.status in {"failed", "cancelled", "interrupted"}:
            result.update(code=terminal.code, transient=terminal.transient, phase=terminal.phase)
        elif _final_text(raw) is not None:
            # Keep the terminal frame small, even when the committed answer is large.
            result["result_available"] = True
        return result
    try:
        value = json.loads(raw)
    except ValueError:
        return None
    if not isinstance(value, dict):
        return None
    kind = value.get("type")
    if kind == "text_delta" and isinstance(value.get("content"), str):
        return {"type": "text_delta", "content": value["content"]}
    if include_trace and isinstance(kind, str) and (trace_type := _TRACE_TYPES.get(kind)):
        return _trace_event(value, trace_type)
    return None


def _sse_response(events, external_id: str) -> StreamingResponse:
    return StreamingResponse(events, media_type="text/event-stream", headers={
        PEER_RUN_HEADER: external_id, "Cache-Control": "no-store", "X-Accel-Buffering": "no",
    })


def _replay_record(runs: RunBroker, peer_id: str, run_id: str, session_id: str) -> dict:
    record = runs.store.get(peer_id, run_id)
    if record["session_id"] != session_id:
        raise KeyError(run_id)
    return record


def _validate_replay(runs: RunBroker, peer_id: str, run_id: str, session_id: str, after: int) -> None:
    record = _replay_record(runs, peer_id, run_id, session_id)
    if after > record["last_event_id"]:
        raise HTTPException(400, "invalid_after_event")
    if after < record["last_event_id"]:
        first = runs.store.events_after(peer_id, run_id, after, limit=1)
        if first and (value := public_event(first[0].data)) is not None:
            # Report oversized legacy text before sending the HTTP 200 headers.
            if len(peer_sse(value, event_id=first[0].event_id)) > PEER_FRAME_BYTES:
                raise HTTPException(413, "peer_event_too_large")


async def _replay_events(
    runs: RunBroker, peer_id: str, run_id: str, session_id: str, after: int,
) -> AsyncGenerator[StoredEvent | None, None]:
    def read_batch(cursor: int) -> list[StoredEvent]:
        _replay_record(runs, peer_id, run_id, session_id)
        return runs.store.events_after(peer_id, run_id, cursor, limit=_PAGE_EVENTS)

    while True:
        # Catch up before subscribing: writes made while sending a frame may
        # already have notified the broker. Keep each replay read bounded.
        try:
            batch = await run_in_threadpool(read_batch, after)
        except KeyError:
            return
        if batch:
            for event in batch:
                after = event.event_id
                yield event
            continue
        async with aclosing(runs.stream(peer_id, run_id, after=after, session_id=session_id)) as live:
            async for event in live:
                yield event
                if event is not None:
                    after = event.event_id
                    break
            else:
                return


def _page_end(runs: RunBroker, peer_id: str, run_id: str, session_id: str, cursor: int) -> dict:
    record = _replay_record(runs, peer_id, run_id, session_id)
    page = {"type": "page", "after_event": cursor}
    if record["status"] in TERMINAL_STATUSES and cursor >= record["last_event_id"]:
        latest = runs.store.events_after(peer_id, run_id, cursor - 1, limit=1)
        terminal = public_event(latest[0].data) if latest else None
        if terminal is None or terminal["type"] != "done":
            # A restart can mark a run interrupted without appending a terminal event.
            status = record["status"]
            if status in {"completed", "cancelled"}:
                outcome = TerminalStatus(status, phase="stream")
            else:
                code = "upstream_stream_incomplete" if status == "interrupted" else "bridge_internal"
                outcome = replace(_failure(code, "stream"), status=status)
            terminal = public_event(_terminal_data(outcome, {"type": "done"}))
        page["terminal"] = terminal
    return page


def _audit_received(peers: PeerStore, peer: PeerIdentity, run_id: str) -> None:
    with peers.connection(write=True) as db:
        if not db.execute("SELECT 1 FROM peer_audit WHERE peer_id=? AND action='message_received' AND run_id=?",
                          (peer.peer_id, run_id)).fetchone():
            peers.audit_row(db, "message_received", peer_id=peer.peer_id, channel=peer.channel,
                            endpoint=PEER_CHAT_PATH, run_id=run_id)


def register_agent_routes(routes: BranchRoutes, peers: PeerStore, runs: RunBroker, upstream: UpstreamClient) -> None:
    @routes.route("GET", "/status", "status")
    async def status(peer: PeerIdentity = Depends(require_session)):
        try:
            online = bool(await upstream.health())
        except (httpx.HTTPError, UpstreamError):
            online = False
        return {"online": online, "busy": runs.is_busy(peer.peer_id), "version": VERSION}

    @routes.route("POST", "/chat", "chat")
    async def chat(
        body: PeerChat,
        peer: PeerIdentity = Depends(require_session),
        ack: str = Header(default="", alias=PEER_ACK_HEADER),
    ):
        if not body.session_id.strip() or not body.prompt.strip():
            raise HTTPException(400, "session_and_prompt_required")
        external_id = body.run_id.strip() or uuid.uuid4().hex
        session_id, run_id = _chat_keys(peer, body.session_id, external_id)
        record = await runs.start(peer.peer_id, {
            "user": peer.bound_user, "source": "app", "session_id": session_id,
            "run_id": run_id, "prompt": body.prompt,
        }, peer_run=True)
        await run_in_threadpool(_audit_received, peers, peer, run_id)

        async def generate():
            if ack == "1":
                if await run_in_threadpool(peers.is_current, peer):
                    yield peer_sse({"type": "accepted"})
                return
            logged = False
            async for event in runs.stream(peer.peer_id, record["run_id"], session_id=session_id):
                if not await run_in_threadpool(peers.is_current, peer):
                    return
                if event is None:
                    yield _KEEP_ALIVE
                elif (value := public_event(event.data)) is not None:
                    yield peer_sse(value, event_id=event.event_id)
                    if not logged and value["type"] == "text_delta" and value["content"]:
                        await run_in_threadpool(peers.audit, "message_sent", peer, endpoint=PEER_CHAT_PATH, run_id=run_id)
                        logged = True

        return _sse_response(generate(), external_id)

    @routes.route("GET", "/chat", "chat")
    async def replay(
        session_id: str = Query(min_length=1, max_length=128),
        after_event: int = Query(default=0, ge=0, le=MAX_EVENT_ID),
        external_id: str = Header(alias=PEER_RUN_HEADER, max_length=128, pattern=PEER_RUN_PATTERN),
        trace: str = Header(default="", alias=PEER_TRACE_HEADER),
        peer: PeerIdentity = Depends(require_session),
    ):
        if not session_id.strip():
            raise HTTPException(400, "session_id_required")
        session_key, run_id = _chat_keys(peer, session_id, external_id)
        try:
            await run_in_threadpool(_validate_replay, runs, peer.peer_id, run_id, session_key, after_event)
        except KeyError:
            # A query must never submit work, including after journal expiry.
            raise HTTPException(404, "run_not_found", headers={PEER_RUN_HEADER: external_id}) from None
        except HTTPException as exc:
            if exc.status_code == 413:
                raise HTTPException(413, exc.detail, headers={PEER_RUN_HEADER: external_id}) from None
            raise

        async def generate():
            logged = False
            cursor, count, size = after_event, 0, 0
            async with aclosing(_replay_events(runs, peer.peer_id, run_id, session_key, after_event)) as events:
                async for event in events:
                    trace_allowed = await run_in_threadpool(peers.current_trace_permission, peer)
                    if trace_allowed is None:
                        return
                    if event is None:
                        if size + len(_KEEP_ALIVE) > PEER_FRAME_BYTES:
                            break
                        size += len(_KEEP_ALIVE)
                        yield _KEEP_ALIVE
                        continue
                    value = public_event(event.data, include_trace=trace == "1" and trace_allowed)
                    if value is not None:
                        frame = peer_sse(value, event_id=event.event_id)
                        if size + len(frame) > PEER_FRAME_BYTES:
                            break
                        size += len(frame)
                        yield frame
                        if value["type"] == "done":
                            return
                        if not logged and value["type"] == "text_delta" and value["content"]:
                            await run_in_threadpool(peers.audit, "message_sent", peer, endpoint=PEER_CHAT_PATH,
                                                    run_id=run_id)
                            logged = True
                    cursor = event.event_id
                    count += 1
                    if count == _PAGE_EVENTS:
                        break
            if not await run_in_threadpool(peers.is_current, peer):
                return
            try:
                page = await run_in_threadpool(_page_end, runs, peer.peer_id, run_id, session_key, cursor)
            except KeyError:
                return
            yield peer_sse(page)

        return _sse_response(generate(), external_id)

    @routes.route("GET", "/chat/result", "chat")
    def chat_result(
        session_id: str = Query(min_length=1, max_length=128),
        external_id: str = Header(alias=PEER_RUN_HEADER, max_length=128, pattern=PEER_RUN_PATTERN),
        peer: PeerIdentity = Depends(require_session),
    ):
        session_key, run_id = _chat_keys(peer, session_id, external_id)
        try:
            record = _replay_record(runs, peer.peer_id, run_id, session_key)
        except KeyError:
            raise HTTPException(404, "run_not_found") from None
        latest = (runs.store.events_after(peer.peer_id, run_id, record["last_event_id"] - 1, limit=1)
                  if record["status"] == "completed" else [])
        text = _final_text(latest[0].data) if latest else None
        if text is None:
            raise HTTPException(404, "final_text_unavailable")
        if text:
            peers.audit("message_sent", peer, endpoint=PEER_RESULT_PATH, run_id=run_id)
        return JSONResponse({"final_text": text}, headers={PEER_RUN_HEADER: external_id, "Cache-Control": "no-store"})
