from __future__ import annotations

import json
import logging
import math
import os
import re
import shutil
import uuid
import zipfile
from collections.abc import Iterable
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

from ruamel.yaml import YAML
from ruamel.yaml.error import YAMLError

from mc_manager.enums import MapSourceType, ServerCore
from mc_manager.errors import ValidationError
from mc_manager.schemas import GameAddonConfig, ManagedAddonCatalogItem
from mc_manager.services.archive import open_zip_archive, read_zip_member, validate_zip_entry
from mc_manager.services.storage import atomic_write_text
from mc_manager.services.versions import (
    paper_bundles_spark,
    supports_fabric,
    supports_server_replay,
    supports_voice_chat,
    version_at_least,
)

logger = logging.getLogger(__name__)

MANAGED_JAR_PREFIX = "__mcm_"
MANAGED_MANIFEST_NAME = ".mc-manager-addons.json"
MAX_JAR_METADATA_BYTES = 1024 * 1024
SAFE_SLUG = re.compile(r"[^a-z0-9_-]+")
MEMORY_SPEC = re.compile(r"^(\d+)([mMgG])$")

FABRIC_API_ID = "P7dR8mSH"
FABRIC_KOTLIN_ID = "Ha28R6CL"
VIABACKWARDS_ID = "NpvuJQoq"
VIAFABRIC_ID = "YlKdE5VK"
SERVER_REPLAY_ID = "qCvSZ8ra"
VOICE_CHAT_ID = "9eGKb6K1"


def parse_memory_bytes(spec: str) -> int:
    match = MEMORY_SPEC.fullmatch(spec.strip())
    if match is None or int(match.group(1)) <= 0:
        raise ValidationError("invalid_memory_spec", f"无效的内存配额格式: {spec}")
    return int(match.group(1)) * (1024**3 if match.group(2).lower() == "g" else 1024**2)


