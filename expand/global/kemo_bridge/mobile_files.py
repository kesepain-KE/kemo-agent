"""File browser operations for the authenticated mobile channel."""
from __future__ import annotations

import shutil
from stat import S_ISREG
from pathlib import Path
from typing import Annotated, Literal
from urllib.parse import quote
from uuid import uuid4

from anyio import CancelScope
from fastapi import Depends, Query
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, ConfigDict, Field

from artifact_store import ArtifactStore, file_under, is_link
from bridge_auth import BranchRoutes, require_session
from peer_store import BridgeError, PeerIdentity, now
from upstream import UpstreamClient
from uploads import _RESERVED

FileScope = Literal["upload", "download"]
KnowledgeScope = Literal["user", "shared", "global"]
RelativePath = Annotated[str, Query(min_length=1, max_length=4096)]


class FileChange(BaseModel):
    model_config = ConfigDict(extra="forbid")
    action: Literal["copy", "rename", "trash"]
    name: str = Field(default="", max_length=240)


def _relative(value: str) -> list[str]:
    parts = value.split("/")
    if any(
        not part or part.startswith(".") or part != part.strip() or part.endswith(".")
        or part.casefold() in {"__pycache__", "classify.sql", "classify.sqlite3", "kemo-graph-storage"}
        or part.partition(".")[0].rstrip(" .").upper() in _RESERVED
        or any(char in '<>:"\\|?*' or ord(char) < 32 or ord(char) == 127 for char in part)
        for part in parts
    ):
        raise BridgeError(400, "invalid_file_path")
    return parts


def _local_file(root: Path, parts: list[str]) -> Path:
    current = root
    if is_link(current):
        raise BridgeError(400, "invalid_file_path")
    for part in parts:
        current /= part
        if is_link(current):
            raise BridgeError(400, "invalid_file_path")
    return current


def _change_file(root: Path, path: str, change: FileChange) -> tuple[Path, dict]:
    parts = _relative(path)
    source = _local_file(root, parts)
    try:
        info = source.stat()
    except FileNotFoundError as exc:
        raise BridgeError(404, "file_not_found") from exc
    if not S_ISREG(info.st_mode):
        raise BridgeError(404, "file_not_found")
    if info.st_nlink != 1:
        raise BridgeError(403, "linked_file_forbidden")
    if change.action == "trash":
        # Keep original relative location under a unique, hidden recovery directory.
        trash = _local_file(root, [".mobile-trash"])
        target = trash / uuid4().hex / Path(*parts)
        target.parent.mkdir(parents=True, exist_ok=False)
        source.rename(target)
        return target, {"trashed": True}

    name = change.name.strip()
    if "/" in name or len(name.encode()) > 240:
        raise BridgeError(400, "invalid_file_name")
    _relative(name)
    target = _local_file(root, [*parts[:-1], name])
    if target.exists():
        raise BridgeError(409, "file_exists")
    # Reserve the destination without overwriting any sibling, including on Unix.
    try:
        if change.action == "copy":
            with source.open("rb") as original:
                with target.open("xb") as output:
                    try:
                        shutil.copyfileobj(original, output, length=1024 * 1024)
                    except BaseException:
                        output.close()
                        target.unlink(missing_ok=True)
                        raise
        else:
            target.touch(exist_ok=False)
            try:
                source.replace(target)
            except BaseException:
                target.unlink(missing_ok=True)
                raise
    except FileExistsError as exc:
        raise BridgeError(409, "file_exists") from exc
    return target, {"path": "/".join([*parts[:-1], name]), "action": change.action}


async def _stream_file(upstream: UpstreamClient, endpoint: str, path: str, *, preview: bool) -> StreamingResponse:
    _relative(path)
    response = await upstream.open_stream("GET", endpoint, params={"path": path}, read_timeout=60)
    media_type = response.headers.get("content-type", "").split(";", 1)[0].strip().lower()
    if response.status_code != 200 or (preview and not (
        media_type in {"application/pdf", "text/plain"} or media_type.startswith(("image/", "audio/", "video/"))
    )):
        await response.aclose()
        raise BridgeError(502, "invalid_file_response")

    async def content():
        try:
            async for chunk in response.aiter_bytes(64 * 1024):
                yield chunk
        finally:
            with CancelScope(shield=True):
                await response.aclose()

    headers = {
        "Cache-Control": "private, no-store",
        "X-Content-Type-Options": "nosniff",
        "Content-Security-Policy": "sandbox; default-src 'none'",
    }
    if not preview:
        headers["Content-Disposition"] = "attachment; filename*=UTF-8''" + quote(path.rsplit("/", 1)[-1], safe="")
        media_type = media_type or "application/octet-stream"
    if (length := response.headers.get("content-length")) and not response.headers.get("content-encoding"):
        headers["Content-Length"] = length
    return StreamingResponse(content(), media_type=media_type, headers=headers)


