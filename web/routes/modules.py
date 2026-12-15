"""拓展、知识、技能与感知模块路由。"""

from __future__ import annotations

from web.api_contracts import KnowledgeResponse

import asyncio
from typing import Any
from urllib.parse import quote

from fastapi import FastAPI, File, Query, UploadFile
from fastapi.responses import FileResponse, Response

from web.constants import FILE_UPLOAD_MAX_BYTES
from web.routes.files import _preview_response
from web.schemas import (
    KnowledgeEntryBody,
    KnowledgeTransferBody,
    ModulePanelActionBody,
    ModulePanelValuesBody,
    SkillToggleBody,
    TextBody,
)
from web.service import SKILL_ARCHIVE_MAX_BYTES, WebRunService


def register_module_routes(app: FastAPI, backend: WebRunService) -> None:
    def invalidate_module_ui(user: str, kind: str, scope: str, module: str, *, all_users: bool = True) -> None:
        workspace = getattr(app.state, "module_workspaces", None)
        if workspace is not None:
            workspace.invalidate(user, kind, scope, module, all_users=all_users)

    @app.get("/api/users/{user}/expand")
    async def expands(user: str, include_files: bool = True) -> dict[str, Any]:
        return await asyncio.to_thread(backend.expands, user, include_files=include_files)

    @app.post("/api/users/{user}/expand/{scope}/{module_name}/refresh")
    async def refresh_expand_module(
        user: str,
        scope: str,
        module_name: str,
    ) -> dict[str, Any]:
        return await asyncio.to_thread(
            backend.refresh_expand_module,
            user,
            scope,
            module_name,
        )

    @app.get("/api/users/{user}/expand/{scope}/{module_name}/panel")
    async def expand_module_panel(
        user: str,
        scope: str,
        module_name: str,
    ) -> dict[str, Any]:
        return backend.expand_module_panel(user, scope, module_name)

    @app.put("/api/users/{user}/expand/{scope}/{module_name}/panel")
    async def put_expand_module_panel(
        user: str,
        scope: str,
        module_name: str,
        body: ModulePanelValuesBody,
    ) -> dict[str, Any]:
        return backend.put_expand_module_panel(
            user,
            scope,
            module_name,
            body.values,
            body.clear_secrets,
        )

    @app.post("/api/users/{user}/module-workspaces/expand/{scope}/{module_name}/panel/action")
    @app.post("/api/users/{user}/expand/{scope}/{module_name}/panel/action", deprecated=True)
    async def invoke_expand_panel_action(
        user: str,
        scope: str,
        module_name: str,
        body: ModulePanelActionBody,
        response: Response,
    ) -> dict[str, Any]:
        response.headers["Cache-Control"] = "no-store"
        return await asyncio.to_thread(
            backend.invoke_expand_panel_action,
            user,
            scope,
            module_name,
            body.command,
            body.params,
        )

    @app.patch("/api/users/{user}/expand/{scope}/{module_name}/enabled")
    async def set_expand_module_enabled(
        user: str,
        scope: str,
        module_name: str,
        body: SkillToggleBody,
    ) -> dict[str, Any]:
        result = backend.set_expand_module_enabled(
            user,
            scope,
            module_name,
            body.enabled,
        )
        invalidate_module_ui(user, "expand", scope, module_name, all_users=False)
        return result

    @app.delete("/api/users/{user}/expand/{scope}/{module_name}")
    async def delete_expand_module(
        user: str,
        scope: str,
        module_name: str,
    ) -> dict[str, Any]:
        result = backend.delete_expand_module(user, scope, module_name)
        invalidate_module_ui(user, "expand", scope, module_name)
        return result

    @app.get("/api/users/{user}/knowledge", response_model=KnowledgeResponse)
    async def knowledge(user: str) -> dict[str, Any]:
        return await asyncio.to_thread(backend.knowledge, user)

    @app.get("/api/users/{user}/knowledge/{scope}/preview")
    async def preview_knowledge_file(user: str, scope: str, path: str = Query(...)) -> FileResponse:
        target, media_type, _ = await asyncio.to_thread(backend.knowledge_file_preview, user, scope, path)
        return _preview_response(target, media_type)

    @app.get("/api/users/{user}/knowledge/{scope}/download")
    async def download_knowledge_file(user: str, scope: str, path: str = Query(...)) -> FileResponse:
        target = await asyncio.to_thread(backend.knowledge_file_download, user, scope, path)
        return FileResponse(target, filename=target.name)

    @app.post("/api/users/{user}/knowledge/{scope}/upload")
    async def upload_knowledge_file(user: str, scope: str, file: UploadFile = File(...),
                                    path: str = Query(...)) -> dict[str, Any]:
        try:
            data = await file.read(FILE_UPLOAD_MAX_BYTES + 1)
        finally:
            await file.close()
        return await asyncio.to_thread(backend.save_knowledge_file, user, scope, path, data)

    @app.get("/api/users/{user}/knowledge/{scope}/document")
    async def knowledge_document(
        user: str,
        scope: str,
        path: str = Query(...),
    ) -> dict[str, Any]:
        return backend.knowledge_document(user, scope, path)

    @app.put("/api/users/{user}/knowledge/{scope}/document")
    async def update_knowledge_document(
        user: str,
        scope: str,
        body: TextBody,
        path: str = Query(...),
    ) -> dict[str, Any]:
        return backend.put_knowledge_document(user, scope, path, body.content)

    @app.post("/api/users/{user}/knowledge/{scope}/entry")
    async def create_knowledge_entry(user: str, scope: str, body: KnowledgeEntryBody,
                                     path: str = Query(...)) -> dict[str, Any]:
        return await asyncio.to_thread(backend.create_knowledge_entry, user, scope, path, body.kind)

    @app.patch("/api/users/{user}/knowledge/{scope}/entry")
    async def transfer_knowledge_entry(user: str, scope: str, body: KnowledgeTransferBody,
                                       path: str = Query(...)) -> dict[str, Any]:
        return await asyncio.to_thread(backend.transfer_knowledge_entry, user, scope, path,
                                      action=body.action, target_scope=body.target_scope,
                                      target_path=body.target_path, auto_rename=body.auto_rename)

    @app.delete("/api/users/{user}/knowledge/{scope}/entry")
    async def delete_knowledge_entry(user: str, scope: str, path: str = Query(...)) -> dict[str, Any]:
        return await asyncio.to_thread(backend.delete_knowledge_entry, user, scope, path)

    @app.delete("/api/users/{user}/knowledge/{scope}/document")
    async def delete_knowledge_document(
        user: str,
        scope: str,
        path: str = Query(...),
    ) -> dict[str, Any]:
        return backend.delete_knowledge_document(user, scope, path)

    @app.patch("/api/users/{user}/knowledge/{scope}/document")
    async def move_knowledge_document(
        user: str,
        scope: str,
        path: str = Query(...),
        new_path: str = Query(...),
    ) -> dict[str, Any]:
        return backend.move_knowledge_document(user, scope, path, new_path)

    @app.get("/api/users/{user}/skills")
    async def skills(user: str) -> dict[str, Any]:
        return await asyncio.to_thread(backend.skills, user)

    @app.post("/api/users/{user}/skills/user-created/upload")
    async def upload_user_skills(
        user: str,
        file: UploadFile = File(...),
    ) -> dict[str, Any]:
        filename = file.filename or ""
        try:
            data = await file.read(SKILL_ARCHIVE_MAX_BYTES + 1)
        finally:
            await file.close()
        return await asyncio.to_thread(
            backend.upload_user_skills,
            user,
            filename,
            data,
        )

    @app.get("/api/users/{user}/skills/{category}/document")
    async def skill_document(
        user: str,
        category: str,
        name: str = Query(...),
    ) -> dict[str, Any]:
        return backend.skill_document(user, category, name)

    @app.put("/api/users/{user}/skills/{category}/document")
    async def update_skill_document(
        user: str,
        category: str,
        body: TextBody,
        name: str = Query(...),
    ) -> dict[str, Any]:
        return backend.put_skill_document(user, category, name, body.content)

    @app.delete("/api/users/{user}/skills/{category}")
    async def delete_skill(
        user: str,
        category: str,
        name: str = Query(...),
    ) -> dict[str, Any]:
        return backend.delete_skill(user, category, name)

    @app.patch("/api/users/{user}/skills/{category}/enabled")
    async def set_skill_enabled(
        user: str,
        category: str,
        body: SkillToggleBody,
        name: str = Query(...),
    ) -> dict[str, Any]:
        return backend.set_skill_enabled(user, category, name, body.enabled)

    @app.get("/api/users/{user}/skills/{category}/download")
    async def download_skill(
        user: str,
        category: str,
        name: str = Query(...),
    ) -> Response:
        filename, data = backend.skill_archive(user, category, name)
        return Response(
            content=data,
            media_type="application/zip",
            headers={
                "Content-Disposition": f"attachment; filename*=UTF-8''{quote(filename)}"
            },
        )

    @app.get("/api/users/{user}/sense")
    async def sense(user: str) -> dict[str, Any]:
        return backend.sense(user)

    @app.post("/api/users/{user}/sense/{module_name}/refresh")
    async def refresh_sense_module(user: str, module_name: str) -> dict[str, Any]:
        return await asyncio.to_thread(backend.refresh_sense_module, user, module_name)

    @app.get("/api/users/{user}/sense/{module_name}/panel")
    async def sense_module_panel(user: str, module_name: str) -> dict[str, Any]:
        return backend.sense_module_panel(user, module_name)

    @app.put("/api/users/{user}/sense/{module_name}/panel")
    async def put_sense_module_panel(
        user: str,
        module_name: str,
        body: ModulePanelValuesBody,
    ) -> dict[str, Any]:
        return backend.put_sense_module_panel(
            user,
            module_name,
            body.values,
            body.clear_secrets,
        )

    @app.patch("/api/users/{user}/sense/{module_name}/enabled")
    async def set_sense_module_enabled(
        user: str,
        module_name: str,
        body: SkillToggleBody,
    ) -> dict[str, Any]:
        result = backend.set_sense_module_enabled(user, module_name, body.enabled)
        invalidate_module_ui(user, "sense", "global", module_name, all_users=False)
        return result

    @app.delete("/api/users/{user}/sense/{module_name}")
    async def delete_sense_module(user: str, module_name: str) -> dict[str, Any]:
        result = backend.delete_sense_module(user, module_name)
        invalidate_module_ui(user, "sense", "global", module_name)
        return result
