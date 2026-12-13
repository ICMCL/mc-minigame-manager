import hashlib
import json
import re
import shutil
import stat
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import cast
from urllib.parse import quote, urlparse

from sqlalchemy import select
from sqlalchemy.orm import Session

from mc_manager.enums import MapSourceType, ResourceState
from mc_manager.errors import ConflictError, ValidationError
from mc_manager.models import MapRecord
from mc_manager.schemas import UpdateMapRequest
from mc_manager.services.archive import SafeZipExtractor
from mc_manager.services.server_properties import (
    PAPER_PERMISSION_PROPERTIES,
    update_server_properties,
)
from mc_manager.services.server_settings import apply_server_settings
from mc_manager.services.storage import Storage
from mc_manager.services.versions import read_data_version, required_java_major

SAFE_RESOURCE_NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")
RESOURCE_PACK_STORAGE_NAME = "resource-pack.zip"
RESOURCE_PACK_METADATA_NAME = "metadata.json"
PNG_SIGNATURE = b"\x89PNG\r\n\x1a\n"
MAX_MAP_ICON_BYTES = 4 * 1024 * 1024
MAX_MAP_DESCRIPTION_LENGTH = 2000
RESOURCE_PACK_PROPERTIES = {
    "resource-pack",
    "resource-pack-sha1",
    "resource-pack-id",
    "resource-pack-prompt",
    "require-resource-pack",
}


@dataclass(frozen=True, slots=True)
class ResourcePackImport:
    path: Path
    filename: str
    sha1: str
    sha256: str
    size_bytes: int
    required: bool
    prompt: str | None


