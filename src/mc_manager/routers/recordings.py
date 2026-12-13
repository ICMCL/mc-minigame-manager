from __future__ import annotations

import json
from pathlib import Path
from typing import Annotated, Any

from fastapi import APIRouter, Body, Request, Response
from fastapi.responses import FileResponse, StreamingResponse
from sqlalchemy import select

from mc_manager.errors import NotFoundError, ValidationError
from mc_manager.models import GameRecord, RecordingRecord
from mc_manager.routers.deps import (
    CtxDependency,
    SessionDependency,
    require_valid_ticket_if_present,
)
from mc_manager.schemas import (
    DownloadTicketRequest,
    DownloadTicketView,
    RecordingRunGroupView,
    RecordingView,
)
from mc_manager.services.recordings import sign_download_ticket, stream_zip_stored

router = APIRouter()


@router.get("/api/games/{game_id}/recordings", response_model=list[RecordingRunGroupView])
def list_game_recordings(game_id: int, session: SessionDependency) -> list[RecordingRunGroupView]:
    if session.get(GameRecord, game_id) is None:
        raise NotFoundError("game_not_found", "游戏不存在")
    records = list(
        session.scalars(
            select(RecordingRecord)
            .where(RecordingRecord.game_id == game_id, RecordingRecord.retained.is_(True))
            .order_by(RecordingRecord.created_at.desc(), RecordingRecord.recording_id.desc())
        ).all()
    )
    groups: dict[str, tuple[bool, list[RecordingRecord]]] = {}
    for rec in records:
        key = rec.run_id or f"unlinked-{rec.recording_id}"
        groups.setdefault(key, (rec.run_id is not None, []))[1].append(rec)
    return [
        RecordingRunGroupView(
            run_id=run_key,
            bundle_available=bundle_ok,
            created_at=items[0].created_at,
            clean_shutdown=all(item.clean_shutdown for item in items),
            voice_recorded=any(item.voice_recorded for item in items),
            total_size_bytes=sum(item.size_bytes for item in items),
            recordings=[RecordingView.model_validate(item) for item in items],
        )
        for run_key, (bundle_ok, items) in groups.items()
    ]


@router.post("/api/downloads/ticket", response_model=DownloadTicketView)
def create_download_ticket(
    request: Annotated[DownloadTicketRequest, Body()],
    ctx: CtxDependency,
    session: SessionDependency,
) -> DownloadTicketView:
    if request.resource_type == "recording":
        if request.recording_id is None:
            raise ValidationError("recording_id_required", "缺少 recording_id")
        exists = session.scalar(
            select(RecordingRecord.recording_id).where(
                RecordingRecord.game_id == request.game_id,
                RecordingRecord.recording_id == request.recording_id,
                RecordingRecord.retained.is_(True),
            )
        )
        if exists is None:
            raise NotFoundError("recording_not_found", "录像不存在")
        claims: dict[str, Any] = {
            "resource_type": "recording",
            "game_id": request.game_id,
            "recording_id": request.recording_id,
        }
        path = f"/api/games/{request.game_id}/recordings/{request.recording_id}/download"
    else:
        if not request.run_id:
            raise ValidationError("run_id_required", "缺少 run_id")
        exists = session.scalar(
            select(RecordingRecord.recording_id)
            .where(
                RecordingRecord.game_id == request.game_id,
                RecordingRecord.run_id == request.run_id,
                RecordingRecord.retained.is_(True),
            )
            .limit(1)
        )
        if exists is None:
            raise NotFoundError("recording_not_found", "该场次没有可下载录像")
        claims = {
            "resource_type": "recording_bundle",
            "game_id": request.game_id,
            "run_id": request.run_id,
        }
        path = f"/api/games/{request.game_id}/runs/{request.run_id}/recordings.zip"
    token, expires = sign_download_ticket(ctx.ticket_secret, claims)
    return DownloadTicketView(url=f"{path}?ticket={token}", expires_at=expires)


@router.get("/api/games/{game_id}/recordings/{recording_id}/download")
def download_recording(
    game_id: int,
    recording_id: int,
    request: Request,
    ctx: CtxDependency,
    session: SessionDependency,
) -> FileResponse:
    require_valid_ticket_if_present(ctx, request)
    rec = session.scalar(
        select(RecordingRecord).where(
            RecordingRecord.game_id == game_id,
            RecordingRecord.recording_id == recording_id,
            RecordingRecord.retained.is_(True),
        )
    )
    if rec is None:
        raise NotFoundError("recording_not_found", "录像不存在")
    path = ctx.storage.resolve(rec.relative_path)
    if not path.is_file() or path.is_symlink():
        raise NotFoundError("recording_file_missing", "录像文件不存在")
    return FileResponse(
        path,
        media_type="application/octet-stream",
        filename=rec.filename,
        headers={"X-Content-Type-Options": "nosniff"},
    )


@router.get("/api/games/{game_id}/runs/{run_id}/recordings.zip")
def download_run_recordings_bundle(
    game_id: int,
    run_id: str,
    request: Request,
    ctx: CtxDependency,
    session: SessionDependency,
) -> StreamingResponse:
    require_valid_ticket_if_present(ctx, request)
    records = list(
        session.scalars(
            select(RecordingRecord)
            .where(
                RecordingRecord.game_id == game_id,
                RecordingRecord.run_id == run_id,
                RecordingRecord.retained.is_(True),
            )
            .order_by(RecordingRecord.kind, RecordingRecord.recording_id)
        ).all()
    )
    if not records:
        raise NotFoundError("recording_not_found", "该场次没有可下载录像")
    entries: list[tuple[str, Path | bytes]] = []
    used_names: set[str] = set()
    for rec in records:
        file_path = ctx.storage.resolve(rec.relative_path)
        if not file_path.is_file() or file_path.is_symlink():
            continue
        prefix = "players" if rec.kind.value == "player" else "chunks"
        arcname = f"{prefix}/{rec.filename}"
        if arcname in used_names:
            arcname = f"{prefix}/{rec.recording_id}_{rec.filename}"
        used_names.add(arcname)
        entries.append((arcname, file_path))
    if not entries:
        raise NotFoundError("recording_file_missing", "录像文件已缺失")
    session_info = {
        "game_id": game_id,
        "run_id": run_id,
        "recordings": [
            {
                "recording_id": rec.recording_id,
                "kind": rec.kind.value,
                "format": rec.format.value,
                "target_name": rec.target_name,
                "duration_ms": rec.duration_ms,
                "size_bytes": rec.size_bytes,
                "filename": rec.filename,
            }
            for rec in records
        ],
    }
    meta_bytes = (json.dumps(session_info, ensure_ascii=False, indent=2) + "\n").encode()
    entries.append(("session_meta.json", meta_bytes))
    bundle_name = f"game-{game_id}-{run_id[:8]}-recordings.zip"
    return StreamingResponse(
        stream_zip_stored(entries),
        media_type="application/zip",
        headers={
            "Content-Disposition": f'attachment; filename="{bundle_name}"',
            "X-Content-Type-Options": "nosniff",
        },
    )


@router.delete("/api/games/{game_id}/recordings/{recording_id}", status_code=204)
def delete_recording(game_id: int, recording_id: int, session: SessionDependency) -> Response:
    rec = session.scalar(
        select(RecordingRecord).where(
            RecordingRecord.game_id == game_id,
            RecordingRecord.recording_id == recording_id,
            RecordingRecord.retained.is_(True),
        )
    )
    if rec is None:
        raise NotFoundError("recording_not_found", "录像不存在")
    rec.retained = False
    session.commit()
    return Response(status_code=204)
