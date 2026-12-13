from __future__ import annotations

import os
import uuid
from functools import partial
from pathlib import Path
from typing import Annotated

from anyio import to_thread
from fastapi import APIRouter, Body, Query, Request, Response, status
from sqlalchemy import select
from starlette.datastructures import UploadFile

from mc_manager.enums import AddonSourceType, MapSourceType, ServerCore
from mc_manager.errors import ConflictError, NotFoundError, ValidationError
from mc_manager.models import AddonRecord, GameRecord, RuntimeKV
from mc_manager.routers.deps import (
    CtxDependency,
    IdempotencyKey,
    SessionDependency,
    parse_form_bool,
    save_upload,
)
from mc_manager.schemas import (
    AddonView,
    CachedArtifactView,
    GameAddonConfig,
    ImportModrinthAddonRequest,
    ManagedAddonCatalogItem,
    ModrinthSearchHitView,
    PrepareRuntimeAccepted,
    PrepareRuntimeRequest,
    RuntimeImageStatusView,
    RuntimeOverviewView,
    UpdateAddonRequest,
)
from mc_manager.services.addons import catalog_for_context, parse_jar_metadata
from mc_manager.worker import WORKER_RUNTIME_KV_KEY

router = APIRouter()


@router.get("/api/addons/catalog", response_model=list[ManagedAddonCatalogItem])
def get_managed_addons_catalog(
    core: ServerCore = ServerCore.FABRIC,
    mc_version: str | None = None,
    source_type: MapSourceType = MapSourceType.UPLOADED,
) -> list[ManagedAddonCatalogItem]:
    return catalog_for_context(core, mc_version, source_type=source_type)


@router.get("/api/addons", response_model=list[AddonView])
def list_addons(
    session: SessionDependency,
    core: ServerCore | None = None,
) -> list[AddonView]:
    records = list(session.scalars(select(AddonRecord).order_by(AddonRecord.addon_id.desc())).all())
    if core is not None:
        records = [rec for rec in records if core.value in rec.supported_cores]
    return [AddonView.model_validate(rec) for rec in records]


@router.post("/api/addons/upload", response_model=AddonView, status_code=201)
async def upload_addon(
    request: Request,
    ctx: CtxDependency,
    session: SessionDependency,
) -> AddonView:
    form = await request.form(max_files=4, max_fields=16, max_part_size=1024 * 1024)
    try:
        upload_obj = form.get("file") or form.get("addon")
        if not isinstance(upload_obj, UploadFile):
            raise ValidationError("addon_file_required", "请上传 .jar 扩展文件")
        raw_filename = Path((upload_obj.filename or "addon.jar").replace("\\", "/")).name
        if not raw_filename.lower().endswith(".jar"):
            raise ValidationError("invalid_addon_jar", "仅支持上传 .jar 格式扩展")
        default_enabled = parse_form_bool(str(form.get("default_enabled", "false")), False)
        requires_client = parse_form_bool(str(form.get("requires_client_mod", "false")), False)
        custom_name = str(form.get("name", "")).strip() or None

        ctx.settings.addon_root.mkdir(parents=True, exist_ok=True)
        temporary = ctx.settings.api_staging_root / f"addon-{uuid.uuid4().hex}.jar"
        try:
            sha256, _ = await save_upload(upload_obj, temporary, ctx.settings.max_addon_bytes)
            size_bytes = temporary.stat().st_size
            meta = await to_thread.run_sync(parse_jar_metadata, temporary)
            destination = ctx.settings.addon_root / f"{sha256}.jar"
            os.chmod(temporary, 0o640)
            if ctx.database.engine.dialect.name == "sqlite":
                session.connection().exec_driver_sql("BEGIN IMMEDIATE")
            os.replace(temporary, destination)
        finally:
            temporary.unlink(missing_ok=True)

        existing = session.scalar(
            select(AddonRecord).where(
                AddonRecord.source_type == AddonSourceType.UPLOADED,
                AddonRecord.sha256 == sha256,
            )
        )
        if existing is not None:
            if custom_name:
                existing.name = custom_name[:255]
            existing.default_enabled = default_enabled
            existing.requires_client_mod = requires_client
            session.commit()
            return AddonView.model_validate(existing)

        record = AddonRecord(
            name=(custom_name or meta.name)[:255],
            slug=meta.slug,
            source_type=AddonSourceType.UPLOADED,
            supported_cores=[core.value for core in meta.supported_cores],
            version=meta.version,
            mc_versions=list(meta.mc_versions),
            sha256=sha256,
            filename=raw_filename[:255],
            size_bytes=size_bytes,
            requires_client_mod=requires_client,
            default_enabled=default_enabled,
            extra_metadata={
                "identifiers": list(meta.identifiers),
                "description": meta.description or "",
            },
        )
        session.add(record)
        session.commit()
        return AddonView.model_validate(record)
    finally:
        await form.close()


@router.get("/api/modrinth/search", response_model=list[ModrinthSearchHitView])
async def search_modrinth(
    ctx: CtxDependency,
    session: SessionDependency,
    q: Annotated[str, Query(max_length=128)] = "",
    core: ServerCore | None = None,
    mc_version: str | None = None,
    limit: Annotated[int, Query(ge=1, le=50)] = 20,
) -> list[ModrinthSearchHitView]:
    imported_rows = session.execute(
        select(AddonRecord.modrinth_project_id, AddonRecord.addon_id).where(
            AddonRecord.modrinth_project_id.is_not(None)
        )
    ).all()
    imported_map = {str(pid): int(aid) for pid, aid in imported_rows if pid}
    return await to_thread.run_sync(
        partial(
            ctx.modrinth.search_projects,
            q,
            core=core,
            mc_version=mc_version,
            limit=limit,
            imported_by_project_id=imported_map,
        )
    )


