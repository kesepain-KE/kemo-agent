"""Authenticated Web-only capability market endpoints."""

from __future__ import annotations

from fastapi import APIRouter, Depends, FastAPI, HTTPException, Query, Request, Response
from fastapi.routing import APIRoute
from starlette.datastructures import UploadFile
from fastapi.responses import JSONResponse
from pydantic import Field
from starlette.concurrency import run_in_threadpool
from starlette.types import Message

from store.runtime import backups, deployment, references
from store.runtime.contracts import ConfirmInput, Model, Scope, SourceInput, StoreError
from store.runtime.packages import ZIP_MAX
from store.runtime.service import Market

_HEADERS = {"Cache-Control": "private, no-store", "X-Content-Type-Options": "nosniff"}


class PackagePreview(Model):
    version: str = Field(min_length=1, max_length=64)
    install_scope: Scope
    binding_scope: Scope = "user"


class Favorite(Model):
    source_id: str = Field(max_length=64)
    package_id: str = Field(max_length=64)


class SetupRequest(Model):
    attempt: int = Field(ge=0)
    reconciled: bool = False
    authorize_setup: bool


class Settings(Model):
    enhanced_installer_enabled: bool | None = None
    agent_name: str = Field(min_length=1, max_length=64)


class Restore(Model):
    preview_id: str = Field(min_length=1, max_length=64)


class MaterializeInput(ConfirmInput):
    preview_id: str = Field(default="", max_length=64)


class MarketRoute(APIRoute):
    """Reject oversized bodies even when there is no Content-Length header."""

    def get_route_handler(self):
        handler = super().get_route_handler()

        async def bounded(request: Request):
            upload = request.url.path.endswith(("/packages/local/preview", "/backup/preview"))
            limit = ZIP_MAX + 32768 if upload else 2 * 1024 * 1024
            oversized = HTTPException(413, "market_body_too_large")
            total = 0

            async def receive() -> Message:
                nonlocal total
                message = await request.receive()
                total += len(message.get("body", b""))
                if total > limit:
                    raise oversized
                return message

            try:
                size = request.headers.get("content-length", "")
                if size.isdecimal() and int(size) > limit:
                    raise oversized
                return await handler(Request(request.scope, receive=receive))
            except HTTPException as exc:
                if exc is not oversized:
                    raise
                raise StoreError("package_too_large" if upload else "invalid_request",
                                 "市场请求内容超过大小限制", 413) from None

        return bounded


async def _archive(request: Request):
    async with request.form(max_files=1, max_fields=0) as form:
        file = form.get("file")
        if not isinstance(file, UploadFile):
            raise StoreError("invalid_request", "请上传一个 ZIP 文件")
        data = await file.read(ZIP_MAX + 1)
        if len(data) > ZIP_MAX:
            raise StoreError("package_too_large", "ZIP 超过 16 MiB", 413)
        return data


