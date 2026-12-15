"""Member access is granted by matched route, never by a user-selected role."""
from __future__ import annotations

from fastapi import Request

from web.auth import WebAuthError


# New instance operations are owner-only until explicitly classified.
_MEMBER_AREAS = {
    "sessions", "history", "tasks", "memory", "files", "preferences",
    "avatar", "completion-sound", "failure-sound", "artifacts", "attachment-thumbnails",
}
_MEMBER_READS = {
    "overview", "provider/model-capabilities", "store/package-references", "background", "background/status",
    "store/package-bindings/{binding_id}/reference", "knowledge", "knowledge/{scope}/preview",
    "knowledge/{scope}/download", "knowledge/{scope}/document", "expand", "skills",
}
_BODY_USERS = {
    "/api/chat", "/api/runs/{run_id}/guidance", "/api/runs/{run_id}/guidance/handoff",
    "/api/runs/{run_id}/cancel",
}


def require_profile(request: Request, user: str | None) -> None:
    profile = getattr(request.state, "member_profile", None)
    if profile is not None and profile != user:
        raise WebAuthError("user_scope_denied", "只能访问已授权的用户档案", 403)


async def check_access(request: Request) -> None:
    if not getattr(request.state, "member_profile", None):
        return
    path = request.scope["route"].path
    if path in {"/api/users", "/api/version"} or path in _BODY_USERS or not path.startswith("/api/"):
        return
    if path in {"/api/runs/{run_id}", "/api/runs/{run_id}/events"}:
        require_profile(request, request.query_params.get("user"))
        return
    if path.startswith("/api/users/{user}/"):
        require_profile(request, request.path_params["user"])
        route = path.removeprefix("/api/users/{user}/")
        if route.startswith("workspace/") and request.query_params.get("source") == "web":
            return
        if route.partition("/")[0] in _MEMBER_AREAS:
            return
        if request.method == "GET" and route in _MEMBER_READS:
            return
    raise WebAuthError("owner_required", "此操作需要主人权限", 403)
