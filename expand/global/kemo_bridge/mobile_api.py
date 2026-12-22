"""Read-only mobile projections added after the legacy Bridge contract."""
from __future__ import annotations

from typing import TYPE_CHECKING, Any, Literal
from urllib.parse import quote

from fastapi import Depends, Query, Response
from pydantic import BaseModel, ConfigDict, Field

from bridge_auth import require_session
from peer_store import PeerIdentity

if TYPE_CHECKING:
    from bridge_auth import BranchRoutes
    from upstream import UpstreamClient


MemoryTier = Literal["seven_days", "one_month", "half_year", "permanent"]
UsagePeriod = Literal["today", "7d", "30d", "year", "all"]
UsageDimension = Literal["session", "turn", "agent", "task", "tool", "call", "model", "purpose", "request"]


class MemorySearch(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    query: str = Field(max_length=4000)


def _private(value: Any, response: Response) -> Any:
    response.headers["Cache-Control"] = "private, no-store"
    return value


def _user_path(peer: PeerIdentity) -> str:
    return f"/api/users/{quote(peer.bound_user, safe='')}"


def register_mobile_api(routes: BranchRoutes, upstream: UpstreamClient) -> None:
    @routes.route("GET", "/runtime/tokens", "token_usage")
    async def runtime_tokens(
        response: Response,
        period: UsagePeriod = "today",
        dimension: UsageDimension = "session",
        page: int = Query(1, ge=1, le=10_000_000),
        page_size: int = Query(15, ge=1, le=100),
        session: str | None = Query(None, max_length=2048),
        turn: str | None = Query(None, max_length=256),
        agent: str | None = Query(None, max_length=256),
        task: str | None = Query(None, max_length=256),
        tool: str | None = Query(None, max_length=256),
        call: str | None = Query(None, max_length=128),
        model: str | None = Query(None, max_length=512),
        purpose: str | None = Query(None, max_length=64),
        peer: PeerIdentity = Depends(require_session),
    ) -> Any:
        params = {"period": period, "dimension": dimension, "page": page, "page_size": page_size}
        params.update({key: value for key, value in {
            "session": session, "turn": turn, "agent": agent, "task": task, "tool": tool,
            "call": call, "model": model, "purpose": purpose,
        }.items() if value is not None})
        value = await upstream.request_json("GET", _user_path(peer) + "/runtime/tokens", params=params)
        return _private(value, response)

    @routes.route("GET", "/memory/summary", "memory_read")
    async def memory_summary(
        response: Response, peer: PeerIdentity = Depends(require_session),
    ) -> Any:
        value = await upstream.request_json("GET", _user_path(peer) + "/memory/summary")
        return _private(memory_projection(value), response)

    @routes.route("POST", "/memory/summary", "memory_read")
    async def search_memory_summary(
        body: MemorySearch, response: Response, peer: PeerIdentity = Depends(require_session),
    ) -> Any:
        value = await upstream.request_json("POST", _user_path(peer) + "/memory/summary",
                                            json_body={"query": body.query})
        return _private(memory_projection(value), response)

    @routes.route("GET", "/memory/item", "memory_read")
    async def memory_item(
        response: Response,
        tier: MemoryTier = Query(...),
        filename: str = Query(..., min_length=1, max_length=180),
        peer: PeerIdentity = Depends(require_session),
    ) -> Any:
        value = await upstream.request_json("GET", _user_path(peer) + "/memory/item",
                                            params={"tier": tier, "filename": filename})
        return _private({key: value[key] for key in (
            "user", "memory_ref", "filename", "tier", "id", "revision", "content", "tags", "importance",
            "classification_state", "paused", "weight", "created_at", "content_updated_at", "updated_at", "last_used_at", "tier_entered_at",
            "expires_at", "timezone",
        ) if key in value}, response)

    @routes.route("GET", "/memory/sources", "memory_read")
    async def memory_sources(
        response: Response,
        memory_ref: str = Query(..., min_length=1, max_length=180),
        archive_id: str | None = Query(None, max_length=4096),
        limit: int = Query(20, ge=1, le=50),
        offset: int = Query(0, ge=0, le=1_000_000),
        peer: PeerIdentity = Depends(require_session),
    ) -> Any:
        params = {"memory_ref": memory_ref, "limit": limit, "offset": offset}
        if archive_id is not None:
            # With an archive selected, upstream offset pages cards in that archive.
            params["archive_id"] = archive_id
        value = await upstream.request_json("GET", _user_path(peer) + "/memory/sources", params=params)
        return _private(value, response)


def context_projection(context: dict[str, Any]) -> dict[str, Any]:
    """Expose occupancy and limits, not the prompt or private runtime metadata."""
    result = {key: context[key] for key in (
        "available", "used_tokens", "max_tokens", "percent", "compression_threshold", "cards_active",
        "last_seq", "integration_count", "active_integrations", "view_epoch",
    ) if key in context}
    snapshot = context.get("context_snapshot")
    if not isinstance(snapshot, dict):
        return result
    metrics = {key: snapshot[key] for key in (
        "available", "source", "measurement", "captured_at", "system_prompt_tokens", "tool_schema_tokens",
        "conversation_tokens", "summary_tokens", "other_tokens", "total_tokens", "capacity_tokens",
        "input_limit_source", "input_limit_tokens", "compression_threshold", "context_window_tokens",
        "context_window_source", "output_reserve_tokens", "request_output_limit_tokens", "capability_unknown",
        "compression_ratio", "compression_target_tokens", "percent", "cards_active", "last_seq", "view_epoch",
        "active_integrations", "wire_tokens",
    ) if key in snapshot}
    policy = snapshot.get("context_policy")
    if isinstance(policy, dict):
        metrics["context_policy"] = {key: policy[key] for key in (
            "mode", "scope", "manual_limit", "decision_status",
        ) if key in policy}
    result["context_snapshot"] = metrics
    return result


def memory_projection(value: Any) -> Any:
    """Keep list/search responses free of full bodies and local paths."""
    if not isinstance(value, dict):
        return value
    items = []
    for item in value.get("items", []):
        if not isinstance(item, dict):
            continue
        items.append({key: item[key] for key in (
            "memory_ref", "filename", "tier", "id", "revision", "paused", "tags", "importance",
            "classification_state", "weight", "created_at", "content_updated_at", "updated_at",
            "last_used_at", "tier_entered_at", "expires_at", "timezone", "preview", "truncated",
        ) if key in item})
    return {**{key: value[key] for key in ("user", "summary") if key in value}, "items": items}
