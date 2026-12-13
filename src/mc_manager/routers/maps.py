from __future__ import annotations

import fcntl
import hashlib
import json
import os
import secrets
import shutil
import time
import uuid
from functools import partial
from pathlib import Path
from typing import Annotated, Any, cast

from anyio import to_thread
from fastapi import APIRouter, Body, Header, HTTPException, Request, Response
from fastapi.responses import FileResponse
from pydantic import ValidationError as PydanticValidationError
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session
from starlette.datastructures import UploadFile

from mc_manager.db import Database
from mc_manager.enums import MapSourceType, ResourceState, TaskStatus
from mc_manager.errors import ConflictError, NotFoundError, ValidationError
from mc_manager.models import GameRecord, MapRecord, TaskRecord
from mc_manager.routers.deps import (
    AppContext,
    CtxDependency,
    IdempotencyKey,
    SessionDependency,
    file_digests,
    format_validation_errors,
    parse_form_bool,
    remove_tree,
    save_upload,
)
from mc_manager.schemas import (
    CoreVersionView,
    GenerateMapRequest,
    MapView,
    PaperVersionView,
    ServerSettings,
    UpdateMapRequest,
    UploadResult,
)
from mc_manager.services.artifacts import merged_core_versions, supported_paper_versions
from mc_manager.services.maps import (
    RESOURCE_PACK_STORAGE_NAME,
    SAFE_RESOURCE_NAME,
    MapService,
    ResourcePackImport,
)
from mc_manager.services.versions import (
    inspect_map_archive,
    read_data_version,
    required_java_major,
    supports_fabric,
)

router = APIRouter()


def _parse_server_settings(value: str | None) -> ServerSettings:
    if value is None or not value.strip():
        return ServerSettings()
    try:
        payload: object = json.loads(value)
    except json.JSONDecodeError as error:
        raise ValidationError("server_settings_invalid", "服务端设置必须是有效 JSON") from error
    try:
        return ServerSettings.model_validate(payload)
    except PydanticValidationError as error:
        detail = format_validation_errors(error.errors(), "参数格式无效")
        raise ValidationError("server_settings_invalid", f"服务端设置无效: {detail}") from error
    except ValueError as error:
        raise ValidationError("server_settings_invalid", str(error)) from error