@router.post("/api/addons/modrinth", response_model=AddonView, status_code=201)
async def import_modrinth_addon(
    request: Annotated[ImportModrinthAddonRequest, Body()],
    ctx: CtxDependency,
    session: SessionDependency,
) -> AddonView:
    project = await to_thread.run_sync(ctx.modrinth.get_project, request.project_id)
    existing = session.scalar(
        select(AddonRecord).where(AddonRecord.modrinth_project_id == project.project_id)
    )
    if existing is not None:
        existing.default_enabled = request.default_enabled
        session.commit()
        return AddonView.model_validate(existing)
    record = AddonRecord(
        name=project.title,
        slug=project.slug,
        source_type=AddonSourceType.MODRINTH,
        supported_cores=[core.value for core in project.supported_cores],
        modrinth_project_id=project.project_id,
        mc_versions=list(project.mc_versions),
        requires_client_mod=project.requires_client_mod,
        default_enabled=request.default_enabled,
        extra_metadata={"description": project.description, "icon_url": project.icon_url},
    )
    session.add(record)
    session.commit()
    return AddonView.model_validate(record)


@router.patch("/api/addons/{addon_id}", response_model=AddonView)
def update_addon(
    addon_id: int,
    request: Annotated[UpdateAddonRequest, Body()],
    session: SessionDependency,
) -> AddonView:
    record = session.get(AddonRecord, addon_id)
    if record is None:
        raise NotFoundError("addon_not_found", "扩展不存在")
    if request.name is not None:
        record.name = request.name.strip()
    if request.default_enabled is not None:
        record.default_enabled = request.default_enabled
    if request.requires_client_mod is not None:
        record.requires_client_mod = request.requires_client_mod
    session.commit()
    return AddonView.model_validate(record)


@router.delete("/api/addons/{addon_id}", status_code=204)
def delete_addon(addon_id: int, ctx: CtxDependency, session: SessionDependency) -> Response:
    if ctx.database.engine.dialect.name == "sqlite":
        session.connection().exec_driver_sql("BEGIN IMMEDIATE")
    record = session.get(AddonRecord, addon_id)
    if record is None:
        raise NotFoundError("addon_not_found", "扩展不存在")
    game_rows = session.execute(select(GameRecord.game_id, GameRecord.addon_config)).all()
    referencing = [
        game_id
        for game_id, raw_config in game_rows
        if addon_id in GameAddonConfig.model_validate(raw_config or {}).custom_addon_ids
    ]
    if referencing:
        raise ConflictError(
            "addon_in_use",
            f"该扩展正被 {len(referencing)} 个游戏引用, 请先在对应游戏取消勾选",
        )
    sha256, source_type = record.sha256, record.source_type
    session.delete(record)
    session.flush()
    if source_type == AddonSourceType.UPLOADED and sha256:
        still_used = session.scalar(
            select(AddonRecord.addon_id).where(AddonRecord.sha256 == sha256).limit(1)
        )
        if still_used is None:
            (ctx.settings.addon_root / f"{sha256}.jar").unlink(missing_ok=True)
    session.commit()
    return Response(status_code=204)


@router.get("/api/runtime", response_model=RuntimeOverviewView)
def get_runtime_overview(ctx: CtxDependency, session: SessionDependency) -> RuntimeOverviewView:
    entry = session.get(RuntimeKV, WORKER_RUNTIME_KV_KEY)
    payload = entry.value if entry is not None and isinstance(entry.value, dict) else {}
    raw_images = payload.get("images")
    images = (
        [
            RuntimeImageStatusView(
                java_major=int(item["java_major"]),
                image=str(item["image"]),
                present=bool(item.get("present", False)),
            )
            for item in raw_images
            if isinstance(item, dict)
        ]
        if isinstance(raw_images, list) and raw_images
        else [
            RuntimeImageStatusView(java_major=major, image=image, present=False)
            for major, image in sorted(ctx.settings.java_images.items())
        ]
    )
    raw_artifacts = payload.get("cached_artifacts")
    cached = (
        [
            CachedArtifactView(
                kind=item["kind"],
                filename=str(item["filename"]),
                size_bytes=int(item["size_bytes"]),
                label=str(item.get("label") or item["filename"]),
                version=(
                    str(item["version"])
                    if isinstance(item.get("version"), str) and item["version"]
                    else None
                ),
            )
            for item in raw_artifacts
            if isinstance(item, dict) and item.get("kind") in {"paper", "fabric", "modrinth"}
        ]
        if isinstance(raw_artifacts, list)
        else []
    )
    return RuntimeOverviewView(
        backend=str(payload.get("backend") or ctx.settings.runtime_backend),
        worker_updated_at=entry.updated_at if entry is not None else None,
        container_memory=ctx.settings.container_memory,
        recording_container_memory=ctx.settings.recording_container_memory,
        max_container_memory=ctx.settings.max_container_memory,
        images=images,
        cached_artifacts=cached,
        cached_total_bytes=int(payload.get("cached_total_bytes") or 0),
    )


@router.post(
    "/api/runtime/prepare",
    response_model=PrepareRuntimeAccepted,
    status_code=status.HTTP_202_ACCEPTED,
)
def prepare_runtime_images(
    request: Annotated[PrepareRuntimeRequest, Body()],
    ctx: CtxDependency,
    session: SessionDependency,
    idempotency_key: IdempotencyKey = None,
) -> PrepareRuntimeAccepted:
    task = ctx.tasks.create_prepare_runtime(
        session, java_majors=request.java_majors, idempotency_key=idempotency_key
    )
    return PrepareRuntimeAccepted(task_id=task.task_id, status=task.status)
