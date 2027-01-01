from __future__ import annotations

import asyncio
import json
import logging
from contextlib import asynccontextmanager, suppress
from pathlib import Path
from typing import Any, Literal

from fastapi import Depends, FastAPI, Header, HTTPException, Request, Response, status
from fastapi.middleware.gzip import GZipMiddleware
from fastapi.exceptions import RequestValidationError
from fastapi.responses import FileResponse, JSONResponse, StreamingResponse
from pydantic import BaseModel, Field

from .mobile_sync import (
    MAX_PRACTICE_PHOTO_BYTES,
    AuthenticationError,
    MobileSyncStore,
    PROTOCOL_VERSION,
    SCHEMA_VERSION,
    ValidationError,
    is_private_client,
)
from .branding import branding_payload, configured_logo_path
from .config import load_config
from . import kitchen
from .indexing_service import RecipeIndexSupervisor
from .household import Household, load_household, save_household
from .access_control import AccessControl, create_access_router


class PairRequest(BaseModel):
    schema_version: int = SCHEMA_VERSION
    pairing_token: str
    device_name: str = Field(min_length=1, max_length=80)
    device_id: str | None = None


class JoinRequest(BaseModel):
    schema_version: int = SCHEMA_VERSION
    device_name: str = Field(min_length=1, max_length=80)
    device_id: str | None = None


class MenuPage(BaseModel):
    revision: int | None = Field(default=None, ge=0)
    section: str | None = None
    after: str | None = Field(default=None, max_length=128)


class DetailRequest(BaseModel):
    ids: list[str] = Field(min_length=1, max_length=40)


class ScreeningRequest(BaseModel):
    avoid: str = Field(min_length=1, max_length=7600)


class SyncRequest(BaseModel):
    schema_version: int = SCHEMA_VERSION
    cursor: int = Field(default=0, ge=0)
    operations: list[dict[str, Any]] = Field(default_factory=list, max_length=100)
    capabilities: list[str] | None = None
    menu_page: MenuPage | None = None
    restore_epoch: str | None = Field(default=None, max_length=64)
    prefer_summaries: bool = False


