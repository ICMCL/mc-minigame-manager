from __future__ import annotations

import base64
import hashlib
import hmac
import io
import json
import logging
import os
import shutil
import time
import uuid
import zipfile
from collections.abc import Iterator, Sequence
from contextlib import suppress
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, cast

from sqlalchemy import select
from sqlalchemy.orm import Session

from mc_manager.config import Settings
from mc_manager.enums import RecordingFormat, RecordingKind
from mc_manager.models import GameRecord, RecordingRecord, RunRecord
from mc_manager.schemas import RecordingChunkArea
from mc_manager.services.storage import Storage, atomic_write_text, sha256_file

logger = logging.getLogger(__name__)
REPLAY_EXTENSIONS = {".zip", ".flashback", ".mcpr"}
UUID_CHARS = set("0123456789abcdefABCDEF-")


def server_replay_config_path(game_path: Path) -> Path:
    return game_path / "config" / "server-replay" / "config.json"


def configure_server_replay(
    game_path: Path,
    *,
    game_name: str,
    voice_enabled: bool,
    recording_chunks: Sequence[RecordingChunkArea],
) -> Path:
    target = server_replay_config_path(game_path)
    target.parent.mkdir(parents=True, exist_ok=True)
    existing: dict[str, Any] = {}
    if target.is_file():
        try:
            loaded = json.loads(target.read_text(encoding="utf-8"))
            if isinstance(loaded, dict):
                existing = cast(dict[str, Any], loaded)
        except (OSError, json.JSONDecodeError):
            existing = {}

    chunks_payload = [
        {
            "name": area.name,
            "dimension": area.dimension,
            "from_x": min(area.from_x, area.to_x),
            "from_z": min(area.from_z, area.to_z),
            "to_x": max(area.from_x, area.to_x),
            "to_z": max(area.from_z, area.to_z),
        }
        for area in recording_chunks
    ]
    existing.update(
        {
            "default_encoding": "flashback",
            "world_name": game_name,
            "server_name": game_name,
            "chunk_recording_path": "/recordings/chunks",
            "player_recording_path": "/recordings/players",
            "player_recording_name": "{username}_{uuid}",
            "automatically_record": True,
            "player_predicate": {"type": "all"},
            "record_hotbar": True,
            "record_voice_chat": voice_enabled,
            "include_resource_packs": True,
            "recover_unsaved_replays": True,
            "chunks": chunks_payload,
        }
    )
    atomic_write_text(
        target,
        json.dumps(existing, ensure_ascii=False, indent=2) + "\n",
        mode=0o640,
    )
    return target


