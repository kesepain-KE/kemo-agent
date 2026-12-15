"""配置、版本、Prompt 与记忆管理路由。"""

from __future__ import annotations

from web.api_contracts import MemoryResponse, MemorySourcesResponse

import asyncio
from typing import Any

from fastapi import FastAPI, Query
from fastapi.responses import Response

from run.memory import memory_storage_status
from web.auth import WebAuthConfig
from web.schemas import MemoryComparisonBody, MemoryReplacementBody, MemoryWriteBody, PreferencesBody, TextBody
from web.service import WebRunService


def register_setting_routes(
    app: FastAPI,
    backend: WebRunService,
    configured_auth: WebAuthConfig,
) -> None:
    @app.get("/api/users/{user}/settings")
    async def settings(user: str, include_storage_status: bool = Query(False)) -> dict[str, Any]:
        value = backend.settings(user)
        if include_storage_status:
            value["memory_storage"] = await asyncio.to_thread(memory_storage_status, backend.root, value["user"])
        return {**value, "authentication": configured_auth.public_summary()}

    @app.get("/api/version")
    async def version_info() -> dict[str, Any]:
        return backend.version_info()

    @app.get("/api/version/check")
    async def version_check(refresh: bool = Query(False)) -> dict[str, Any]:
        return await asyncio.to_thread(backend.version_check, refresh=refresh)

    @app.get("/api/users/{user}/prompt/sections")
    async def prompt_sections(user: str) -> dict[str, Any]:
        return backend.prompt_sections(user)

    @app.get("/api/users/{user}/memory/summary", response_model=MemoryResponse)
    async def memory_summary(user: str) -> dict[str, Any]:
        return backend.memory_summary(user)

    @app.get("/api/users/{user}/memory/sources", response_model=MemorySourcesResponse)
    async def memory_sources(
        user: str,
        response: Response,
        memory_ref: str = Query("", max_length=180),
        tier: str = Query("", max_length=32),
        filename: str = Query("", max_length=180),
        archive_id: str = Query("", max_length=4096),
        limit: int = Query(20, ge=1, le=50),
        offset: int = Query(0, ge=0, le=1_000_000),
    ) -> dict[str, Any]:
        response.headers["Cache-Control"] = "private, no-store"
        return await asyncio.to_thread(backend.memory_sources, user, memory_ref=memory_ref, tier=tier,
                                       filename=filename, archive_id=archive_id, limit=limit, offset=offset)

    @app.get("/api/users/{user}/memory/replacements/preview")
    async def memory_replacement_preview(
        user: str,
        response: Response,
        older_ref: str = Query(..., min_length=1, max_length=180),
        newer_ref: str = Query(..., min_length=1, max_length=180),
    ) -> dict[str, Any]:
        response.headers["Cache-Control"] = "private, no-store"
        return await asyncio.to_thread(backend.memory_replacement_preview, user, older_ref, newer_ref)

    @app.post("/api/users/{user}/memory/replacements")
    async def record_memory_replacement(user: str, body: MemoryReplacementBody) -> dict[str, Any]:
        return await asyncio.to_thread(backend.record_memory_replacement, user,
                                       **body.model_dump(exclude={"confirmed"}))

    @app.get("/api/users/{user}/memory/duplicates")
    async def memory_duplicate_report(user: str, response: Response) -> dict[str, Any]:
        response.headers["Cache-Control"] = "private, no-store"
        return await asyncio.to_thread(backend.memory_duplicate_report, user)

    @app.post("/api/users/{user}/memory/duplicates/scan")
    async def scan_memory_duplicates(user: str) -> dict[str, Any]:
        return await asyncio.to_thread(backend.memory_duplicate_report, user, scan=True)

    @app.post("/api/users/{user}/memory/duplicates/merge")
    async def merge_memory_duplicate(user: str, body: MemoryComparisonBody) -> dict[str, Any]:
        return await asyncio.to_thread(backend.merge_memory_duplicate, user, body.older_ref,
                                       body.newer_ref, body.snapshot)

    @app.get("/api/users/{user}/memory/item")
    async def memory_item(
        user: str,
        tier: str = Query(...),
        filename: str = Query(...),
    ) -> dict[str, Any]:
        return backend.memory_item(user, tier, filename)

    @app.put("/api/users/{user}/memory/item")
    async def update_memory(
        user: str,
        body: MemoryWriteBody,
        filename: str = Query(...),
    ) -> dict[str, Any]:
        return backend.put_memory(user, filename, body.content, body.tier)

    @app.delete("/api/users/{user}/memory/item")
    async def delete_memory(
        user: str,
        tier: str = Query(...),
        filename: str = Query(...),
    ) -> dict[str, Any]:
        return backend.delete_memory(user, tier, filename)

    @app.get("/api/users/{user}/memory/important")
    async def important_memory(user: str) -> dict[str, Any]:
        return backend.important_memory(user)

    @app.put("/api/users/{user}/memory/important")
    async def update_important_memory(user: str, body: TextBody) -> dict[str, Any]:
        return backend.update_important_memory(user, body.content)

    @app.get("/api/users/{user}/config/full")
    async def full_config(user: str) -> dict[str, Any]:
        return backend.user_config(user)

    @app.patch("/api/users/{user}/config")
    async def patch_user_config(user: str, body: dict[str, Any]) -> dict[str, Any]:
        # Background uploads share the config lock; never wait for media I/O on
        # the event loop while another request is validating or replacing it.
        return await asyncio.to_thread(backend.patch_user_config, user, body.get("changes", body))

    @app.get("/api/users/{user}/provider/models")
    async def kemo_provider_models(
        user: str,
        response: Response,
        refresh: bool = Query(False),
    ) -> dict[str, Any]:
        response.headers["Cache-Control"] = "no-store"
        return await asyncio.to_thread(
            backend.kemo_provider_models,
            user,
            refresh=refresh,
        )

    @app.get("/api/users/{user}/provider/chat-models")
    async def chat_provider_models(user: str, response: Response) -> dict[str, Any]:
        response.headers["Cache-Control"] = "no-store"
        return await asyncio.to_thread(backend.chat_provider_models, user)

    @app.get("/api/users/{user}/provider/model-capabilities")
    async def kemo_provider_model_capabilities(
        user: str,
        response: Response,
        model: str = Query(...),
        refresh: bool = Query(False),
    ) -> dict[str, Any]:
        response.headers["Cache-Control"] = "no-store"
        return await asyncio.to_thread(
            backend.kemo_provider_model_capabilities,
            user,
            model,
            refresh=refresh,
        )

    @app.get("/api/global-config")
    async def global_config() -> dict[str, Any]:
        return backend.global_config()

    @app.patch("/api/global-config")
    async def patch_global_config(body: dict[str, Any]) -> dict[str, Any]:
        return backend.patch_global_config(body.get("changes", body))

    @app.get("/api/users/{user}/preferences")
    async def preferences(user: str) -> dict[str, Any]:
        return backend.preferences(user)

    @app.patch("/api/users/{user}/preferences")
    async def patch_preferences(
        user: str,
        body: PreferencesBody,
    ) -> dict[str, Any]:
        return backend.patch_preferences(user, body.model_dump(exclude_none=True))