def create_app(
    project_root: str | Path | None = None,
    *,
    out_dir: str | Path | None = None,
    database_path: str | Path | None = None,
    static_dir: str | Path | None = None,
    start_background_indexer: bool = True,
) -> FastAPI:
    store = MobileSyncStore(project_root, out_dir=out_dir, database_path=database_path)
    access = AccessControl(store.project_root)

    indexer = RecipeIndexSupervisor(store, progress_logger=logging.getLogger("uvicorn.error"))

    @asynccontextmanager
    async def lifespan(_: FastAPI):
        from .storage_maintenance import daily_maintenance
        from .automation import run_scheduler
        scheduler = asyncio.create_task(run_scheduler(store)) if start_background_indexer else None
        maintenance = asyncio.create_task(daily_maintenance(store)) if start_background_indexer else None
        # Serve the persisted menu while the worker checks for offline edits.
        # The indexer records failures and retries without blocking HTTP startup.
        task = asyncio.create_task(indexer.run_forever()) if start_background_indexer else None
        if task is None:
            await indexer.run_once()
        try:
            yield
        finally:
            if scheduler:
                scheduler.cancel()
                with suppress(asyncio.CancelledError):
                    await scheduler
            if maintenance:
                maintenance.cancel()
                with suppress(asyncio.CancelledError):
                    await maintenance
            if task:
                task.cancel()
                with suppress(asyncio.CancelledError):
                    await task

    app = FastAPI(title="Chef Zhai Family Kitchen API", version=str(PROTOCOL_VERSION), lifespan=lifespan)
    app.add_middleware(GZipMiddleware, minimum_size=1000)
    app.state.store = store
    app.state.indexer = indexer
    app.state.access_control = access
    app.include_router(create_access_router(access))

    @app.exception_handler(RequestValidationError)
    async def validation_error(request: Request, exc: RequestValidationError):
        # Pydantic's default error payload includes rejected input. Passwords
        # and setup tokens must never be echoed to a client or a proxy log.
        return JSONResponse(status_code=422, content={"detail": [
            {"loc": list(error["loc"]), "msg": error["msg"], "type": error["type"]}
            for error in exc.errors()
        ]})

    @app.middleware("http")
    async def private_network_only(request: Request, call_next):
        client_host = request.client.host if request.client else "127.0.0.1"
        if not is_private_client(client_host):
            return Response(status_code=status.HTTP_403_FORBIDDEN, content="Private network access only")
        try:
            if request.url.path.startswith("/api/v1/") and request.url.path not in {
                "/api/v1/health", "/api/v1/branding", "/api/v1/branding/logo",
            }:
                access.require_ordering(request)
                origin = request.headers.get("origin")
                if (request.headers.get("sec-fetch-site") == "cross-site"
                        or (origin and origin != str(request.base_url).rstrip("/"))):
                    raise HTTPException(403, "请从当前服务器页面访问点餐接口")
            if request.url.path in {"/docs", "/redoc", "/openapi.json", "/docs/oauth2-redirect"}:
                access.require_admin(request)
        except HTTPException as exc:
            return JSONResponse(status_code=exc.status_code, content={"detail": exc.detail},
                                headers={"Cache-Control": "no-store", "X-Kitchen-Access": "denied", **(exc.headers or {})})
        response = await call_next(request)
        if request.url.path.startswith("/api/"):
            response.headers["Cache-Control"] = "no-store"
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["Referrer-Policy"] = "same-origin"
        return response

    def authenticated_device(authorization: str | None = Header(default=None)) -> dict[str, Any]:
        if not authorization or not authorization.startswith("Bearer "):
            raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Device token required")
        try:
            return store.authenticate(authorization.removeprefix("Bearer ").strip())
        except AuthenticationError as exc:
            raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail=str(exc)) from exc

    def profile(request: Request, device: dict[str, Any] = Depends(authenticated_device)):
        return kitchen.OWNER if access.status(request)["admin_authenticated"] else "device:" + device["id"]

    @app.get("/api/v1/kitchen")
    def kitchen_state(since: str = "", actor: str = Depends(profile)):
        return JSONResponse(kitchen.library_state(store, actor, since))

    @app.put("/api/v1/kitchen/{recipe_id}")
    def set_preference(recipe_id: str, body: kitchen.Preference, actor: str = Depends(profile)):
        return kitchen.write_preference(store, actor, recipe_id, body)

    @app.get("/api/v1/health")
    def health(request: Request) -> dict[str, Any]:
        result = {
            "schema_version": SCHEMA_VERSION,
            "protocol_version": PROTOCOL_VERSION,
        }
        if access.ordering_access_allowed(request):
            result.update(server_id=store.server_id, revision=store.current_revision(),
                          self_join_enabled=store.self_join_enabled(), indexing=indexer.snapshot())
        return result

    @app.get("/api/v1/index-status")
    def index_status(device: dict[str, Any] = Depends(authenticated_device)) -> dict[str, Any]:
        del device
        return indexer.snapshot()

    @app.get("/api/v1/branding")
    def branding() -> dict[str, Any]:
        return branding_payload(load_config(store.project_root), store.project_root, logo_url="/api/v1/branding/logo")

    @app.get("/api/v1/branding/logo")
    def branding_logo():
        path = configured_logo_path(load_config(store.project_root), store.project_root)
        if path is None:
            raise HTTPException(status_code=404, detail="Logo not configured")
        return FileResponse(path, media_type="image/png", filename=path.name)

    @app.post("/api/v1/join")
    def join(payload: JoinRequest) -> dict[str, Any]:
        if payload.schema_version != SCHEMA_VERSION:
            raise HTTPException(status_code=400, detail="Unsupported schema_version")
        try:
            return store.join_device(payload.device_name, payload.device_id)
        except AuthenticationError as exc:
            raise HTTPException(status_code=403, detail=str(exc)) from exc
        except ValidationError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc

    @app.post("/api/v1/pair")
    def pair(payload: PairRequest) -> dict[str, Any]:
        if payload.schema_version != SCHEMA_VERSION:
            raise HTTPException(status_code=400, detail="Unsupported schema_version")
        try:
            paired = store.pair_device(payload.pairing_token, payload.device_name, payload.device_id)
            return {**paired, "device_name": payload.device_name.strip()}
        except (AuthenticationError, ValidationError) as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.post("/api/v1/sync")
    def sync(payload: SyncRequest, device: dict[str, Any] = Depends(authenticated_device)) -> JSONResponse:
        if payload.schema_version != SCHEMA_VERSION:
            raise HTTPException(status_code=400, detail="Unsupported schema_version")
        try:
            # Sync payloads already consist solely of stored JSON values. Skip
            # FastAPI's second recursive conversion over every recipe and step.
            page = payload.menu_page.model_dump(exclude_none=True) if payload.menu_page is not None else None
            if page and set(page) != {'revision', 'after', 'section'}:
                raise ValidationError('菜单分页参数不完整')
            return JSONResponse(store.sync(device['id'], payload.cursor, payload.operations, payload.capabilities,
                                           menu_page=page, restore_epoch=payload.restore_epoch,
                                           prefer_summaries=payload.prefer_summaries))
        except ValidationError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc

    @app.post('/api/v1/recipes/details')
    def recipe_details(payload: DetailRequest, device: dict[str, Any] = Depends(authenticated_device)) -> JSONResponse:
        return JSONResponse({'items': store.recipe_details(payload.ids)})

    @app.post('/api/v1/recipes/screen')
    def screen(payload: ScreeningRequest, device: dict[str, Any] = Depends(authenticated_device)):
        import re
        from .catalog import normalize
        avoid = set(re.split(r'[、，,；;\s]+', normalize(payload.avoid))) - {''}
        if not avoid or len(avoid) > 128:
            raise HTTPException(422, '请填写 1 至 128 个忌口词')
        with store._connect() as connection:
            rows = connection.execute('''SELECT card.id,recipe.revision,card.search_text FROM admin_recipe_cards card
                JOIN recipes recipe ON recipe.id=card.id WHERE card.hidden=0 AND recipe.published=1
                AND recipe.deleted_at IS NULL AND card.search_text IS NOT NULL AND card.source_hash=recipe.content_hash''')
            return JSONResponse({'items': [[row[0], row[1]] for row in rows if not any(term in row[2] for term in avoid)]})

    @app.get("/api/v1/events")
    async def events(
        request: Request,
        device: dict[str, Any] = Depends(authenticated_device),
    ) -> StreamingResponse:
        async def stream():
            last_revision = -1
            heartbeat = 0
            while not await request.is_disconnected():
                if not await asyncio.to_thread(access.ordering_access_allowed, request):
                    yield "event: access-denied\ndata: {}\n\n"
                    break
                revision = await asyncio.to_thread(store.current_revision)
                if revision != last_revision:
                    yield f"event: revision\ndata: {json.dumps({'revision': revision})}\n\n"
                    last_revision = revision
                    heartbeat = 0
                elif heartbeat >= 15:
                    yield ": keep-alive\n\n"
                    heartbeat = 0
                await asyncio.sleep(1)
                heartbeat += 1

        return StreamingResponse(
            stream(),
            media_type="text/event-stream",
            headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
        )

    @app.get("/api/v1/meal-history")
    def meal_history(
        limit: int = 20,
        device: dict[str, Any] = Depends(authenticated_device),
    ) -> dict[str, Any]:
        del device
        return {"meals": store.list_meal_history(limit)}

    @app.get('/api/v1/household', dependencies=[Depends(authenticated_device)])
    def household() -> Household:
        return load_household(store.project_root)

    @app.put('/api/v1/household', dependencies=[Depends(authenticated_device)])
    def update_household(payload: Household) -> Household:
        saved = save_household(store.project_root, payload)
        if saved is None:
            raise HTTPException(409, '其他设备已更新家庭计划，请重新载入后核对')
        return saved

    @app.put("/api/v1/assets/{digest}")
    async def upload_asset(
        digest: str,
        request: Request,
        device: dict[str, Any] = Depends(authenticated_device),
    ) -> dict[str, Any]:
        del device
        length = request.headers.get("content-length")
        if length:
            try:
                declared_length = int(length)
            except ValueError as exc:
                raise HTTPException(status_code=400, detail="Invalid Content-Length") from exc
            if declared_length > MAX_PRACTICE_PHOTO_BYTES:
                raise HTTPException(status_code=413, detail="Practice photo exceeds 5 MiB")
        content = bytearray()
        async for chunk in request.stream():
            content.extend(chunk)
            if len(content) > MAX_PRACTICE_PHOTO_BYTES:
                raise HTTPException(status_code=413, detail="Practice photo exceeds 5 MiB")
        try:
            return store.store_asset(digest, bytes(content), request.headers.get("content-type", ""))
        except ValidationError as exc:
            raise HTTPException(status_code=413 if "5 MiB" in str(exc) else 422, detail=str(exc)) from exc

    @app.get("/api/v1/assets/{digest}")
    def download_asset(digest: str, device: dict[str, Any] = Depends(authenticated_device),
                       size: Literal['320', '800'] | None = None):
        del device
        found = store.asset_path(digest)
        if not found:
            raise HTTPException(status_code=404, detail="Asset not found")
        path, mime_type = found
        if size:
            from .image_variants import variant
            try:
                return Response(variant(store.project_root, path, digest, int(size)), media_type='image/webp',
                                headers={'Cache-Control': 'private, max-age=86400'})
            except (OSError, ValueError) as error:
                raise HTTPException(404, '图片不可用') from error
        return FileResponse(path, media_type=mime_type, filename=path.name)

    from .admin_api import create_admin_router
    app.include_router(create_admin_router(store, indexer))

    built_web = Path(static_dir).resolve() if static_dir else Path(__file__).resolve().parents[1] / "web" / "dist"
    index_file = built_web / "index.html"
    if index_file.is_file():
        @app.get("/{path:path}", include_in_schema=False)
        def static_app(path: str):
            if path.startswith("api/"):
                raise HTTPException(404, "API endpoint not found")
            candidate = (built_web / path).resolve()
            try:
                candidate.relative_to(built_web)
            except ValueError:
                candidate = index_file
            served = candidate if candidate.is_file() else index_file
            response = FileResponse(served)
            if served == index_file or served.name == "sw.js":
                response.headers["Cache-Control"] = "no-store"
            elif "assets" in served.parts:
                response.headers["Cache-Control"] = "public, max-age=31536000, immutable"
            return response

    return app


def __getattr__(name: str) -> Any:
    # Uvicorn still resolves ``mobile_api:app`` at startup. Importing the factory
    # for tests or other tools no longer initializes a database in their cwd.
    if name == "app":
        application = create_app()
        globals()[name] = application
        return application
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
