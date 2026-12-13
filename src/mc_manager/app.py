from __future__ import annotations

import asyncio
import logging
import re
import secrets
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager, suppress
from pathlib import Path
from typing import Any

import uvicorn
from anyio import to_thread
from fastapi import FastAPI, HTTPException, Request
from fastapi.encoders import jsonable_encoder
from fastapi.exceptions import RequestValidationError
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from sqlalchemy.exc import OperationalError

from mc_manager.config import Settings, get_settings
from mc_manager.db import Database
from mc_manager.errors import ManagerError
from mc_manager.middleware import RequestSizeLimitMiddleware
from mc_manager.routers import games_router, maps_router, recordings_router, runtime_router
from mc_manager.routers.deps import (
    AppContext,
    format_validation_errors,
    save_upload_file,
    ticket_matches_download_path,
)
from mc_manager.routers.maps import map_import_hash
from mc_manager.services.archive import SafeZipExtractor
from mc_manager.services.artifacts import latest_stable_paper_build
from mc_manager.services.maps import MapService
from mc_manager.services.modrinth import ModrinthClient
from mc_manager.services.storage import Storage
from mc_manager.services.tasks import TaskService
from mc_manager.services.uploads import ChunkedUploadStore

logger = logging.getLogger(__name__)
STATIC_ROOT = Path(__file__).resolve().parent / "static"
_MAP_REPLACE_RE = re.compile(r"^/api/maps/\d+$")

# Compatibility aliases used by tests.
_map_import_hash = map_import_hash
_save_upload_file = save_upload_file


def _error_response(
    status_code: int,
    code: str,
    message: str,
    *,
    details: dict[str, Any] | None = None,
) -> JSONResponse:
    return JSONResponse(
        status_code=status_code,
        content={"error": {"code": code, "message": message, "details": details or {}}},
    )