def compute_jvm_heap_mb(container_memory: str) -> int:
    return max(512, math.floor((parse_memory_bytes(container_memory) // 1024**2) * 0.80))


def validate_memory_override(memory_override: str | None, *, max_container_memory: str) -> None:
    if memory_override is None:
        return
    requested = parse_memory_bytes(memory_override)
    if requested < 512 * 1024**2:
        raise ValidationError("memory_too_small", "容器内存不能小于 512m")
    if requested > parse_memory_bytes(max_container_memory):
        raise ValidationError(
            "memory_exceeds_limit", f"容器内存不能超过上限 {max_container_memory}"
        )


def resolve_effective_memory(
    addon_config: GameAddonConfig,
    *,
    default_memory: str,
    recording_memory: str,
    max_container_memory: str,
) -> tuple[str, str]:
    if addon_config.memory_override:
        validate_memory_override(
            addon_config.memory_override, max_container_memory=max_container_memory
        )
        mem = addon_config.memory_override
    elif addon_config.recording_enabled or "c2me-fabric" in addon_config.managed_addons:
        mem = (
            recording_memory
            if parse_memory_bytes(recording_memory) >= parse_memory_bytes(default_memory)
            else default_memory
        )
    else:
        mem = default_memory
    return mem, f"{compute_jvm_heap_mb(mem)}m"


@dataclass(frozen=True, slots=True)
class ManagedAddonSpec:
    key: str
    name: str
    description: str
    category: Literal["optimization", "recording", "voice", "utility"]
    modrinth_project_id: str
    supported_cores: tuple[ServerCore, ...]
    min_version: tuple[int, int, int] | None = None
    default_fabric: bool = False
    recommend_generated: bool = False
    requires_client_mod: bool = False
    extra_fabric: tuple[str, ...] = ()
    extra_paper: tuple[str, ...] = ()


MANAGED_ADDONS: tuple[ManagedAddonSpec, ...] = (
    ManagedAddonSpec(
        "lithium",
        "Lithium",
        "纯服务端逻辑、AI 与物理优化, 严格保持原版机制",
        "optimization",
        "gvQqBUqZ",
        (ServerCore.FABRIC,),
        default_fabric=True,
    ),
    ManagedAddonSpec(
        "ferrite-core",
        "FerriteCore",
        "压缩方块状态数据结构, 大幅降低服务端内存占用",
        "optimization",
        "uXXizFIs",
        (ServerCore.FABRIC,),
        (1, 16, 0),
        default_fabric=True,
    ),
    ManagedAddonSpec(
        "krypton",
        "Krypton",
        "优化 Netty 网络协议栈与数据包压缩, 降低联机与录包开销",
        "optimization",
        "fQEb0iXm",
        (ServerCore.FABRIC,),
        (1, 17, 0),
        default_fabric=True,
    ),
    ManagedAddonSpec(
        "scalablelux",
        "ScalableLux",
        "高性能多线程光照引擎, 减少爆炸与大范围刷新卡顿",
        "optimization",
        "Ps1zyz6x",
        (ServerCore.FABRIC,),
        (1, 20, 5),
        default_fabric=True,
    ),
    ManagedAddonSpec(
        "spark",
        "spark",
        "轻量 TPS 与 CPU 性能诊断工具 (/spark tps)",
        "optimization",
        "l6YH9Als",
        (ServerCore.FABRIC, ServerCore.PAPER),
        default_fabric=True,
    ),
    ManagedAddonSpec(
        "server-replay",
        "ServerReplay",
        "纯服务端全员视角与区块录像, 导出 Flashback 回放 (支持游戏音效与语音)",
        "recording",
        SERVER_REPLAY_ID,
        (ServerCore.FABRIC,),
        (1, 17, 1),
        extra_fabric=(FABRIC_API_ID, FABRIC_KOTLIN_ID),
    ),
    ManagedAddonSpec(
        "simple-voice-chat",
        "Simple Voice Chat",
        "游戏内 3D 空间语音与群组聊天, 同端口 UDP 自动复用",
        "voice",
        VOICE_CHAT_ID,
        (ServerCore.FABRIC, ServerCore.PAPER),
        (1, 16, 5),
        requires_client_mod=True,
    ),
    ManagedAddonSpec(
        "c2me-fabric",
        "C2ME",
        "多线程并发区块生成与加载, 大幅提速跑图与自然生成世界",
        "optimization",
        "VSNURh3q",
        (ServerCore.FABRIC,),
        (1, 17, 1),
        recommend_generated=True,
    ),
    ManagedAddonSpec(
        "chunky",
        "Chunky",
        "开局前预生成区块, 消除竞技/速通地图探索掉帧",
        "utility",
        "fALzjamp",
        (ServerCore.FABRIC, ServerCore.PAPER),
        (1, 16, 5),
        recommend_generated=True,
    ),
    ManagedAddonSpec(
        "viaversion",
        "ViaVersion 跨版本套件",
        "允许新/旧版本客户端跨版本直连 (自动配套 ViaBackwards)",
        "utility",
        "P1OZGk5p",
        (ServerCore.FABRIC, ServerCore.PAPER),
        extra_fabric=(VIAFABRIC_ID, VIABACKWARDS_ID, FABRIC_API_ID),
        extra_paper=(VIABACKWARDS_ID,),
    ),
)
MANAGED_ADDON_BY_KEY = {spec.key: spec for spec in MANAGED_ADDONS}
MANAGED_MODRINTH_IDS = {spec.modrinth_project_id for spec in MANAGED_ADDONS}


def catalog_for_context(
    core: ServerCore,
    mc_version: str | None = None,
    *,
    source_type: MapSourceType = MapSourceType.UPLOADED,
) -> list[ManagedAddonCatalogItem]:
    items: list[ManagedAddonCatalogItem] = []
    for spec in MANAGED_ADDONS:
        if core not in spec.supported_cores:
            continue
        available, bundled, reason = True, False, None
        if core == ServerCore.PAPER and spec.key == "spark":
            bundled = mc_version is None or paper_bundles_spark(mc_version)
            available = False
            reason = (
                "Paper 1.21+ 已内置 Spark, 无需额外安装" if bundled else "Paper 1.21 以下请手动上传"
            )
        elif mc_version is not None:
            if core == ServerCore.FABRIC and not supports_fabric(mc_version):
                available, reason = False, f"Minecraft {mc_version} 不支持 Fabric (需 1.14+)"
            elif spec.min_version and not version_at_least(mc_version, spec.min_version):
                min_s = ".".join(map(str, spec.min_version))
                available, reason = False, f"需要 Minecraft {min_s} 及以上版本"
        items.append(
            ManagedAddonCatalogItem(
                key=spec.key,
                name=spec.name,
                description=spec.description,
                category=spec.category,
                supported_cores=list(spec.supported_cores),
                default_enabled=available and core == ServerCore.FABRIC and spec.default_fabric,
                recommended=available
                and spec.recommend_generated
                and source_type == MapSourceType.GENERATED,
                requires_client_mod=spec.requires_client_mod,
                available=available,
                bundled_by_core=bundled,
                reason=reason,
                modrinth_project_id=spec.modrinth_project_id,
            )
        )
    return items


def default_managed_addons(core: ServerCore, mc_version: str) -> list[str]:
    return [
        item.key
        for item in catalog_for_context(core, mc_version)
        if item.default_enabled and item.category in {"optimization", "utility"}
    ]


def validate_game_addon_config(
    core: ServerCore,
    mc_version: str,
    config: GameAddonConfig,
    *,
    max_container_memory: str,
) -> None:
    if core == ServerCore.FABRIC and not supports_fabric(mc_version):
        raise ValidationError(
            "fabric_unsupported_version", f"Minecraft {mc_version} 不支持 Fabric (需 1.14+)"
        )
    if config.recording_enabled:
        if core != ServerCore.FABRIC:
            raise ValidationError(
                "recording_requires_fabric", "服务端录像 (ServerReplay) 仅支持 Fabric 核心"
            )
        if not supports_server_replay(mc_version):
            raise ValidationError(
                "recording_unsupported_version",
                f"Minecraft {mc_version} 不支持 ServerReplay (需 1.17.1+)",
            )
    if config.voice_enabled and not supports_voice_chat(mc_version):
        raise ValidationError(
            "voice_unsupported_version",
            f"Minecraft {mc_version} 不支持 Simple Voice Chat (需 1.16.5+)",
        )
    for key in config.managed_addons:
        spec = MANAGED_ADDON_BY_KEY.get(key)
        if spec is None:
            raise ValidationError("unknown_managed_addon", f"未知的内置扩展: {key}")
        if core not in spec.supported_cores:
            raise ValidationError(
                "addon_core_mismatch", f"内置扩展 {spec.name} 不支持 {core.value} 核心"
            )
        if core == ServerCore.PAPER and spec.key == "spark":
            raise ValidationError(
                "addon_unavailable", "Paper 1.21+ 已内置 Spark, 无需手动勾选托管项"
            )
        if spec.min_version and not version_at_least(mc_version, spec.min_version):
            min_s = ".".join(map(str, spec.min_version))
            raise ValidationError(
                "addon_unsupported_version", f"内置扩展 {spec.name} 需要 Minecraft {min_s}+"
            )
    validate_memory_override(config.memory_override, max_container_memory=max_container_memory)


@dataclass(frozen=True, slots=True)
class ParsedJarMetadata:
    name: str
    slug: str
    version: str | None
    supported_cores: tuple[ServerCore, ...]
    mc_versions: tuple[str, ...]
    identifiers: tuple[str, ...]
    requires_client_mod: bool = False
    description: str | None = None


def sanitize_slug(raw: str) -> str:
    return SAFE_SLUG.sub("-", raw.strip().lower()).strip("-")[:120] or "addon"


_sanitize_slug = sanitize_slug


def _read_bounded_member(archive: zipfile.ZipFile, info: zipfile.ZipInfo, label: str) -> bytes:
    data = read_zip_member(archive, info, MAX_JAR_METADATA_BYTES + 1)
    if len(data) > MAX_JAR_METADATA_BYTES:
        raise ValidationError("invalid_addon_jar", f"{label} 超过 1 MiB 限制")
    return data


def parse_jar_metadata(jar_path: Path, *, max_files: int = 20_000) -> ParsedJarMetadata:
    cores: list[ServerCore] = []
    identifiers: list[str] = []
    mc_versions: list[str] = []
    name = slug = version = description = None

    with open_zip_archive(jar_path, label="扩展 JAR") as archive:
        infos = archive.infolist()
        if not infos or len(infos) > max_files:
            raise ValidationError("invalid_addon_jar", "JAR 文件为空或条目数过多")
        info_by_name = {validate_zip_entry(i, label="扩展 JAR").as_posix(): i for i in infos}

        if "fabric.mod.json" in info_by_name:
            try:
                doc = json.loads(
                    _read_bounded_member(
                        archive, info_by_name["fabric.mod.json"], "fabric.mod.json"
                    ).decode()
                )
            except (UnicodeDecodeError, json.JSONDecodeError) as error:
                raise ValidationError("invalid_addon_jar", "fabric.mod.json 格式损坏") from error
            if not isinstance(doc, dict):
                raise ValidationError("invalid_addon_jar", "fabric.mod.json 根节点必须为对象")
            if str(doc.get("environment", "*")).strip().lower() == "client":
                raise ValidationError(
                    "client_only_addon",
                    "检测到纯客户端 Fabric Mod (environment: client), 禁止安装到服务端",
                )
            mod_id = str(doc.get("id", "")).strip()
            if not mod_id:
                raise ValidationError("invalid_addon_jar", "fabric.mod.json 缺少 id 字段")
            cores.append(ServerCore.FABRIC)
            identifiers.append(mod_id.lower())
            name, slug = str(doc.get("name") or mod_id).strip(), _sanitize_slug(mod_id)
            version = (
                str(doc["version"]).strip()
                if isinstance(doc.get("version"), str) and doc["version"].strip()
                else None
            )
            description = (
                str(doc["description"]).strip()[:500]
                if isinstance(doc.get("description"), str) and doc["description"].strip()
                else None
            )
            depends = doc.get("depends")
            mc_dep = depends.get("minecraft") if isinstance(depends, dict) else None
            if isinstance(mc_dep, str) and mc_dep.strip():
                mc_versions.append(mc_dep.strip())
            elif isinstance(mc_dep, list):
                mc_versions.extend(
                    str(v).strip() for v in mc_dep if isinstance(v, str) and v.strip()
                )

        for meta_name in ("paper-plugin.yml", "plugin.yml"):
            if meta_name not in info_by_name:
                continue
            try:
                pdoc = YAML(typ="safe").load(
                    _read_bounded_member(archive, info_by_name[meta_name], meta_name).decode()
                )
            except (UnicodeDecodeError, YAMLError) as error:
                raise ValidationError("invalid_addon_jar", f"{meta_name} 格式损坏") from error
            if not isinstance(pdoc, dict) or not str(pdoc.get("name", "")).strip():
                raise ValidationError("invalid_addon_jar", f"{meta_name} 缺少有效的 name 字段")
            pname = str(pdoc["name"]).strip()
            if ServerCore.PAPER not in cores:
                cores.append(ServerCore.PAPER)
            identifiers.append(pname.lower())
            name, slug = name or pname, slug or _sanitize_slug(pname)
            if version is None and pdoc.get("version") is not None:
                version = str(pdoc["version"]).strip() or None
            if description is None and isinstance(pdoc.get("description"), str):
                description = str(pdoc["description"]).strip()[:500] or None
            if pdoc.get("api-version") is not None and str(pdoc["api-version"]).strip():
                mc_versions.append(str(pdoc["api-version"]).strip())
            break

    if not cores or name is None or slug is None:
        raise ValidationError(
            "invalid_addon_jar", "未在 JAR 中找到 fabric.mod.json、paper-plugin.yml 或 plugin.yml"
        )
    return ParsedJarMetadata(
        name=name[:255],
        slug=slug,
        version=version[:128] if version else None,
        supported_cores=tuple(dict.fromkeys(cores)),
        mc_versions=tuple(dict.fromkeys(mc_versions)),
        identifiers=tuple(dict.fromkeys(identifiers)),
        description=description,
    )


def _quick_jar_identifiers(jar_path: Path) -> set[str]:
    try:
        return set(parse_jar_metadata(jar_path).identifiers)
    except ValidationError:
        return set()


@dataclass(frozen=True, slots=True)
class ResolvedAddonJar:
    slug: str
    path: Path
    sha256: str
    identifiers: tuple[str, ...] = ()
    is_dependency: bool = False


class AddonSyncService:
    def sync_game_addons(
        self, game_path: Path, core: ServerCore, desired: Iterable[ResolvedAddonJar]
    ) -> list[str]:
        target_dir = game_path / ("mods" if core == ServerCore.FABRIC else "plugins")
        manifest_path = game_path / MANAGED_MANIFEST_NAME
        previous: set[str] = set()
        if manifest_path.is_file():
            try:
                doc = json.loads(manifest_path.read_text(encoding="utf-8"))
                if isinstance(doc, dict) and isinstance(doc.get("files"), list):
                    previous = {str(x) for x in doc["files"] if isinstance(x, str)}
            except (OSError, json.JSONDecodeError):
                pass

        desired_list = list(desired)
        if not desired_list and not target_dir.exists() and not previous:
            return []
        target_dir.mkdir(parents=True, exist_ok=True)

        native_ids: set[str] = set()
        for entry in target_dir.iterdir():
            if (
                entry.is_file()
                and entry.suffix.lower() == ".jar"
                and not entry.name.startswith(MANAGED_JAR_PREFIX)
            ):
                native_ids.update(_quick_jar_identifiers(entry))

        desired_by_name: dict[str, ResolvedAddonJar] = {}
        seen_sha, seen_ids = set[str](), set[str]()
        for item in sorted(desired_list, key=lambda e: e.is_dependency):
            item_ids = set(item.identifiers)
            if (
                item.sha256 in seen_sha
                or (item.is_dependency and item_ids & native_ids)
                or (item_ids & seen_ids)
            ):
                continue
            seen_sha.add(item.sha256)
            seen_ids.update(item_ids)
            desired_by_name[
                f"{MANAGED_JAR_PREFIX}{_sanitize_slug(item.slug)}-{item.sha256[:12]}.jar"
            ] = item

        desired_rel = {f"{target_dir.name}/{name}" for name in desired_by_name}
        for tracked in previous - desired_rel:
            stale = (game_path / tracked).resolve()
            if (
                stale.is_relative_to(game_path.resolve())
                and stale.is_file()
                and stale.name.startswith(MANAGED_JAR_PREFIX)
            ):
                stale.unlink(missing_ok=True)
        for existing in target_dir.iterdir():
            if (
                existing.is_file()
                and existing.name.startswith(MANAGED_JAR_PREFIX)
                and existing.name not in desired_by_name
            ):
                existing.unlink(missing_ok=True)

        for filename, item in desired_by_name.items():
            dest = target_dir / filename
            if dest.is_file() and dest.stat().st_size == item.path.stat().st_size:
                continue
            tmp = target_dir / f".{filename}.{uuid.uuid4().hex}.tmp"
            try:
                shutil.copyfile(item.path, tmp)
                os.chmod(tmp, 0o640)
                os.replace(tmp, dest)
            finally:
                tmp.unlink(missing_ok=True)

        atomic_write_text(
            manifest_path,
            json.dumps({"core": core.value, "files": sorted(desired_rel)}, indent=2) + "\n",
            mode=0o640,
        )
        return sorted(desired_rel)
