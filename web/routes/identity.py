"""用户、人格、子代理与外部消息路由。"""

from __future__ import annotations

import asyncio
from typing import Any

from fastapi import FastAPI, Request
from fastapi.responses import FileResponse, Response

from web.routes.files import _preview_response
from web.schemas import SoulBody
from web.service import WebRunService


def register_identity_routes(app: FastAPI, backend: WebRunService) -> None:
    @app.get("/api/users")
    async def users(request: Request) -> dict[str, Any]:
        profile = getattr(request.state, "member_profile", None)
        users = backend.users()
        return {"users": [u for u in users if u["name"] == profile] if profile else users}

    @app.get("/api/users/{user}/agents")
    async def agents(user: str) -> dict[str, Any]:
        return backend.agents(user)

    @app.delete("/api/users/{user}/agents/{agent}")
    async def delete_user_agent(user: str, agent: str) -> dict[str, Any]:
        return backend.delete_user_agent(user, agent)

    @app.get("/api/users/{user}/message/status")
    async def message_status(user: str) -> dict[str, Any]:
        return backend.message_status(user)

    @app.post("/api/users/{user}/message/modules/{module_name}/check")
    async def check_message_module(user: str, module_name: str) -> dict[str, Any]:
        return await asyncio.to_thread(backend.check_message_module, user, module_name)

    @app.get("/api/users/{user}/message/modules/{module_name}/files/download")
    async def message_file(user: str, module_name: str, path: str) -> FileResponse:
        target = await asyncio.to_thread(backend.message_module_file, user, module_name, path)
        return FileResponse(target, filename=target.name)

    @app.get("/api/users/{user}/message/modules/{module_name}/files/preview")
    async def message_file_preview(user: str, module_name: str, path: str) -> FileResponse:
        target, media_type, _ = await asyncio.to_thread(
            backend.message_module_file_preview, user, module_name, path
        )
        return _preview_response(target, media_type)

    @app.delete("/api/users/{user}/message/modules/{module_name}")
    async def delete_message_module(user: str, module_name: str) -> dict[str, Any]:
        return backend.delete_message_module(user, module_name)

    @app.get("/api/users/{user}/soul")
    async def user_soul(user: str) -> dict[str, Any]:
        return backend.user_soul(user)

    @app.put("/api/users/{user}/soul")
    async def update_user_soul(user: str, body: SoulBody) -> dict[str, Any]:
        return backend.update_user_soul(user, body.content)

    @app.get("/api/global-soul")
    async def global_soul() -> dict[str, Any]:
        return backend.global_soul()

    @app.put("/api/global-soul")
    async def update_global_soul(body: SoulBody) -> dict[str, Any]:
        return backend.update_global_soul(body.content)

    @app.get("/api/logo")
    async def logo() -> Response:
        target = backend.logo()
        if target is None:
            return Response(status_code=204)
        return FileResponse(target, media_type="image/jpeg")