def register_store_routes(app: FastAPI, backend, market: Market):
    @app.exception_handler(StoreError)
    async def market_error(_request, exc: StoreError):
        return JSONResponse(status_code=exc.status, headers=_HEADERS, content={"error": {
            "code": exc.code, "message": str(exc), "status": exc.status, "effects": exc.effects,
        }})

    def owner(user: str, response: Response):
        response.headers.update(_HEADERS)
        return backend.require_user(user)

    router = APIRouter(prefix="/api/users/{user}/store", route_class=MarketRoute)
    owned = Depends(owner)
    catalog, queue = market.catalog, market.queue

    @router.get("/catalog")
    def list_catalog(user: str = owned, q: str = Query("", max_length=256), kinds: str = Query("", max_length=256),
                     sort: str = "relevance", source: str = "", compatible: bool = False,
                     page: int = Query(1, ge=1, le=8000), page_size: int = Query(18, ge=1, le=50),
                     tags: list[str] = Query(default=[])):
        return catalog.catalog(user, q=q, kinds=kinds, sort=sort, source=source, only_compatible=compatible,
                               page=page, page_size=page_size, tags=tags)

    @router.post("/packages/local/preview")
    async def local_preview(request: Request, binding_scope: Scope = "user", user: str = owned):
        return await run_in_threadpool(market.preview_local, user, await _archive(request), binding_scope)

    @router.get("/packages/{source_id}/{package_id}")
    def package(source_id: str, package_id: str, user: str = owned):
        return catalog.details(user, source_id, package_id)

    @router.get("/packages/{source_id}/{package_id}/method")
    def preview_method(source_id: str, package_id: str, version: str = Query(min_length=1, max_length=64), user: str = owned):
        return market.preview_method(user, source_id, package_id, version)

    @router.post("/packages/{source_id}/{package_id}/preview")
    def preview_package(source_id: str, package_id: str, body: PackagePreview, user: str = owned):
        return market.preview_package(user, source_id, package_id, body.version, body.install_scope, body.binding_scope)

    @router.post("/package-bindings/{binding_id}/materialize/preview")
    def materialization_preview(binding_id: str, user: str = owned):
        return market.preview_materialization(user, binding_id)

    @router.post("/package-bindings/{binding_id}/materialize")
    def materialize(binding_id: str, body: MaterializeInput, user: str = owned):
        if not body.preview_id:
            raise StoreError("materialization_preview_required", "请先预览并确认初始化，不复用其他档案的答案", 409)
        return queue.confirm(user, body, materialize_binding=binding_id)

    @router.get("/package-references")
    def package_references(user: str = owned):
        return references.listing(market, user)

    @router.get("/package-bindings/{binding_id}/reference")
    def package_reference(binding_id: str, user: str = owned):
        return references.detail(market, user, binding_id)

    @router.get("/sources")
    def list_sources(user: str = owned):
        return catalog.sources(user)

    @router.post("/sources")
    def add_source(body: SourceInput, user: str = owned):
        return catalog.save_source(user, body)

    @router.patch("/sources/{source_id}")
    def edit_source(source_id: str, body: SourceInput, user: str = owned):
        return catalog.save_source(user, body, source_id)

    @router.delete("/sources/{source_id}")
    def remove_source(source_id: str, user: str = owned):
        return catalog.remove_source(user, source_id)

    @router.post("/sources/refresh-due")
    def refresh_due_sources(user: str = owned):
        return catalog.refresh_sources(user, force=False)

    @router.post("/sources/refresh")
    def refresh_sources(user: str = owned):
        return catalog.refresh_sources(user, force=True)

    @router.post("/sources/{source_id}/refresh")
    def refresh_source(source_id: str, user: str = owned):
        result = catalog.refresh(user, source_id, report=True)
        if result["outcome"] == "changed":
            if "source" not in result:
                raise StoreError("source_not_found", "索引源不存在", 404)
            raise StoreError("source_conflict", "索引源在刷新期间已改变", 409)
        if result["outcome"] == "skipped":
            raise StoreError("source_unavailable", "请先启用索引源", 409)
        if result["outcome"] in {"busy", "in_progress"}:
            raise StoreError("refresh_in_progress", "索引源正在刷新，请稍后再试", 409)
        return {"ok": True, **result}

    @router.get("/favorites")
    def list_favorites(user: str = owned):
        return catalog.favorites(user)

    @router.post("/favorites")
    def add_favorite(body: Favorite, user: str = owned):
        return catalog.favorite(user, body.source_id, body.package_id, True)

    @router.delete("/favorites/{source_id}/{package_id}")
    def remove_favorite(source_id: str, package_id: str, user: str = owned):
        return catalog.favorite(user, source_id, package_id, False)

    @router.get("/installations")
    def installations(user: str = owned):
        return market.installations(user)

    @router.post("/installations/{binding_id}/preview-{action}")
    def binding_preview(binding_id: str, action: str, user: str = owned):
        if action not in {"update", "uninstall", "repair"}:
            raise StoreError("invalid_request", "不支持此维护动作")
        return market.preview_binding(user, binding_id, action)

    @router.post("/tasks")
    def confirm(body: ConfirmInput, user: str = owned):
        return queue.confirm(user, body)

    @router.get("/tasks")
    def tasks(user: str = owned):
        return queue.public(user)

    @router.delete("/tasks/succeeded")
    def clear_successful_tasks(user: str = owned):
        return queue.clear_successful_records(user)

    @router.get("/tasks/{task_id}")
    def task(task_id: str, user: str = owned):
        return queue.public(user, task_id)

    @router.delete("/tasks/{task_id}")
    def clear_task(task_id: str, user: str = owned):
        return queue.clear_record(user, task_id)

    @router.post("/tasks/{task_id}/cancel")
    def cancel(task_id: str, user: str = owned):
        return queue.cancel(user, task_id)

    @router.post("/tasks/{task_id}/continue-setup")
    def continue_setup(task_id: str, body: SetupRequest, user: str = owned):
        if not body.authorize_setup:
            raise StoreError("setup_consent_required", "需要确认本次部署", 409)
        return deployment.continue_setup(queue, user, task_id, body.attempt, body.reconciled)

    @router.post("/tasks/{task_id}/retry")
    def retry(task_id: str, user: str = owned):
        return queue.retry(user, task_id)

    @router.post("/tasks/{task_id}/preview-retry")
    def preview_retry(task_id: str, user: str = owned):
        return market.preview_retry(user, task_id)

    @router.get("/settings")
    def settings(user: str = owned):
        return queue.settings(user)

    @router.put("/settings")
    def save_settings(body: Settings, user: str = owned):
        return queue.save_settings(user, body.agent_name, body.enhanced_installer_enabled)

    @router.get("/stats")
    def stats(user: str = owned):
        return queue.stats(user)

    @router.get("/diagnostics")
    def diagnostics(user: str = owned):
        return market.diagnostics(user)

    @router.post("/backup/export")
    def backup_export(user: str = owned):
        return backups.export(market, user)

    @router.post("/backup/preview")
    async def backup_preview(request: Request, user: str = owned):
        return await run_in_threadpool(backups.preview, market, user, await _archive(request))

    @router.post("/backup/import")
    def backup_import(body: Restore, user: str = owned):
        return backups.restore(market, user, body.preview_id)

    app.include_router(router)