def create_app(settings: Settings | None = None) -> FastAPI:
    resolved_settings = settings or get_settings()
    database = Database(resolved_settings)
    storage = Storage(resolved_settings.storage_root, resolved_settings.api_staging_root)
    chunked_uploads = ChunkedUploadStore(
        resolved_settings.upload_root,
        max_bytes=resolved_settings.max_upload_bytes,
        max_resource_pack_bytes=resolved_settings.max_resource_pack_bytes,
        max_sessions=resolved_settings.max_upload_sessions,
        max_reserved_bytes=resolved_settings.max_upload_reserved_bytes,
    )
    ticket_secret = (
        resolved_settings.api_token.get_secret_value().encode()
        if resolved_settings.api_token is not None
        else secrets.token_bytes(32)
    )
    ctx = AppContext(
        settings=resolved_settings,
        database=database,
        storage=storage,
        tasks=TaskService(resolved_settings),
        maps=MapService(
            storage,
            SafeZipExtractor(resolved_settings),
            resolved_settings.resource_pack_base_url,
        ),
        chunked_uploads=chunked_uploads,
        modrinth=ModrinthClient(
            None,
            user_agent=resolved_settings.papermc_user_agent,
            allowed_hosts=resolved_settings.allowed_modrinth_hosts,
            max_addon_bytes=resolved_settings.max_addon_bytes,
        ),
        ticket_secret=ticket_secret,
        resolve_latest_paper_build=lambda *a, **kw: latest_stable_paper_build(*a, **kw),
    )

    @asynccontextmanager
    async def lifespan(_app: FastAPI) -> AsyncGenerator[None, None]:
        for path in (
            resolved_settings.map_root,
            resolved_settings.addon_root,
            resolved_settings.upload_root,
            resolved_settings.api_staging_root,
        ):
            path.mkdir(parents=True, exist_ok=True)
        database.initialize()
        await to_thread.run_sync(chunked_uploads.cleanup_expired)

        async def upload_gc_loop() -> None:
            while True:
                await asyncio.sleep(3600)
                try:
                    await to_thread.run_sync(chunked_uploads.cleanup_expired)
                except Exception:
                    logger.exception("Unable to clean expired upload sessions")

        upload_gc_task = asyncio.create_task(upload_gc_loop())
        try:
            yield
        finally:
            upload_gc_task.cancel()
            with suppress(asyncio.CancelledError):
                await upload_gc_task

    app = FastAPI(title="Minecraft Minigame Manager", version="0.3.0", lifespan=lifespan)
    map_body_limit = (
        resolved_settings.max_upload_bytes + resolved_settings.max_upload_overhead_bytes
    )
    addon_body_limit = (
        resolved_settings.max_addon_bytes + resolved_settings.max_upload_overhead_bytes
    )
    app.add_middleware(
        RequestSizeLimitMiddleware,
        max_bytes=map_body_limit,
        route_limits=[
            ("POST", "/api/maps", map_body_limit),
            ("PUT", _MAP_REPLACE_RE, map_body_limit),
            ("POST", "/api/addons/upload", addon_body_limit),
        ],
    )
    app.state.ctx = ctx
    app.state.settings = resolved_settings
    app.state.database = database
    app.state.chunked_uploads = chunked_uploads

    @app.middleware("http")
    async def authenticate_api(request: Request, call_next: Any) -> Any:
        configured = resolved_settings.api_token
        if request.url.path.startswith("/api/") and configured is not None:
            supplied = request.headers.get("Authorization", "").encode("utf-8", errors="replace")
            expected = f"Bearer {configured.get_secret_value()}".encode()
            if not secrets.compare_digest(supplied, expected):
                ticket = request.query_params.get("ticket")
                if not (
                    request.method in {"GET", "HEAD"}
                    and ticket
                    and ticket_matches_download_path(ticket_secret, request.url.path, ticket)
                ):
                    return _error_response(401, "unauthorized", "缺少或无效的 Bearer token")
        return await call_next(request)

    @app.exception_handler(ManagerError)
    async def manager_error_handler(_request: Request, error: ManagerError) -> JSONResponse:
        return _error_response(error.status_code, error.code, error.message, details=error.details)

    @app.exception_handler(RequestValidationError)
    async def validation_error_handler(
        _request: Request, error: RequestValidationError
    ) -> JSONResponse:
        raw_errors = error.errors()
        return _error_response(
            422,
            "request_validation_failed",
            format_validation_errors(raw_errors, "请求参数校验失败"),
            details={"errors": jsonable_encoder(raw_errors, custom_encoder={ValueError: str})},
        )

    @app.exception_handler(OperationalError)
    async def database_busy_handler(_request: Request, error: OperationalError) -> JSONResponse:
        logger.warning("Database operation failed: %s", error)
        response = _error_response(503, "database_busy", "数据库暂时繁忙, 请稍后重试")
        response.headers["Retry-After"] = "1"
        return response

    @app.get("/healthz")
    def healthz() -> dict[str, str]:
        return {"status": "ok"}

    app.include_router(maps_router)
    app.include_router(games_router)
    app.include_router(recordings_router)
    app.include_router(runtime_router)

    @app.api_route(
        "/api/{full_path:path}",
        methods=["GET", "POST", "PUT", "PATCH", "DELETE", "OPTIONS", "HEAD"],
        include_in_schema=False,
    )
    def unknown_api(full_path: str) -> JSONResponse:
        del full_path
        return _error_response(404, "api_not_found", "API 接口不存在")

    index_file = STATIC_ROOT / "index.html"
    assets_directory = STATIC_ROOT / "assets"
    if index_file.is_file():
        if assets_directory.is_dir():
            app.mount("/assets", StaticFiles(directory=assets_directory), name="frontend-assets")

        @app.get("/", include_in_schema=False)
        @app.get("/{full_path:path}", include_in_schema=False)
        def frontend(full_path: str = "") -> FileResponse:
            if full_path == "api" or full_path.startswith("api/"):
                raise HTTPException(status_code=404, detail="Not Found")
            candidate = (STATIC_ROOT / full_path).resolve()
            if candidate.is_relative_to(STATIC_ROOT) and candidate.is_file():
                return FileResponse(candidate)
            return FileResponse(index_file)

    return app


app = create_app()


def main() -> None:
    settings = get_settings()
    logging.basicConfig(level=settings.log_level.upper())
    uvicorn.run(
        "mc_manager.app:app",
        host=settings.api_host,
        port=settings.api_port,
        proxy_headers=True,
        forwarded_allow_ips="127.0.0.1",
    )