def register_mobile_files(device: BranchRoutes, grants: ArtifactStore, upstream: UpstreamClient) -> None:
    def file_path(peer: PeerIdentity, area: str, path: str) -> Path:
        root = grants.peers.user_directory(peer.bound_user)
        return file_under(root, root.joinpath(area, *_relative(path)))

    def required_grant(peer: PeerIdentity, path: str, endpoint: str) -> str:
        return grants.find_for_file(peer, file_path(peer, "download", path), endpoint=endpoint)

    @device.route("GET", "/files/{scope}/preview", "file_list")
    async def file_preview(scope: FileScope, path: RelativePath, peer: PeerIdentity = Depends(require_session)):
        area = "file_upload" if scope == "upload" else scope
        if scope == "download":
            required_grant(peer, path, "/v1/files/{scope}/preview")
        else:
            file_path(peer, area, path)
        return await _stream_file(upstream, f"/api/users/{quote(peer.bound_user, safe='')}/files/{area}/preview", path, preview=True)

    @device.route("GET", "/files/upload/content", "file_list")
    async def uploaded_content(path: RelativePath, peer: PeerIdentity = Depends(require_session)):
        file_path(peer, "file_upload", path)
        return await _stream_file(upstream, f"/api/users/{quote(peer.bound_user, safe='')}/files/file_upload/download", path, preview=False)

    @device.route("GET", "/files/download/grant", "file_list")
    def lookup_grant(path: RelativePath, peer: PeerIdentity = Depends(require_session)):
        return {"grant_id": required_grant(peer, path, "/v1/files/download/grant")}

    @device.route("POST", "/files/{scope}/change", "file_upload")
    def change_file(scope: FileScope, path: RelativePath, change: FileChange, peer: PeerIdentity = Depends(require_session)):
        user = grants.peers.user_directory(peer.bound_user)
        if scope == "upload":
            _, result = _change_file(user / "file_upload", path, change)
            return result

        source = file_path(peer, "download", path)
        endpoint = "/v1/files/{scope}/change"
        grant_id = grants.find_for_file(peer, source, endpoint=endpoint)
        with grants.peers.connection(write=True) as db:
            row = db.execute(
                "SELECT * FROM artifact_grants WHERE grant_id=? AND revoked_at IS NULL AND file_path=?",
                (grant_id, str(source)),
            ).fetchone()
            if row is None:
                raise BridgeError(403, "artifact_not_granted")
            target, result = _change_file(user / "download", path, change)
            if change.action in {"copy", "rename"}:
                # Never re-enable old grants for a name that is now assigned to a different file.
                db.execute("UPDATE artifact_grants SET revoked_at=? WHERE file_path=? AND revoked_at IS NULL",
                           (now(), str(target)))
            if change.action == "copy":
                # The requester can read the source already. Only that device gets the new copy.
                db.execute(
                    "INSERT INTO artifact_grants(grant_id,peer_id,file_path,media_kind,size_bytes,created_at)"
                    " VALUES(?,?,?,?,?,?)",
                    (str(uuid4()), peer.peer_id, str(target), row["media_kind"], target.stat().st_size, now()),
                )
            else:
                # A previously authorized file remains the same file when renamed.
                # Access to an empty trash path must not reappear if its old name is reused.
                if change.action == "rename":
                    db.execute("UPDATE artifact_grants SET file_path=? WHERE file_path=? AND revoked_at IS NULL",
                               (str(target), str(source)))
                else:
                    db.execute("UPDATE artifact_grants SET revoked_at=? WHERE file_path=? AND revoked_at IS NULL",
                               (now(), str(source)))
        return result

    @device.route("GET", "/knowledge/{scope}/preview", "knowledge_ref")
    async def preview_knowledge(scope: KnowledgeScope, path: RelativePath, peer: PeerIdentity = Depends(require_session)):
        return await _stream_file(upstream, f"/api/users/{quote(peer.bound_user, safe='')}/knowledge/{scope}/preview", path, preview=True)

    @device.route("GET", "/knowledge/{scope}/download", "knowledge_ref")
    async def download_knowledge(scope: KnowledgeScope, path: RelativePath, peer: PeerIdentity = Depends(require_session)):
        return await _stream_file(upstream, f"/api/users/{quote(peer.bound_user, safe='')}/knowledge/{scope}/download", path, preview=False)

    @device.route("POST", "/knowledge/user/change", "file_upload")
    def change_knowledge(path: RelativePath, change: FileChange, peer: PeerIdentity = Depends(require_session)):
        _, result = _change_file(grants.peers.user_directory(peer.bound_user) / "knowledge", path, change)
        return result