def _generated_map_hash(
    *,
    name: str,
    mc_version: str,
    paper_build: str | None,
    java_major: int,
    paper_url: str | None,
    paper_sha256: str | None,
    server_settings: dict[str, Any],
    description: str | None = None,
) -> str:
    payload: dict[str, object] = {
        "type": "generated_map",
        "name": name.strip(),
        "mc_version": mc_version.strip(),
        "paper_build": (
            paper_build.strip()
            if paper_build
            else "custom"
            if paper_url
            else "automatic-compatible"
        ),
        "java_major": java_major,
        "paper_url": (paper_url or "").strip(),
        "paper_sha256": (paper_sha256 or "").strip().lower(),
        "server_settings": server_settings,
    }
    if description:
        payload["description"] = description
    encoded = json.dumps(payload, ensure_ascii=True, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(encoded.encode()).hexdigest()


def map_import_hash(
    *,
    map_digest: str,
    resource_pack_digest: tuple[str, str] | None = None,
    resource_pack_required: bool = False,
    resource_pack_prompt: str | None = None,
    fields: dict[str, str],
    java_major: int,
    server_settings: ServerSettings | None = None,
) -> str:
    payload: dict[str, object] = {
        "map": map_digest,
        "resource_pack": resource_pack_digest,
        "resource_pack_required": resource_pack_required,
        "resource_pack_prompt": resource_pack_prompt,
        "name": fields.get("name", "").strip(),
        "mc_version": fields.get("mc_version", "").strip(),
        "paper_build": fields.get("paper_build", "").strip(),
        "java_major": java_major,
        "paper_url": fields.get("paper_url", "").strip(),
        "paper_sha256": fields.get("paper_sha256", "").strip().lower(),
        "server_settings": (server_settings or ServerSettings()).model_dump(
            mode="json", exclude_none=True
        ),
    }
    description = fields.get("description", "").strip()
    if description:
        payload["description"] = description
    encoded = json.dumps(payload, ensure_ascii=True, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(encoded.encode()).hexdigest()


async def _resolve_paper_build(
    ctx: AppContext,
    mc_version: str,
    requested_build: str | None,
    paper_url: str | None,
) -> str:
    if requested_build:
        return requested_build
    if paper_url:
        return "custom"
    with ctx.database.session_factory() as session:
        reusable = ctx.maps.latest_reusable_paper_build(session, mc_version)
    if reusable is not None:
        return reusable
    kwargs: dict[str, Any] = {"user_agent": ctx.settings.papermc_user_agent}
    if ctx.settings.allow_unstable_paper:
        kwargs["allow_unstable"] = True
    try:
        return await to_thread.run_sync(
            partial(ctx.resolve_latest_paper_build, mc_version, **kwargs)
        )
    except ValidationError as error:
        if error.code in {"paper_build_not_found", "papermc_unavailable"} and supports_fabric(
            mc_version
        ):
            return "auto"
        raise


async def _build_resource_pack_import(
    ctx: AppContext,
    resource_pack_path: Path | None,
    fields: dict[str, str],
) -> tuple[ResourcePackImport | None, tuple[str, str] | None]:
    if resource_pack_path is None:
        return None, None
    if ctx.settings.resource_pack_base_url is None:
        raise ValidationError(
            "resource_pack_base_url_missing",
            "后端未配置资源包公网地址, 暂时不能上传客户端资源包",
        )
    if resource_pack_path.stat().st_size > ctx.settings.max_resource_pack_bytes:
        raise ValidationError("resource_pack_too_large", "客户端资源包不能超过 250 MiB")
    submitted_filename = fields.get("resource_pack_filename", "")
    filename = Path(submitted_filename.replace("\\", "/")).name
    if not SAFE_RESOURCE_NAME.fullmatch(filename):
        filename = "resources.zip"
    sha256, sha1 = await to_thread.run_sync(file_digests, resource_pack_path)
    prompt = fields.get("resource_pack_prompt", "").strip() or None
    if prompt is not None and len(prompt) > 256:
        raise ValidationError("resource_pack_prompt_too_long", "资源包提示不能超过 256 个字符")
    return (
        ResourcePackImport(
            path=resource_pack_path,
            filename=filename,
            sha1=sha1,
            sha256=sha256,
            size_bytes=resource_pack_path.stat().st_size,
            required=parse_form_bool(fields.get("resource_pack_required"), False),
            prompt=prompt,
        ),
        (filename, sha256),
    )


async def _resolve_uploaded_map_version(
    ctx: AppContext, map_path: Path, submitted_version: str
) -> tuple[str, int]:
    inspection = await to_thread.run_sync(
        partial(inspect_map_archive, map_path, max_files=ctx.settings.max_archive_files)
    )
    detected = inspection.mc_version
    submitted = submitted_version.strip()
    if detected and submitted and detected != submitted:
        raise ValidationError(
            "mc_version_mismatch",
            f"level.dat 显示版本为 {detected}, 与填写的 {submitted} 不一致",
        )
    mc_version = detected or submitted
    if not mc_version:
        raise ValidationError(
            inspection.version_error_code or "mc_version_required",
            inspection.version_error_message or "无法从 level.dat 读取 Minecraft 版本",
        )
    try:
        return mc_version, required_java_major(mc_version)
    except ValueError as error:
        raise ValidationError("mc_version_unsupported", str(error)) from error


async def _import_saved_map(
    ctx: AppContext,
    map_path: Path,
    resource_pack_path: Path | None,
    fields: dict[str, str],
    idempotency_key: str | None,
) -> MapRecord:
    server_settings = _parse_server_settings(fields.get("server_settings"))
    if any(
        getattr(server_settings, f) is not None
        for f in ("level_seed", "level_type", "generate_structures")
    ):
        raise ValidationError(
            "world_generation_settings_not_allowed",
            "上传已有世界时不能设置种子、世界类型或生成结构",
        )
    map_digest, _ = await to_thread.run_sync(file_digests, map_path)
    fields["mc_version"], java_major = await _resolve_uploaded_map_version(
        ctx, map_path, fields.get("mc_version", "")
    )
    resource_pack_import, resource_pack_digest = await _build_resource_pack_import(
        ctx, resource_pack_path, fields
    )
    requested_paper_build = fields.get("paper_build", "").strip()
    hash_fields = dict(fields)
    paper_url = fields.get("paper_url", "").strip()
    fields["paper_build"] = await _resolve_paper_build(
        ctx, fields["mc_version"], requested_paper_build or None, paper_url or None
    )
    if not requested_paper_build:
        hash_fields["paper_build"] = "custom" if paper_url else "automatic-compatible"
    import_hash = map_import_hash(
        map_digest=map_digest,
        resource_pack_digest=resource_pack_digest,
        resource_pack_required=resource_pack_import.required if resource_pack_import else False,
        resource_pack_prompt=resource_pack_import.prompt if resource_pack_import else None,
        fields=hash_fields,
        java_major=java_major,
        server_settings=server_settings,
    )
    description = MapService.normalize_description(fields.get("description"))
    return await to_thread.run_sync(
        _import_map,
        ctx.database,
        ctx.maps,
        map_path,
        fields.get("name", ""),
        fields["mc_version"],
        fields["paper_build"],
        java_major,
        fields.get("paper_url") or None,
        fields.get("paper_sha256") or None,
        idempotency_key,
        import_hash,
        resource_pack_import,
        server_settings.model_dump(mode="json", exclude_none=True),
        description,
    )


def _check_replaceable_map(session: Session, map_id: int) -> MapRecord:
    record = session.get(MapRecord, map_id)
    if record is None:
        raise NotFoundError("map_not_found", "仓库地图不存在")
    if record.state != ResourceState.READY:
        raise ConflictError("map_not_ready", "地图尚未准备完成, 不能覆盖")
    if record.source_type != MapSourceType.UPLOADED:
        raise ValidationError("map_not_uploaded", "自然生成模板不支持上传覆盖地图文件")
    creating = session.scalar(
        select(TaskRecord.task_id)
        .where(
            TaskRecord.map_id == map_id,
            TaskRecord.status.in_([TaskStatus.PENDING, TaskStatus.RUNNING]),
        )
        .limit(1)
    )
    if creating is not None:
        raise ConflictError("map_busy", "地图正在创建游戏, 请完成后再更新")
    return record


async def _replace_saved_map(
    ctx: AppContext,
    map_id: int,
    map_path: Path,
    resource_pack_path: Path | None,
    fields: dict[str, str],
    *,
    keep_resource_pack: bool = True,
) -> MapRecord:
    with ctx.database.session_factory() as session:
        existing = _check_replaceable_map(session, map_id)
        existing_mc_version = existing.mc_version
        existing_paper_build = existing.paper_build
        existing_paper_url = existing.paper_url
        existing_paper_sha256 = existing.paper_sha256

    mc_version, java_major = await _resolve_uploaded_map_version(
        ctx, map_path, fields.get("mc_version", "")
    )
    resource_pack_import, _ = await _build_resource_pack_import(ctx, resource_pack_path, fields)
    requested_paper_build = fields.get("paper_build", "").strip()
    paper_url = fields.get("paper_url", "").strip() or None
    paper_sha256 = fields.get("paper_sha256", "").strip() or None
    if requested_paper_build or paper_url or paper_sha256:
        paper_build = await _resolve_paper_build(
            ctx, mc_version, requested_paper_build or None, paper_url
        )
    elif mc_version == existing_mc_version:
        paper_build, paper_url, paper_sha256 = (
            existing_paper_build,
            existing_paper_url,
            existing_paper_sha256,
        )
    else:
        paper_build = await _resolve_paper_build(ctx, mc_version, None, None)

    submitted_name = fields.get("name", "").strip()
    return await to_thread.run_sync(
        _replace_map,
        ctx.database,
        ctx.maps,
        map_id,
        map_path,
        mc_version,
        paper_build,
        java_major,
        paper_url,
        paper_sha256,
        submitted_name or None,
        resource_pack_import,
        keep_resource_pack,
    )


async def _receive_multipart_map_upload(
    ctx: AppContext, request: Request
) -> tuple[Path, Path, Path | None, dict[str, str], Any]:
    form = await request.form(max_files=256, max_fields=32, max_part_size=1024 * 1024)
    map_upload: UploadFile | None = None
    resource_pack_upload: UploadFile | None = None
    fields: dict[str, str] = {}
    try:
        for key, value in form.multi_items():
            if isinstance(value, UploadFile):
                if key == "resource_pack":
                    if resource_pack_upload is not None:
                        raise ValidationError("duplicate_resource_pack", "只能上传一个客户端资源包")
                    resource_pack_upload = value
                elif key in {"map", "map.zip"} or value.filename == "map.zip":
                    if map_upload is not None:
                        raise ValidationError("duplicate_map", "只能上传一个 map.zip")
                    map_upload = value
                else:
                    raise ValidationError("unexpected_upload", "只允许上传地图和一个玩家资源包")
            else:
                fields[key] = str(value)
        if map_upload is None:
            raise ValidationError("map_required", "multipart 请求必须包含 map.zip")
        if resource_pack_upload is not None and ctx.settings.resource_pack_base_url is None:
            raise ValidationError(
                "resource_pack_base_url_missing",
                "后端未配置资源包公网地址, 暂时不能上传客户端资源包",
            )
    except BaseException:
        await form.close()
        raise

    upload_dir = ctx.settings.upload_root / uuid.uuid4().hex
    try:
        upload_dir.mkdir(parents=True, mode=0o700)
        map_path = upload_dir / "map.zip"
        await save_upload(map_upload, map_path, ctx.settings.max_upload_bytes)
        total = map_path.stat().st_size
        resource_pack_path: Path | None = None
        if resource_pack_upload is not None:
            filename = Path((resource_pack_upload.filename or "").replace("\\", "/")).name
            if not SAFE_RESOURCE_NAME.fullmatch(filename):
                filename = "resources.zip"
            resource_pack_path = upload_dir / "client-resource-pack.zip"
            remaining = ctx.settings.max_upload_bytes - total
            if remaining <= 0:
                raise ValidationError("upload_too_large", "上传总大小超过限制")
            await save_upload(
                resource_pack_upload,
                resource_pack_path,
                min(remaining, ctx.settings.max_resource_pack_bytes),
            )
            fields["resource_pack_filename"] = filename
        return upload_dir, map_path, resource_pack_path, fields, form
    except BaseException:
        await to_thread.run_sync(remove_tree, upload_dir)
        await form.close()
        raise


def _map_view(ctx: AppContext, record: MapRecord) -> MapView:
    view = MapView.model_validate(record)
    view.has_icon = ctx.maps.find_icon(record) is not None
    return view


@router.get("/api/maps", response_model=list[MapView])
def list_maps(ctx: CtxDependency, session: SessionDependency) -> list[MapView]:
    records = list(
        session.scalars(
            select(MapRecord)
            .where(MapRecord.state == ResourceState.READY)
            .order_by(MapRecord.map_id)
        ).all()
    )
    return [_map_view(ctx, record) for record in records]


@router.get("/api/paper/versions", response_model=list[PaperVersionView])
async def list_paper_versions(ctx: CtxDependency) -> list[PaperVersionView]:
    now = time.monotonic()
    if ctx.version_cache is None or now - ctx.version_cache[0] >= 300:
        versions = await to_thread.run_sync(
            supported_paper_versions, ctx.settings.papermc_user_agent
        )
        ctx.version_cache = (now, versions)
    return [PaperVersionView(version=v, java_major=j) for v, j in ctx.version_cache[1]]


@router.get("/api/core/versions", response_model=list[CoreVersionView])
async def list_core_versions(ctx: CtxDependency) -> list[CoreVersionView]:
    now = time.monotonic()
    if ctx.core_version_cache is None or now - ctx.core_version_cache[0] >= 300:
        versions = await to_thread.run_sync(merged_core_versions, ctx.settings.papermc_user_agent)
        ctx.core_version_cache = (now, versions)
    return [
        CoreVersionView(version=v, java_major=j, paper_supported=p, fabric_supported=f)
        for v, j, p, f in ctx.core_version_cache[1]
    ]


@router.get("/api/maps/{map_id}", response_model=MapView)
def get_map(map_id: int, ctx: CtxDependency, session: SessionDependency) -> MapView:
    record = session.get(MapRecord, map_id)
    if record is None:
        raise NotFoundError("map_not_found", "仓库地图不存在")
    return _map_view(ctx, record)


@router.get("/api/maps/{map_id}/icon")
def get_map_icon(map_id: int, ctx: CtxDependency, session: SessionDependency) -> FileResponse:
    record = session.get(MapRecord, map_id)
    if record is None:
        raise NotFoundError("map_not_found", "仓库地图不存在")
    icon_path = ctx.maps.find_icon(record)
    if icon_path is None:
        raise NotFoundError("map_icon_not_found", "地图没有图标")
    return FileResponse(
        icon_path,
        media_type="image/png",
        headers={
            "Cache-Control": "private, no-cache",
            "X-Content-Type-Options": "nosniff",
        },
    )


@router.patch("/api/maps/{map_id}", response_model=MapView)
def update_map(
    map_id: int,
    request: UpdateMapRequest,
    ctx: CtxDependency,
    session: SessionDependency,
) -> MapView:
    if ctx.database.engine.dialect.name == "sqlite":
        session.connection().exec_driver_sql("BEGIN IMMEDIATE")
    record = session.get(MapRecord, map_id)
    if record is None:
        raise NotFoundError("map_not_found", "仓库地图不存在")
    creating = session.scalar(
        select(TaskRecord.task_id)
        .where(
            TaskRecord.map_id == map_id,
            TaskRecord.status.in_([TaskStatus.PENDING, TaskStatus.RUNNING]),
        )
        .limit(1)
    )
    if creating is not None:
        raise ConflictError("map_busy", "地图正在创建游戏, 请完成后再编辑")
    updated = ctx.maps.update_map(session, record, request)
    return _map_view(ctx, updated)


@router.get("/resource-packs/maps/{map_id}/{sha1}/{filename}", include_in_schema=False)
def download_resource_pack(
    map_id: int,
    sha1: str,
    filename: str,
    ctx: CtxDependency,
    session: SessionDependency,
) -> FileResponse:
    record = session.get(MapRecord, map_id)
    metadata = record.resource_pack if record is not None else None
    if (
        record is None
        or record.state != ResourceState.READY
        or metadata is None
        or not secrets.compare_digest(str(metadata.get("sha1", "")), sha1)
        or str(metadata.get("filename", "")) != filename
    ):
        raise HTTPException(status_code=404, detail="Resource pack not found")
    resource_pack = (
        ctx.storage.resolve(record.relative_path)
        / ".mc-manager-resources"
        / RESOURCE_PACK_STORAGE_NAME
    )
    if not resource_pack.is_file():
        raise HTTPException(status_code=404, detail="Resource pack not found")
    return FileResponse(
        resource_pack,
        media_type="application/zip",
        filename=filename,
        content_disposition_type="inline",
        headers={
            "Cache-Control": "public, max-age=31536000, immutable",
            "ETag": f'"sha1-{sha1}"',
            "X-Content-Type-Options": "nosniff",
        },
    )


@router.post("/api/uploads/{upload_id}", status_code=201)
async def create_chunked_upload(
    upload_id: str, request: Request, ctx: CtxDependency
) -> dict[str, bool | int | str]:
    raw_metadata = bytearray()
    async for part in request.stream():
        raw_metadata.extend(part)
        if len(raw_metadata) > 64 * 1024:
            raise ValidationError("upload_metadata_too_large", "上传元数据不能超过 64 KiB")
    try:
        payload = cast(object, json.loads(raw_metadata))
    except (UnicodeDecodeError, json.JSONDecodeError) as error:
        raise ValidationError("upload_metadata_invalid", "上传元数据不是有效 JSON") from error
    if not isinstance(payload, dict) or not all(isinstance(k, str) for k in payload):
        raise ValidationError("upload_metadata_invalid", "上传元数据格式无效")
    metadata = cast(dict[str, object], payload)
    replace_map_id = metadata.get("replace_map_id")
    if (
        isinstance(replace_map_id, int)
        and not isinstance(replace_map_id, bool)
        and replace_map_id > 0
    ):

        def _validate_target() -> None:
            with ctx.database.session_factory() as session:
                _check_replaceable_map(session, replace_map_id)

        await to_thread.run_sync(_validate_target)
    chunk_size, completed = await to_thread.run_sync(
        ctx.chunked_uploads.create, upload_id, metadata
    )
    return {
        "upload_id": ctx.chunked_uploads.normalize_id(upload_id),
        "chunk_size": chunk_size,
        "completed": completed,
    }


@router.put("/api/uploads/{upload_id}/{kind}/{index}", status_code=204)
async def upload_chunk(
    upload_id: str,
    kind: str,
    index: int,
    request: Request,
    ctx: CtxDependency,
    chunk_sha256: Annotated[str, Header(alias="X-Chunk-SHA256")],
) -> Response:
    expected_size = await to_thread.run_sync(
        ctx.chunked_uploads.expected_chunk_size, upload_id, kind, index
    )
    content_length = request.headers.get("Content-Length")
    if content_length is not None:
        try:
            declared_size = int(content_length)
        except ValueError as error:
            raise ValidationError("chunk_size_invalid", "Content-Length 格式无效") from error
        if declared_size != expected_size:
            raise ValidationError(
                "chunk_size_invalid", f"分片 {index} 大小应为 {expected_size} 字节"
            )
    data = bytearray()
    async for part in request.stream():
        data.extend(part)
        if len(data) > expected_size:
            raise ValidationError(
                "chunk_size_invalid", f"分片 {index} 大小应为 {expected_size} 字节"
            )
    await to_thread.run_sync(
        ctx.chunked_uploads.write_chunk, upload_id, kind, index, bytes(data), chunk_sha256
    )
    return Response(status_code=204)


@router.post("/api/uploads/{upload_id}/complete", response_model=UploadResult)
async def complete_chunked_upload(upload_id: str, ctx: CtxDependency) -> UploadResult:
    normalized_upload_id = ctx.chunked_uploads.normalize_id(upload_id)
    with ctx.chunked_uploads.completion(upload_id) as completion:
        if completion.result is not None:
            return UploadResult.model_validate(completion.result)
        completed = completion.upload
        if completed is None:
            raise RuntimeError("upload completion has no source or result")
        fields = {
            key: str(value)
            for key, value in completed.metadata.items()
            if key
            in {
                "name",
                "description",
                "mc_version",
                "paper_build",
                "paper_url",
                "paper_sha256",
                "resource_pack_filename",
                "resource_pack_required",
                "resource_pack_prompt",
                "server_settings",
            }
        }
        replace_map_id = completed.metadata.get("replace_map_id")
        if isinstance(replace_map_id, int) and not isinstance(replace_map_id, bool):
            record = await _replace_saved_map(
                ctx,
                replace_map_id,
                completed.map_path,
                completed.resource_pack_path,
                fields,
                keep_resource_pack=bool(completed.metadata.get("keep_resource_pack", True)),
            )
        else:
            record = await _import_saved_map(
                ctx,
                completed.map_path,
                completed.resource_pack_path,
                fields,
                f"chunked-upload:{normalized_upload_id}",
            )
        result = UploadResult(map_id=record.map_id, name=record.name, mc_version=record.mc_version)
        await to_thread.run_sync(
            ctx.chunked_uploads.finish, upload_id, result.model_dump(mode="json")
        )
        return result


@router.delete("/api/uploads/{upload_id}", status_code=204)
async def cancel_chunked_upload(upload_id: str, ctx: CtxDependency) -> Response:
    await to_thread.run_sync(ctx.chunked_uploads.cancel, upload_id)
    return Response(status_code=204)


@router.post("/api/maps", response_model=UploadResult, status_code=201)
async def upload_map(
    request: Request, ctx: CtxDependency, idempotency_key: IdempotencyKey = None
) -> UploadResult:
    upload_dir, map_path, rp_path, fields, form = await _receive_multipart_map_upload(ctx, request)
    try:
        record = await _import_saved_map(ctx, map_path, rp_path, fields, idempotency_key)
        return UploadResult(map_id=record.map_id, name=record.name, mc_version=record.mc_version)
    finally:
        await to_thread.run_sync(remove_tree, upload_dir)
        await form.close()


@router.put("/api/maps/{map_id}", response_model=MapView)
async def replace_map(map_id: int, request: Request, ctx: CtxDependency) -> MapView:
    upload_dir, map_path, rp_path, fields, form = await _receive_multipart_map_upload(ctx, request)
    try:
        keep_rp = parse_form_bool(fields.get("keep_resource_pack"), True)
        record = await _replace_saved_map(
            ctx, map_id, map_path, rp_path, fields, keep_resource_pack=keep_rp
        )
        return _map_view(ctx, record)
    finally:
        await to_thread.run_sync(remove_tree, upload_dir)
        await form.close()


@router.post("/api/maps/generated", response_model=UploadResult, status_code=201)
async def generate_map(
    request: Annotated[GenerateMapRequest, Body()],
    ctx: CtxDependency,
    idempotency_key: IdempotencyKey = None,
) -> UploadResult:
    try:
        java_major = required_java_major(request.mc_version)
    except ValueError as error:
        raise ValidationError("mc_version_unsupported", str(error)) from error
    paper_build = await _resolve_paper_build(
        ctx, request.mc_version, request.paper_build, request.paper_url
    )
    settings_payload = request.server_settings.model_dump(mode="json", exclude_none=True)
    generated_hash = _generated_map_hash(
        name=request.name,
        mc_version=request.mc_version,
        paper_build=request.paper_build,
        java_major=java_major,
        paper_url=request.paper_url,
        paper_sha256=request.paper_sha256,
        server_settings=settings_payload,
        description=request.description,
    )
    record = await to_thread.run_sync(
        _create_generated_map,
        ctx.database,
        ctx.maps,
        request.name,
        request.mc_version,
        paper_build,
        java_major,
        request.paper_url,
        request.paper_sha256,
        idempotency_key,
        generated_hash,
        settings_payload,
        request.description,
    )
    return UploadResult(map_id=record.map_id, name=record.name, mc_version=record.mc_version)


@router.delete("/api/maps/{map_id}", status_code=204)
def delete_map(map_id: int, ctx: CtxDependency, session: SessionDependency) -> Response:
    record = session.get(MapRecord, map_id)
    if record is None:
        raise NotFoundError("map_not_found", "仓库地图不存在")
    if session.scalar(select(GameRecord.game_id).where(GameRecord.map_id == map_id)) is not None:
        raise ConflictError("map_in_use", "存在由该地图创建的游戏, 不能删除")
    source = ctx.storage.resolve(record.relative_path)
    trash = ctx.storage.temporary_sibling(source, f"delete-map-{map_id}")
    moved = False
    if source.exists():
        os.replace(source, trash)
        moved = True
    try:
        session.delete(record)
        session.commit()
    except Exception:
        session.rollback()
        if moved and trash.exists() and not source.exists():
            os.replace(trash, source)
        raise
    if moved:
        shutil.rmtree(trash, ignore_errors=True)
    return Response(status_code=204)


def _import_map(
    database: Database,
    maps: MapService,
    map_path: Path,
    name: str,
    mc_version: str,
    paper_build: str,
    java_major: int,
    paper_url: str | None,
    paper_sha256: str | None,
    idempotency_key: str | None,
    import_hash: str,
    resource_pack: ResourcePackImport | None,
    server_settings: dict[str, Any],
    description: str | None = None,
) -> MapRecord:
    if idempotency_key:
        lock_digest = hashlib.sha256(idempotency_key.encode()).hexdigest()
        lock_path = maps.storage.staging_root / f"map-import-{lock_digest}.lock"
        with lock_path.open("a", encoding="utf-8") as lock_file:
            try:
                fcntl.flock(lock_file, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError as error:
                raise ConflictError(
                    "import_in_progress", "相同地图上传仍在处理中, 请稍后重试"
                ) from error
            return _import_map_locked(
                database,
                maps,
                map_path,
                name,
                mc_version,
                paper_build,
                java_major,
                paper_url,
                paper_sha256,
                idempotency_key,
                import_hash,
                resource_pack,
                server_settings,
                description,
            )
    return _import_map_locked(
        database,
        maps,
        map_path,
        name,
        mc_version,
        paper_build,
        java_major,
        paper_url,
        paper_sha256,
        None,
        import_hash,
        resource_pack,
        server_settings,
        description,
    )


def _import_map_locked(
    database: Database,
    maps: MapService,
    map_path: Path,
    name: str,
    mc_version: str,
    paper_build: str,
    java_major: int,
    paper_url: str | None,
    paper_sha256: str | None,
    idempotency_key: str | None,
    import_hash: str,
    resource_pack: ResourcePackImport | None,
    server_settings: dict[str, Any],
    description: str | None = None,
) -> MapRecord:
    with database.session_factory() as session:
        if idempotency_key:
            existing = session.scalar(
                select(MapRecord).where(MapRecord.import_idempotency_key == idempotency_key)
            )
            if existing is not None:
                return _existing_map_import(
                    session, maps, existing, import_hash, map_path, resource_pack
                )
        try:
            record = maps.prepare_import(
                session,
                name=name,
                mc_version=mc_version,
                paper_build=paper_build,
                java_major=java_major,
                paper_url=paper_url,
                paper_sha256=paper_sha256,
                idempotency_key=idempotency_key,
                request_hash=import_hash,
                server_settings=server_settings,
                description=description,
            )
            session.commit()
        except IntegrityError:
            session.rollback()
            if not idempotency_key:
                raise
            existing = session.scalar(
                select(MapRecord).where(MapRecord.import_idempotency_key == idempotency_key)
            )
            if existing is None:
                raise
            return _existing_map_import(
                session, maps, existing, import_hash, map_path, resource_pack
            )
        try:
            record = maps.publish_import(
                session, record, archive_path=map_path, resource_pack=resource_pack
            )
            session.commit()
            return record
        except Exception:
            session.rollback()
            failed = session.get(MapRecord, record.map_id)
            if failed is not None:
                failed.state = ResourceState.FAILED
                session.commit()
            raise


def _existing_map_import(
    session: Session,
    maps: MapService,
    record: MapRecord,
    import_hash: str,
    map_path: Path,
    resource_pack: ResourcePackImport | None,
) -> MapRecord:
    if record.import_request_hash != import_hash:
        raise ConflictError("idempotency_key_reused", "同一 Idempotency-Key 不能用于不同地图上传")
    if record.state == ResourceState.READY:
        return record
    destination = maps.storage.resolve(record.relative_path)
    if record.state in {ResourceState.PREPARING, ResourceState.FAILED} and destination.is_dir():
        record.content_sha256, _ = maps.storage.tree_digest(destination)
        record.data_version = read_data_version(destination)
        record.extra_metadata = {
            **record.extra_metadata,
            "resource_pack": maps.recover_resource_pack_metadata(record.map_id, destination),
        }
        record.state = ResourceState.READY
        session.commit()
        return record
    if record.state in {ResourceState.PREPARING, ResourceState.FAILED}:
        record.state = ResourceState.PREPARING
        session.commit()
        try:
            record = maps.publish_import(
                session, record, archive_path=map_path, resource_pack=resource_pack
            )
            session.commit()
            return record
        except Exception:
            session.rollback()
            failed = session.get(MapRecord, record.map_id)
            if failed is not None:
                failed.state = ResourceState.FAILED
                session.commit()
            raise
    raise ConflictError("import_failed", "之前的地图导入失败, 请重新选择文件后再试")


def _create_generated_map(
    database: Database,
    maps: MapService,
    name: str,
    mc_version: str,
    paper_build: str,
    java_major: int,
    paper_url: str | None,
    paper_sha256: str | None,
    idempotency_key: str | None,
    request_hash: str,
    server_settings: dict[str, Any],
    description: str | None = None,
) -> MapRecord:
    lock_key = idempotency_key or f"generated:{request_hash}"
    lock_path = (
        maps.storage.staging_root
        / f"map-import-{hashlib.sha256(lock_key.encode()).hexdigest()}.lock"
    )
    with lock_path.open("a", encoding="utf-8") as lock_file:
        try:
            fcntl.flock(lock_file, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as error:
            raise ConflictError(
                "import_in_progress", "相同地图创建仍在处理中, 请稍后重试"
            ) from error
        with database.session_factory() as session:
            existing = (
                session.scalar(
                    select(MapRecord).where(MapRecord.import_idempotency_key == idempotency_key)
                )
                if idempotency_key
                else None
            )
            if existing is not None:
                if existing.import_request_hash != request_hash:
                    raise ConflictError(
                        "idempotency_key_reused", "同一 Idempotency-Key 不能用于不同地图创建"
                    )
                if existing.state == ResourceState.READY:
                    return existing
                destination = maps.storage.resolve(existing.relative_path)
                if destination.is_dir():
                    existing.content_sha256, _ = maps.storage.tree_digest(destination)
                    existing.state = ResourceState.READY
                    session.commit()
                    return existing
                existing.state = ResourceState.PREPARING
                session.commit()
                record = existing
            else:
                record = maps.prepare_import(
                    session,
                    name=name,
                    mc_version=mc_version,
                    paper_build=paper_build,
                    java_major=java_major,
                    paper_url=paper_url,
                    paper_sha256=paper_sha256,
                    idempotency_key=idempotency_key,
                    request_hash=request_hash,
                    source_type=MapSourceType.GENERATED,
                    server_settings=server_settings,
                    description=description,
                )
                session.commit()
            try:
                record = maps.publish_generated(session, record)
                session.commit()
                return record
            except Exception:
                session.rollback()
                failed = session.get(MapRecord, record.map_id)
                if failed is not None:
                    failed.state = ResourceState.FAILED
                    session.commit()
                raise


def _replace_map(
    database: Database,
    maps: MapService,
    map_id: int,
    map_path: Path,
    mc_version: str,
    paper_build: str,
    java_major: int,
    paper_url: str | None,
    paper_sha256: str | None,
    name: str | None,
    resource_pack: ResourcePackImport | None,
    keep_resource_pack: bool,
) -> MapRecord:
    lock_path = maps.storage.staging_root / f"map-replace-{map_id}.lock"
    with lock_path.open("a", encoding="utf-8") as lock_file:
        try:
            fcntl.flock(lock_file, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as error:
            raise ConflictError(
                "map_replace_in_progress", "该地图正在更新中, 请稍后重试"
            ) from error
        with database.session_factory() as session:
            if database.engine.dialect.name == "sqlite":
                session.connection().exec_driver_sql("BEGIN IMMEDIATE")
            record = session.get(MapRecord, map_id)
            if record is None:
                raise NotFoundError("map_not_found", "仓库地图不存在")
            creating = session.scalar(
                select(TaskRecord.task_id)
                .where(
                    TaskRecord.map_id == map_id,
                    TaskRecord.status.in_([TaskStatus.PENDING, TaskStatus.RUNNING]),
                )
                .limit(1)
            )
            if creating is not None:
                raise ConflictError("map_busy", "地图正在创建游戏, 请完成后再更新")
            return maps.replace_import(
                session,
                record,
                archive_path=map_path,
                mc_version=mc_version,
                paper_build=paper_build,
                java_major=java_major,
                paper_url=paper_url,
                paper_sha256=paper_sha256,
                name=name,
                resource_pack=resource_pack,
                keep_resource_pack=keep_resource_pack,
            )