def disable_server_replay(game_path: Path) -> None:
    target = server_replay_config_path(game_path)
    if not target.is_file():
        return
    try:
        loaded = json.loads(target.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return
    if not isinstance(loaded, dict):
        return
    loaded["automatically_record"] = False
    atomic_write_text(
        target,
        json.dumps(loaded, ensure_ascii=False, indent=2) + "\n",
        mode=0o640,
    )


def _parse_replay_metadata(archive_path: Path) -> tuple[RecordingFormat, int | None]:
    default_format = (
        RecordingFormat.REPLAY_MOD
        if archive_path.suffix.lower() == ".mcpr"
        else RecordingFormat.FLASHBACK
    )
    try:
        with zipfile.ZipFile(archive_path, "r") as bundle:
            names = set(bundle.namelist())
            if "metadata.json" in names:
                raw = bundle.read("metadata.json")
                doc = json.loads(raw.decode("utf-8"))
                if isinstance(doc, dict):
                    ticks = doc.get("total_ticks")
                    if isinstance(ticks, int) and ticks >= 0:
                        return RecordingFormat.FLASHBACK, ticks * 50
                    duration = doc.get("duration")
                    if isinstance(duration, int) and duration >= 0:
                        return RecordingFormat.FLASHBACK, duration
                return RecordingFormat.FLASHBACK, None
            if "metaData.json" in names:
                raw = bundle.read("metaData.json")
                doc = json.loads(raw.decode("utf-8"))
                if isinstance(doc, dict):
                    duration = doc.get("duration")
                    if isinstance(duration, int) and duration >= 0:
                        return RecordingFormat.REPLAY_MOD, duration
                return RecordingFormat.REPLAY_MOD, None
    except (OSError, zipfile.BadZipFile, UnicodeDecodeError, json.JSONDecodeError):
        pass
    return default_format, None


def _extract_target_and_uuid(
    kind: RecordingKind, file_path: Path, category_root: Path
) -> tuple[str, str | None]:
    relative = file_path.relative_to(category_root)
    parent_label = relative.parts[0] if len(relative.parts) > 1 else file_path.stem
    if kind == RecordingKind.CHUNK:
        return parent_label[:128], None
    # ServerReplay player_recording_name is "{username}_{uuid}"
    if "_" in parent_label:
        maybe_name, maybe_uuid = parent_label.rsplit("_", 1)
        if len(maybe_uuid) in {32, 36} and set(maybe_uuid) <= UUID_CHARS:
            return (maybe_name or parent_label)[:128], maybe_uuid[:36]
    if len(parent_label) in {32, 36} and set(parent_label) <= UUID_CHARS:
        return parent_label[:128], parent_label[:36]
    return parent_label[:128], None


def _rescue_unsaved_replay_dir(directory: Path) -> Path | None:
    if directory.is_symlink() or not directory.is_dir():
        return None
    has_markers = (directory / "metadata.json").is_file() or (
        directory / "chunk_caches"
    ).is_dir() or any(
        child.is_file() and child.suffix in {".bin", ".json"} for child in directory.iterdir()
    )
    if not has_markers:
        return None
    target_zip = directory.parent / f"{directory.name}.zip"
    if target_zip.exists():
        return target_zip
    temporary = directory.with_name(f".rescue-{uuid.uuid4().hex}.tmp")
    try:
        with zipfile.ZipFile(temporary, "w", compression=zipfile.ZIP_DEFLATED) as archive:
            for item in sorted(directory.rglob("*")):
                if item.is_symlink() or not item.is_file():
                    continue
                archive.write(item, item.relative_to(directory).as_posix())
        os.chmod(temporary, 0o640)
        os.replace(temporary, target_zip)
        shutil.rmtree(directory, ignore_errors=True)
        return target_zip
    except OSError:
        logger.warning("Unable to rescue unsaved replay directory %s", directory)
        return None
    finally:
        if temporary.exists():
            temporary.unlink()


class RecordingService:
    def __init__(self, settings: Settings, storage: Storage) -> None:
        self.settings = settings
        self.storage = storage

    def run_directory(self, game_id: int, run_id: str) -> Path:
        return self.settings.recording_root / str(game_id) / run_id

    def prepare_run_directory(self, game_id: int, run_id: str) -> Path:
        run_dir = self.run_directory(game_id, run_id)
        for path in (run_dir, run_dir / "players", run_dir / "chunks"):
            path.mkdir(parents=True, exist_ok=True)
            with suppress(OSError):
                os.chmod(path, 0o750)
        return run_dir

    def finalize_run(
        self,
        session: Session,
        game: GameRecord,
        run: RunRecord,
        *,
        clean_shutdown: bool,
        voice_recorded: bool,
    ) -> list[RecordingRecord]:
        run_dir = self.run_directory(game.game_id, run.run_id)
        if not run_dir.is_dir():
            return []

        # Clear ServerReplay's stale recovery pointer so future runs stay clean.
        game_path = self.storage.resolve(game.relative_path)
        stale_tracker = game_path / "config" / "server-replay" / "recordings.json"
        if stale_tracker.is_file() and not stale_tracker.is_symlink():
            stale_tracker.unlink(missing_ok=True)

        created: list[RecordingRecord] = []
        for kind, subdir_name in (
            (RecordingKind.PLAYER, "players"),
            (RecordingKind.CHUNK, "chunks"),
        ):
            category_root = run_dir / subdir_name
            if not category_root.is_dir() or category_root.is_symlink():
                continue
            # Rescue any unfinished replay directories left by an unclean exit.
            for candidate_dir in sorted(category_root.rglob("*")):
                if (
                    candidate_dir.is_dir()
                    and not candidate_dir.is_symlink()
                    and candidate_dir.name != "chunk_caches"
                    and (
                        (candidate_dir / "metadata.json").is_file()
                        or (candidate_dir / "chunk_caches").is_dir()
                    )
                ):
                    _rescue_unsaved_replay_dir(candidate_dir)

            for file_path in sorted(category_root.rglob("*")):
                if (
                    file_path.is_symlink()
                    or not file_path.is_file()
                    or file_path.name.startswith(".")
                    or file_path.suffix.lower() not in REPLAY_EXTENSIONS
                ):
                    continue
                size_bytes = file_path.stat().st_size
                if size_bytes <= 0:
                    continue
                with suppress(OSError):
                    os.chmod(file_path, 0o640)
                relative_path = file_path.relative_to(self.settings.storage_root).as_posix()
                existing = session.scalar(
                    select(RecordingRecord).where(
                        RecordingRecord.relative_path == relative_path
                    )
                )
                if existing is not None:
                    continue
                target_name, player_uuid = _extract_target_and_uuid(
                    kind, file_path, category_root
                )
                replay_format, duration_ms = _parse_replay_metadata(file_path)
                sha256 = sha256_file(file_path)
                download_name = f"{target_name}_{file_path.name}"[:255]
                record = RecordingRecord(
                    game_id=game.game_id,
                    run_id=run.run_id,
                    kind=kind,
                    format=replay_format,
                    target_name=target_name,
                    player_uuid=player_uuid,
                    mc_version=game.map.mc_version,
                    voice_recorded=voice_recorded,
                    duration_ms=duration_ms,
                    size_bytes=size_bytes,
                    sha256=sha256,
                    filename=download_name,
                    relative_path=relative_path,
                    clean_shutdown=clean_shutdown,
                    retained=True,
                )
                session.add(record)
                created.append(record)

        if created:
            session.flush()
        elif not any(
            entry.is_file() or entry.is_symlink() for entry in run_dir.rglob("*")
        ):
            shutil.rmtree(run_dir, ignore_errors=True)
        return created

    def collect_garbage(self, session: Session) -> int:
        records = list(
            session.scalars(
                select(RecordingRecord).where(RecordingRecord.retained.is_(False))
            ).all()
        )
        removed = 0
        for record in records:
            path = self.storage.resolve(record.relative_path)
            if path.exists() or path.is_symlink():
                path.unlink(missing_ok=True)
            if path.exists():
                continue
            parent = path.parent
            while parent != self.settings.recording_root and parent.is_dir():
                if any(parent.iterdir()):
                    break
                parent.rmdir()
                parent = parent.parent
            if record.run_id:
                run_dir = self.run_directory(record.game_id, record.run_id)
                if run_dir.is_dir() and not any(
                    p.is_file() or p.is_symlink() for p in run_dir.rglob("*")
                ):
                    shutil.rmtree(run_dir, ignore_errors=True)
                    game_dir = self.settings.recording_root / str(record.game_id)
                    if game_dir.is_dir() and not any(game_dir.iterdir()):
                        game_dir.rmdir()
            session.delete(record)
            removed += 1
        session.flush()
        return removed


class _StreamZipSink(io.RawIOBase):
    def __init__(self) -> None:
        self.pending: list[bytes] = []

    def writable(self) -> bool:
        return True

    def seekable(self) -> bool:
        return False

    def write(self, b: Any) -> int:
        data = bytes(b)
        self.pending.append(data)
        return len(data)

    def drain(self) -> list[bytes]:
        chunks = self.pending
        self.pending = []
        return chunks


def stream_zip_stored(
    entries: Sequence[tuple[str, Path | bytes]], *, force_zip64: bool = False
) -> Iterator[bytes]:
    """Stream a standard ZIP_STORED archive (with ZIP64) using stdlib zipfile."""
    sink = _StreamZipSink()
    with zipfile.ZipFile(
        cast(Any, sink), "w", compression=zipfile.ZIP_STORED, allowZip64=True
    ) as archive:
        for arcname, source in entries:
            info = zipfile.ZipInfo(arcname, time.localtime()[:6])
            info.compress_type = zipfile.ZIP_STORED
            if isinstance(source, bytes):
                archive.writestr(info, source)
                yield from sink.drain()
            else:
                with (
                    archive.open(info, "w", force_zip64=force_zip64) as dest,
                    source.open("rb") as src,
                ):
                    while chunk := src.read(65536):
                        dest.write(chunk)
                        yield from sink.drain()
                yield from sink.drain()
    yield from sink.drain()


def sign_download_ticket(
    secret: bytes, payload: dict[str, Any], ttl_seconds: int = 60
) -> tuple[str, datetime]:
    expires = int(time.time()) + ttl_seconds
    body = dict(payload)
    body["exp"] = expires
    encoded = base64.urlsafe_b64encode(
        json.dumps(body, sort_keys=True, separators=(",", ":")).encode("utf-8")
    ).decode("ascii")
    signature = hmac.new(secret, encoded.encode("ascii"), hashlib.sha256).hexdigest()
    return f"{encoded}.{signature}", datetime.fromtimestamp(expires, tz=UTC)


def verify_download_ticket(secret: bytes, token: str) -> dict[str, Any] | None:
    if "." not in token:
        return None
    encoded, signature = token.rsplit(".", 1)
    try:
        encoded_bytes = encoded.encode("ascii")
        signature_bytes = signature.encode("ascii")
        expected_bytes = hmac.new(secret, encoded_bytes, hashlib.sha256).hexdigest().encode("ascii")
        if not hmac.compare_digest(signature_bytes, expected_bytes):
            return None
        decoded = json.loads(base64.urlsafe_b64decode(encoded_bytes).decode("utf-8"))
    except (ValueError, UnicodeError, TypeError):
        return None
    if not isinstance(decoded, dict):
        return None
    exp = decoded.get("exp")
    if not isinstance(exp, int) or exp < int(time.time()):
        return None
    return cast(dict[str, Any], decoded)
