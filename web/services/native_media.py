"""Restore native-media references, including receipts written before UI linkage."""
from __future__ import annotations

import json
import sqlite3
from pathlib import Path
from typing import Any

from run.cards import card_read_connection, session_key
from run.extensions import (
    MAX_RUN_MEDIA_ITEMS, AttachmentError, local_preview_path,
    public_media_assets, resolve_retained_media,
)
from web.errors import NotFoundError
from web.services.media_snapshot import MediaSnapshot, verified_snapshot

_STATES = {"queued", "prepared", "included", "failed", "not_sent", "unconfirmed"}


def _retained_paths(root: Path, user: str, session_id: str, ids: list[str]) -> list[str]:
    try:
        _, retained = resolve_retained_media(root, user, ids, source="web", session_id=session_id, read_only=True)
    except (AttachmentError, OSError, sqlite3.Error, ValueError):
        return []
    return [item["path"] for item in retained if isinstance(item.get("path"), str)]


def media_inputs(root: Path, user: str, values: Any, *, paths: Any = None,
                 call_id: str = "", final: bool = False, retained_session: str = "",
                 sources: MediaSources | None = None) -> list[dict[str, Any]]:
    if not isinstance(values, list):
        return []
    result = []
    candidates = [value for value in paths[:8] if isinstance(value, str)] if isinstance(paths, list) else []
    if retained_session:
        ids = [row["asset_id"] for row in values[:8] if isinstance(row, dict)
               and row.get("scope") == "external" and isinstance(row.get("asset_id"), str)]
        candidates.extend(_retained_paths(root, user, retained_session, ids))
    for raw in values[:MAX_RUN_MEDIA_ITEMS]:
        if not isinstance(raw, dict):
            continue
        raw = dict(raw)
        # Restoring a receipt does not make a tool argument a public file path.
        if not raw.get("relative_path") and not raw.get("path"):
            matches = [path for path in candidates if Path(path).name == raw.get("name")]
            if sources is not None and raw.get("scope") == "external" and raw.get("asset_id"):
                if resolved := sources.resolve(raw, candidates):
                    raw["path"] = str(resolved)
            elif len(matches) == 1:
                raw["path"] = matches[0]
            elif candidates and (path := local_preview_path(root, user, raw, candidates)):
                raw["path"] = str(path)
        public = public_media_assets([raw], root=root, user=user)
        if not public:
            continue
        raw_state = raw.get("status")
        state = raw_state if isinstance(raw_state, str) and raw_state in _STATES else "queued"
        result.append({
            **public[0],
            "tool_call_id": call_id or str(raw.get("tool_call_id") or ""),
            "attachment_id": str(raw.get("attachment_id") or ""),
            "status": "not_sent" if final and state in {"queued", "prepared"} else state,
            **({"error": str(raw["error"])[:1000]} if raw.get("error") else {}),
        })
    return result


def _receipts(db, key: str, call_id: str = ""):
    where = "AND c.tool_call_id=?" if call_id else """
        AND json_extract(c.raw_payload, '$.original_call.name') IN ('attach_media', 'multimodal')
        AND json_array_length(c.raw_payload, '$.original_call.arguments.paths') > 0
    """
    rows = db.execute(f"""
        SELECT c.raw_payload FROM context_cards c
        JOIN card_sessions s ON s.session_key=c.session_key
        JOIN card_integrations i ON i.integration_id=c.integration_id AND i.session_key=c.session_key
        JOIN card_integration_metadata m ON m.integration_id=i.integration_id
        WHERE c.session_key=? AND c.raw_kind='tool_result' {where}
          AND s.lifecycle!='deleted' AND s.generation=i.generation
          AND json_extract(m.value_json, '$.withdrawn') IS NOT 1
        ORDER BY c.seq DESC
    """, (key, call_id) if call_id else (key,))
    for row in rows:
        payload = json.loads(row["raw_payload"])
        call = payload.get("original_call") or {}
        wrapper = payload.get("result")
        if not isinstance(wrapper, dict) or wrapper.get("ok") is not True:
            continue
        body = wrapper.get("result")
        if not isinstance(body, dict):
            continue
        arguments = call.get("arguments") or {}
        paths = arguments.get("paths")
        paths = [p.strip() for p in paths[:8] if isinstance(p, str)] if isinstance(paths, list) else []
        if call.get("name") == "attach_media" and body.get("delivery") == "native_main":
            for asset in body.get("assets") or []:
                if isinstance(asset, dict) and isinstance(asset.get("asset_id"), str):
                    yield asset, paths
        elif not call_id and call.get("name") == "multimodal" and body.get("ok") is True:
            # 专用模型也可以是后续 attach_media(asset_ids=...) 的最初登记者。
            for asset_id in body.get("asset_ids") or []:
                if isinstance(asset_id, str):
                    yield {"asset_id": asset_id}, paths


class MediaSources:
    """Only consult durable references when the current receipt has no matching path."""

    def __init__(self, root: Path, user: str, session_id: str):
        self.root, self.user = root, user
        self.key = session_key("web", session_id)
        self.paths: dict[str, list[str]] | None = None

    def resolve(self, asset: dict[str, Any], paths: list[str]) -> Path | None:
        direct = local_preview_path(self.root, self.user, asset, paths)
        if direct is not None:
            return direct
        if self.paths is None:
            self.paths = {}
            with card_read_connection(self.root, self.user) as db:
                if db is not None:
                    for source, candidates in _receipts(db, self.key):
                        known = self.paths.setdefault(source["asset_id"], [])
                        for candidate in candidates:
                            if candidate not in known:
                                known.append(candidate)
        return local_preview_path(self.root, self.user, asset, self.paths.get(asset["asset_id"], []))


def native_original(service, user, session_id: str, call_id: str, asset_id: str) -> MediaSnapshot:
    """Every request, including a Range cache hit, must still have a live Web receipt."""
    name = service.require_user(user)
    identity = service.require_session_id(session_id)
    sources = MediaSources(service.root, name, identity)
    with card_read_connection(service.root, name) as db:
        match = next(((asset, paths) for asset, paths in _receipts(db, sources.key, call_id)
                      if asset["asset_id"] == asset_id), None) if db is not None and call_id else None
    if match is None:
        raise NotFoundError("没有对应的媒体回执")
    asset, paths = match
    path = sources.resolve(asset, paths)
    if path is None:
        raise NotFoundError("原媒体文件已移动、发生变化或不可用")
    return verified_snapshot(path, asset)
