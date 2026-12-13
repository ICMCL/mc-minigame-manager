from __future__ import annotations

import hashlib
import re
import shutil
from collections.abc import Callable, Generator, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Annotated, Any, BinaryIO, TypeAlias, cast

from anyio import to_thread
from fastapi import Depends, Header, Request
from sqlalchemy.orm import Session
from starlette.datastructures import UploadFile

from mc_manager.config import Settings
from mc_manager.db import Database
from mc_manager.errors import ManagerError, ValidationError
from mc_manager.services.maps import MapService
from mc_manager.services.modrinth import ModrinthClient
from mc_manager.services.recordings import verify_download_ticket
from mc_manager.services.storage import Storage
from mc_manager.services.tasks import TaskService
from mc_manager.services.uploads import ChunkedUploadStore

RECORDING_DOWNLOAD_RE = re.compile(r"^/api/games/(\d+)/recordings/(\d+)/download$")
RECORDING_BUNDLE_RE = re.compile(r"^/api/games/(\d+)/runs/([^/]+)/recordings\.zip$")


@dataclass
class AppContext:
    settings: Settings
    database: Database
    storage: Storage
    tasks: TaskService
    maps: MapService
    chunked_uploads: ChunkedUploadStore
    modrinth: ModrinthClient
    ticket_secret: bytes
    resolve_latest_paper_build: Callable[..., str]
    version_cache: tuple[float, list[tuple[str, int]]] | None = field(default=None)
    core_version_cache: tuple[float, list[tuple[str, int, bool, bool]]] | None = field(default=None)


def get_ctx(request: Request) -> AppContext:
    return cast(AppContext, request.app.state.ctx)


def get_session(request: Request) -> Generator[Session, None, None]:
    database = cast(Database, request.app.state.database)
    yield from database.session_dependency()


CtxDependency: TypeAlias = Annotated[AppContext, Depends(get_ctx)]
SessionDependency: TypeAlias = Annotated[Session, Depends(get_session)]
IdempotencyKey: TypeAlias = Annotated[str | None, Header(alias="Idempotency-Key")]


def ticket_matches_download_path(secret: bytes, path: str, ticket: str) -> bool:
    claims = verify_download_ticket(secret, ticket)
    if claims is None:
        return False
    rec_match = RECORDING_DOWNLOAD_RE.fullmatch(path)
    if rec_match is not None:
        return (
            claims.get("resource_type") == "recording"
            and claims.get("game_id") == int(rec_match.group(1))
            and claims.get("recording_id") == int(rec_match.group(2))
        )
    bundle_match = RECORDING_BUNDLE_RE.fullmatch(path)
    if bundle_match is not None:
        return (
            claims.get("resource_type") == "recording_bundle"
            and claims.get("game_id") == int(bundle_match.group(1))
            and claims.get("run_id") == bundle_match.group(2)
        )
    return False


def require_valid_ticket_if_present(ctx: AppContext, request: Request) -> None:
    ticket = request.query_params.get("ticket")
    if ticket is not None and not ticket_matches_download_path(
        ctx.ticket_secret, request.url.path, ticket
    ):
        raise ManagerError(401, "invalid_download_ticket", "下载链接已失效或签名无效")


def save_upload_file(source: BinaryIO, destination: Path, limit: int) -> tuple[str, str]:
    written = 0
    sha256 = hashlib.sha256()
    sha1 = hashlib.sha1(usedforsecurity=False)
    source.seek(0)
    with destination.open("xb") as output:
        while chunk := source.read(1024 * 1024):
            written += len(chunk)
            if written > limit:
                raise ValidationError("upload_too_large", "上传内容超过大小限制")
            output.write(chunk)
            sha256.update(chunk)
            sha1.update(chunk)
    return sha256.hexdigest(), sha1.hexdigest()


async def save_upload(upload: UploadFile, destination: Path, limit: int) -> tuple[str, str]:
    return await to_thread.run_sync(save_upload_file, upload.file, destination, limit)


def file_digests(path: Path) -> tuple[str, str]:
    sha256 = hashlib.sha256()
    sha1 = hashlib.sha1(usedforsecurity=False)
    with path.open("rb") as source:
        while chunk := source.read(1024 * 1024):
            sha256.update(chunk)
            sha1.update(chunk)
    return sha256.hexdigest(), sha1.hexdigest()


def remove_tree(path: Path) -> None:
    shutil.rmtree(path, ignore_errors=True)


def parse_form_bool(value: str | None, default: bool) -> bool:
    if value is None or not value.strip():
        return default
    normalized = value.strip().lower()
    if normalized in {"1", "true", "yes", "on"}:
        return True
    if normalized in {"0", "false", "no", "off"}:
        return False
    raise ValidationError("invalid_boolean", f"无效的布尔值: {value}")


def format_validation_errors(errors: Sequence[Any], fallback: str) -> str:
    if not errors or not isinstance(errors[0], dict):
        return fallback
    first = cast(dict[str, object], errors[0])
    msg = str(first.get("msg") or "").strip().removeprefix("Value error, ").strip()
    if not msg:
        return fallback
    raw_loc = first.get("loc")
    loc = (
        [
            part
            for p in cast(Sequence[object], raw_loc)
            if (part := str(p)) not in {"body", "query", "path", "header"}
        ]
        if isinstance(raw_loc, Sequence) and not isinstance(raw_loc, (str, bytes))
        else []
    )
    return (
        f"{fallback} ({'.'.join(loc)}: {msg})"
        if loc and not any("\u4e00" <= c <= "\u9fff" for c in msg)
        else msg
    )