class MapService:
    def __init__(
        self,
        storage: Storage,
        extractor: SafeZipExtractor,
        resource_pack_base_url: str | None = None,
    ) -> None:
        self.storage = storage
        self.extractor = extractor
        self.resource_pack_base_url = resource_pack_base_url

    @staticmethod
    def latest_reusable_paper_build(session: Session, mc_version: str) -> str | None:
        builds = session.scalars(
            select(MapRecord.paper_build).where(
                MapRecord.state == ResourceState.READY,
                MapRecord.mc_version == mc_version.strip(),
                MapRecord.paper_url.is_(None),
            )
        ).all()
        numeric_builds = [int(build) for build in builds if build.isdigit()]
        return str(max(numeric_builds)) if numeric_builds else None

    @staticmethod
    def _validate_runtime_metadata(
        *,
        mc_version: str,
        paper_build: str,
        java_major: int,
        paper_url: str | None,
        paper_sha256: str | None,
    ) -> None:
        if not mc_version.strip() or not paper_build.strip():
            raise ValidationError("runtime_metadata_required", "必须指定 MC 版本和 Paper build")
        try:
            expected_java_major = required_java_major(mc_version)
        except ValueError as error:
            raise ValidationError("mc_version_unsupported", str(error)) from error
        if java_major != expected_java_major:
            raise ValidationError(
                "java_version_mismatch",
                f"Minecraft {mc_version.strip()} 必须使用 Java {expected_java_major}",
            )
        if paper_sha256 is not None and (
            len(paper_sha256) != 64
            or any(character not in "0123456789abcdefABCDEF" for character in paper_sha256)
        ):
            raise ValidationError("paper_sha256_invalid", "Paper SHA-256 格式错误")
        if bool(paper_url) != bool(paper_sha256):
            raise ValidationError(
                "paper_artifact_incomplete", "paper_url 和 paper_sha256 必须同时提供"
            )

    @staticmethod
    def normalize_description(value: str | None) -> str | None:
        if value is None:
            return None
        cleaned = value.strip()
        if not cleaned:
            return None
        if len(cleaned) > MAX_MAP_DESCRIPTION_LENGTH:
            raise ValidationError(
                "map_description_too_long",
                f"地图简介不能超过 {MAX_MAP_DESCRIPTION_LENGTH} 个字符",
            )
        return cleaned

    def prepare_import(
        self,
        session: Session,
        *,
        name: str,
        mc_version: str,
        paper_build: str,
        java_major: int,
        paper_url: str | None,
        paper_sha256: str | None,
        idempotency_key: str | None,
        request_hash: str,
        source_type: MapSourceType = MapSourceType.UPLOADED,
        server_settings: Mapping[str, object] | None = None,
        description: str | None = None,
    ) -> MapRecord:
        if not name.strip():
            raise ValidationError("name_required", "地图名称不能为空")
        normalized_description = self.normalize_description(description)
        self._validate_runtime_metadata(
            mc_version=mc_version,
            paper_build=paper_build,
            java_major=java_major,
            paper_url=paper_url,
            paper_sha256=paper_sha256,
        )

        extra_metadata: dict[str, object] = {}
        if normalized_description is not None:
            extra_metadata["description"] = normalized_description

        record = MapRecord(
            state=ResourceState.PREPARING,
            name=name.strip(),
            source_type=source_type,
            mc_version=mc_version.strip(),
            paper_build=paper_build.strip(),
            java_major=java_major,
            paper_url=paper_url,
            paper_sha256=paper_sha256.lower() if paper_sha256 else None,
            relative_path="pending",
            import_idempotency_key=idempotency_key,
            import_request_hash=request_hash,
            extra_metadata=extra_metadata,
            server_settings=dict(server_settings or {}),
        )
        session.add(record)
        session.flush()
        record.relative_path = f"maps/{record.map_id}"
        return record

    def _stage_uploaded_archive(
        self,
        archive_path: Path,
        staging: Path,
        record: MapRecord,
        resource_pack: ResourcePackImport | None,
    ) -> tuple[Path, ResourcePackImport | None, bool]:
        self.extractor.extract(archive_path, staging)
        self._unwrap_single_root(staging)
        self.extractor.validate_map_layout(staging)
        bundled = staging / "resources.zip"
        had_bundled = bundled.is_file()
        self._normalize_server_root(staging)
        apply_server_settings(staging / "server.properties", record.server_settings)
        if had_bundled and not bundled.is_file():
            bundled = staging / "world" / "resources.zip"
        if resource_pack is None and bundled.is_file():
            return bundled, self._resource_pack_import(bundled), True
        return bundled, resource_pack, False

    def publish_import(
        self,
        session: Session,
        record: MapRecord,
        *,
        archive_path: Path,
        resource_pack: ResourcePackImport | None = None,
    ) -> MapRecord:
        destination = self.storage.resolve(record.relative_path)
        staging = self.storage.staging_path(f"upload-map-{record.map_id}")
        try:
            bundled, selected_pack, using_bundled = self._stage_uploaded_archive(
                archive_path, staging, record, resource_pack
            )
            record.data_version = read_data_version(staging)
            resource_pack_metadata = self._install_resource_pack(
                staging, record.map_id, selected_pack, using_bundled=using_bundled
            )
            bundled.unlink(missing_ok=True)
            record.content_sha256, _ = self.storage.tree_digest(staging)
            record.extra_metadata = {
                **record.extra_metadata,
                "resource_pack": resource_pack_metadata,
            }
            self.storage.copy_tree_atomic(
                staging, destination, prefix=f"publish-map-{record.map_id}"
            )
            shutil.rmtree(staging, ignore_errors=True)
            record.state = ResourceState.READY
            session.flush()
            return record
        except Exception:
            record.state = ResourceState.FAILED
            shutil.rmtree(staging, ignore_errors=True)
            shutil.rmtree(destination, ignore_errors=True)
            raise

    def publish_generated(self, session: Session, record: MapRecord) -> MapRecord:
        destination = self.storage.resolve(record.relative_path)
        staging = self.storage.staging_path(f"generate-map-{record.map_id}")
        try:
            staging.mkdir(mode=0o770, parents=True)
            apply_server_settings(
                staging / "server.properties",
                record.server_settings,
                forced={
                    **PAPER_PERMISSION_PROPERTIES,
                    "level-name": "world",
                    "server-port": "25565",
                },
            )
            digest, _ = self.storage.tree_digest(staging)
            record.content_sha256 = digest
            self.storage.copy_tree_atomic(
                staging,
                destination,
                prefix=f"publish-generated-map-{record.map_id}",
            )
            shutil.rmtree(staging, ignore_errors=True)
            record.state = ResourceState.READY
            session.flush()
            return record
        except Exception:
            record.state = ResourceState.FAILED
            shutil.rmtree(staging, ignore_errors=True)
            shutil.rmtree(destination, ignore_errors=True)
            raise

    def replace_import(
        self,
        session: Session,
        record: MapRecord,
        *,
        archive_path: Path,
        mc_version: str,
        paper_build: str,
        java_major: int,
        paper_url: str | None,
        paper_sha256: str | None,
        name: str | None = None,
        resource_pack: ResourcePackImport | None = None,
        keep_resource_pack: bool = True,
    ) -> MapRecord:
        if record.state != ResourceState.READY:
            raise ConflictError("map_not_ready", "地图尚未准备完成, 不能覆盖")
        if record.source_type != MapSourceType.UPLOADED:
            raise ValidationError("map_not_uploaded", "自然生成模板不支持上传覆盖地图文件")
        if name is not None and not name.strip():
            raise ValidationError("name_required", "地图名称不能为空")
        self._validate_runtime_metadata(
            mc_version=mc_version,
            paper_build=paper_build,
            java_major=java_major,
            paper_url=paper_url,
            paper_sha256=paper_sha256,
        )

        destination = self.storage.resolve(record.relative_path)
        staging = self.storage.staging_path(f"replace-map-{record.map_id}")
        try:
            bundled, selected_pack, using_bundled = self._stage_uploaded_archive(
                archive_path, staging, record, resource_pack
            )
            data_version = read_data_version(staging)
            if selected_pack is not None:
                resource_pack_metadata = self._install_resource_pack(
                    staging, record.map_id, selected_pack, using_bundled=using_bundled
                )
            elif keep_resource_pack and record.resource_pack is not None:
                resource_pack_metadata = self._preserve_resource_pack(
                    staging, destination, record
                )
            else:
                resource_pack_metadata = None
            bundled.unlink(missing_ok=True)
            digest, _ = self.storage.tree_digest(staging)

            with self.storage.replace_tree_transaction(
                staging,
                destination,
                prefix=f"replace-map-{record.map_id}",
            ):
                if name is not None:
                    record.name = name.strip()
                record.mc_version = mc_version.strip()
                record.data_version = data_version
                record.paper_build = paper_build.strip()
                record.java_major = java_major
                record.paper_url = paper_url
                record.paper_sha256 = paper_sha256.lower() if paper_sha256 else None
                record.content_sha256 = digest
                record.extra_metadata = {
                    **record.extra_metadata,
                    "resource_pack": resource_pack_metadata,
                }
                try:
                    session.commit()
                except Exception:
                    session.rollback()
                    raise
            return record
        finally:
            shutil.rmtree(staging, ignore_errors=True)

    def _preserve_resource_pack(
        self,
        staging: Path,
        existing_destination: Path,
        record: MapRecord,
    ) -> dict[str, object] | None:
        existing_metadata = record.resource_pack
        existing_file = (
            existing_destination
            / ".mc-manager-resources"
            / RESOURCE_PACK_STORAGE_NAME
        )
        if existing_metadata is None or not existing_file.is_file():
            return None
        imported = self._resource_pack_import(existing_file)
        filename = str(existing_metadata.get("filename", "resources.zip"))
        if not SAFE_RESOURCE_NAME.fullmatch(filename):
            filename = "resources.zip"
        required = bool(existing_metadata.get("required", False))
        raw_prompt = existing_metadata.get("prompt")
        prompt = str(raw_prompt) if isinstance(raw_prompt, str) and raw_prompt else None
        preserved = ResourcePackImport(
            path=existing_file,
            filename=filename,
            sha1=imported.sha1,
            sha256=imported.sha256,
            size_bytes=imported.size_bytes,
            required=required,
            prompt=prompt,
        )
        if self.resource_pack_base_url is not None:
            return self._install_resource_pack(staging, record.map_id, preserved)
        metadata = dict(existing_metadata)
        resource_directory = staging / ".mc-manager-resources"
        resource_directory.mkdir(mode=0o750, exist_ok=True)
        shutil.copy2(existing_file, resource_directory / RESOURCE_PACK_STORAGE_NAME)
        self._write_resource_pack_metadata(staging, metadata)
        return metadata

    def update_map(
        self, session: Session, record: MapRecord, request: UpdateMapRequest
    ) -> MapRecord:
        if record.state != ResourceState.READY:
            raise ConflictError("map_not_ready", "地图尚未准备完成, 不能编辑")
        fields = request.model_fields_set
        pack_changed = bool(fields & {"resource_pack_required", "resource_pack_prompt"})
        if pack_changed and record.resource_pack is None:
            raise ValidationError("resource_pack_missing", "地图没有资源包")
        directory = self.storage.resolve(record.relative_path)
        properties_path = directory / "server.properties"
        metadata_path = directory / ".mc-manager-resources" / RESOURCE_PACK_METADATA_NAME
        paths: list[Path] = []
        if request.server_settings is not None or pack_changed:
            paths.append(properties_path)
        if pack_changed:
            paths.append(metadata_path)
        originals = {path: path.read_bytes() if path.exists() else None for path in paths}
        try:
            if request.name is not None:
                record.name = request.name
            if "description" in fields:
                updated_metadata = dict(record.extra_metadata)
                normalized_description = self.normalize_description(request.description)
                if normalized_description is None:
                    updated_metadata.pop("description", None)
                else:
                    updated_metadata["description"] = normalized_description
                record.extra_metadata = updated_metadata
            if request.server_settings is not None:
                settings = request.server_settings.model_dump(mode="json", exclude_none=True)
                apply_server_settings(properties_path, settings, inherited=record.server_settings)
                record.server_settings = settings
            if pack_changed:
                metadata = dict(record.resource_pack or {})
                if "resource_pack_required" in fields:
                    metadata["required"] = request.resource_pack_required
                if "resource_pack_prompt" in fields:
                    metadata["prompt"] = request.resource_pack_prompt or None
                self._write_resource_pack_metadata(directory, metadata)
                record.extra_metadata = {**record.extra_metadata, "resource_pack": metadata}
            if paths:
                record.content_sha256, _ = self.storage.tree_digest(directory)
            session.commit()
            return record
        except Exception:
            session.rollback()
            for path, original in originals.items():
                if original is None:
                    path.unlink(missing_ok=True)
                else:
                    path.write_bytes(original)
            raise

    @staticmethod
    def _read_level_name(map_directory: Path) -> str | None:
        properties_path = map_directory / "server.properties"
        try:
            if not properties_path.is_file() or properties_path.is_symlink():
                return None
            for line in properties_path.read_text(
                encoding="utf-8", errors="replace"
            ).splitlines():
                if line and not line.lstrip().startswith("#") and "=" in line:
                    key, value = line.split("=", 1)
                    if key.strip() == "level-name":
                        candidate = value.strip()
                        if (
                            candidate
                            and candidate not in {".", ".."}
                            and "/" not in candidate
                            and "\\" not in candidate
                        ):
                            return candidate
                        return None
        except OSError:
            return None
        return None

    @staticmethod
    def _is_valid_png(candidate: Path, root: Path) -> bool:
        try:
            resolved_root = root.resolve()
            current = candidate
            while current != root:
                if current.is_symlink():
                    return False
                current = current.parent
            info = candidate.lstat()
            if not stat.S_ISREG(info.st_mode):
                return False
            if info.st_size < len(PNG_SIGNATURE) or info.st_size > MAX_MAP_ICON_BYTES:
                return False
            if not candidate.resolve().is_relative_to(resolved_root):
                return False
            with candidate.open("rb") as handle:
                return handle.read(len(PNG_SIGNATURE)) == PNG_SIGNATURE
        except OSError:
            return False

    def find_icon(self, record: MapRecord) -> Path | None:
        if record.state != ResourceState.READY:
            return None
        try:
            map_directory = self.storage.resolve(record.relative_path)
            if not map_directory.is_dir():
                return None
        except (ValidationError, OSError):
            return None

        candidates: list[Path] = []
        level_name = self._read_level_name(map_directory)
        if level_name:
            candidates.append(map_directory / level_name / "icon.png")
        candidates.extend(
            (
                map_directory / "world" / "icon.png",
                map_directory / "server-icon.png",
                map_directory / "icon.png",
            )
        )
        seen: set[Path] = set()
        for candidate in candidates:
            if candidate in seen:
                continue
            seen.add(candidate)
            if self._is_valid_png(candidate, map_directory):
                return candidate
        return None

    @staticmethod
    def _unwrap_single_root(staging: Path) -> None:
        children = list(staging.iterdir())
        if len(children) != 1 or not children[0].is_dir():
            return
        wrapper = children[0]
        if not any(item.name == "level.dat" for item in wrapper.rglob("level.dat")):
            return
        temporary = staging.with_name(f"{staging.name}-unwrap")
        wrapper.rename(temporary)
        staging.rmdir()
        temporary.rename(staging)

    @staticmethod
    def _normalize_server_root(staging: Path) -> None:
        root_level = staging / "level.dat"
        if root_level.is_file():
            world = staging / "world"
            if world.exists():
                raise ValidationError(
                    "ambiguous_world_root",
                    "压缩包根目录同时包含 level.dat 和 world 目录, 世界目录结构冲突",
                )
            children = list(staging.iterdir())
            world.mkdir()
            for child in children:
                child.rename(world / child.name)
            level_name = "world"
        else:
            level_files = sorted(
                staging.rglob("level.dat"),
                key=lambda path: (len(path.parts), path.as_posix()),
            )
            if not level_files:
                raise ValidationError("invalid_map", "地图中未找到可启动世界")
            relative_parent = level_files[0].parent.relative_to(staging)
            if len(relative_parent.parts) != 1:
                raise ValidationError(
                    "ambiguous_world_root", "level.dat 必须位于地图根目录或一级世界目录"
                )
            level_name = relative_parent.as_posix()

        update_server_properties(
            staging / "server.properties",
            {
                **PAPER_PERMISSION_PROPERTIES,
                "level-name": level_name,
                "server-port": "25565",
            },
            remove=RESOURCE_PACK_PROPERTIES,
        )

    def _install_resource_pack(
        self,
        staging: Path,
        map_id: int,
        resource_pack: ResourcePackImport | None,
        *,
        using_bundled: bool = False,
    ) -> dict[str, object] | None:
        if resource_pack is None:
            return None
        try:
            metadata = self.describe_resource_pack(map_id, resource_pack)
        except ValidationError as error:
            if using_bundled:
                raise ValidationError(
                    error.code, f"地图内置的 resources.zip 无法导入: {error.message}"
                ) from error
            raise
        resource_directory = staging / ".mc-manager-resources"
        resource_directory.mkdir(mode=0o750, exist_ok=True)
        shutil.copy2(resource_pack.path, resource_directory / RESOURCE_PACK_STORAGE_NAME)
        self._write_resource_pack_metadata(staging, metadata)
        return metadata

    @staticmethod
    def _write_resource_pack_metadata(directory: Path, metadata: dict[str, object]) -> None:
        updates = {
            "resource-pack": str(metadata["url"]),
            "resource-pack-sha1": str(metadata["sha1"]),
            "require-resource-pack": str(metadata["required"]).lower(),
        }
        if metadata["prompt"]:
            updates["resource-pack-prompt"] = json.dumps(
                {"text": metadata["prompt"]}, ensure_ascii=False, separators=(",", ":")
            ).replace("\\", "\\\\")
        update_server_properties(
            directory / "server.properties", updates, remove={"resource-pack-prompt"}
        )
        (directory / ".mc-manager-resources" / RESOURCE_PACK_METADATA_NAME).write_text(
            json.dumps(metadata, ensure_ascii=False, sort_keys=True), encoding="utf-8"
        )

    def recover_resource_pack_metadata(
        self, map_id: int, map_directory: Path
    ) -> dict[str, object] | None:
        resource_directory = map_directory / ".mc-manager-resources"
        resource_pack = resource_directory / RESOURCE_PACK_STORAGE_NAME
        metadata_path = resource_directory / RESOURCE_PACK_METADATA_NAME
        if not resource_pack.exists() and not metadata_path.exists():
            return None
        if not resource_pack.is_file() or not metadata_path.is_file():
            raise ValidationError(
                "resource_pack_metadata_missing", "已发布地图的资源包元数据不完整"
            )
        try:
            decoded: object = json.loads(metadata_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as error:
            raise ValidationError(
                "resource_pack_metadata_invalid", "已发布地图的资源包元数据损坏"
            ) from error
        if not isinstance(decoded, dict):
            raise ValidationError(
                "resource_pack_metadata_invalid", "已发布地图的资源包元数据格式无效"
            )
        payload = cast(dict[str, object], decoded)
        filename = payload.get("filename")
        required = payload.get("required")
        prompt = payload.get("prompt")
        url = payload.get("url")
        parsed_url = urlparse(url) if isinstance(url, str) else None
        if (
            not isinstance(filename, str)
            or not SAFE_RESOURCE_NAME.fullmatch(filename)
            or not isinstance(required, bool)
            or (prompt is not None and not isinstance(prompt, str))
            or not isinstance(url, str)
            or parsed_url is None
            or parsed_url.scheme not in {"http", "https"}
        ):
            raise ValidationError(
                "resource_pack_metadata_invalid", "已发布地图的资源包元数据字段无效"
            )
        recovered = self._resource_pack_import(resource_pack)
        expected_url_suffix = (
            f"/resource-packs/maps/{map_id}/{recovered.sha1}/{quote(filename)}"
        )
        if not parsed_url.path.endswith(expected_url_suffix):
            raise ValidationError(
                "resource_pack_metadata_mismatch",
                "已发布地图的资源包下载地址与文件摘要不一致",
            )
        metadata: dict[str, object] = {
            "filename": filename,
            "sha1": recovered.sha1,
            "sha256": recovered.sha256,
            "size_bytes": recovered.size_bytes,
            "pack_format": self.extractor.validate_resource_pack(resource_pack),
            "required": required,
            "prompt": prompt,
            "url": url,
        }
        for key in ("sha1", "sha256", "size_bytes", "pack_format"):
            if payload.get(key) != metadata[key]:
                raise ValidationError(
                    "resource_pack_metadata_mismatch",
                    "已发布地图的资源包与恢复元数据不一致",
                )
        properties: dict[str, str] = {}
        properties_path = map_directory / "server.properties"
        for line in properties_path.read_text(
            encoding="utf-8", errors="replace"
        ).splitlines():
            if line and not line.lstrip().startswith("#") and "=" in line:
                key, value = line.split("=", 1)
                properties[key.strip()] = value.strip()
        expected_prompt = (
            json.dumps(
                {"text": prompt},
                ensure_ascii=False,
                separators=(",", ":"),
            ).replace("\\", "\\\\")
            if prompt
            else None
        )
        if (
            properties.get("resource-pack") != url
            or properties.get("resource-pack-sha1") != recovered.sha1
            or properties.get("require-resource-pack") != str(required).lower()
            or properties.get("resource-pack-prompt") != expected_prompt
        ):
            raise ValidationError(
                "resource_pack_properties_mismatch",
                "已发布地图的资源包配置与恢复元数据不一致",
            )
        return metadata

    @staticmethod
    def _resource_pack_import(path: Path) -> ResourcePackImport:
        sha1 = hashlib.sha1(usedforsecurity=False)
        sha256 = hashlib.sha256()
        with path.open("rb") as handle:
            while chunk := handle.read(1024 * 1024):
                sha1.update(chunk)
                sha256.update(chunk)
        return ResourcePackImport(
            path=path,
            filename="resources.zip",
            sha1=sha1.hexdigest(),
            sha256=sha256.hexdigest(),
            size_bytes=path.stat().st_size,
            required=False,
            prompt=None,
        )

    def describe_resource_pack(
        self, map_id: int, resource_pack: ResourcePackImport
    ) -> dict[str, object]:
        if self.resource_pack_base_url is None:
            raise ValidationError(
                "resource_pack_base_url_missing",
                "后端未配置资源包公网地址, 暂时不能上传客户端资源包",
            )
        if not SAFE_RESOURCE_NAME.fullmatch(resource_pack.filename):
            raise ValidationError(
                "resource_pack_name_invalid", "客户端资源包文件名不安全"
            )
        pack_format = self.extractor.validate_resource_pack(resource_pack.path)
        public_url = (
            f"{self.resource_pack_base_url}/resource-packs/maps/{map_id}/"
            f"{resource_pack.sha1}/{quote(resource_pack.filename)}"
        )
        return {
            "filename": resource_pack.filename,
            "sha1": resource_pack.sha1,
            "sha256": resource_pack.sha256,
            "size_bytes": resource_pack.size_bytes,
            "pack_format": pack_format,
            "required": resource_pack.required,
            "prompt": resource_pack.prompt,
            "url": public_url,
        }
