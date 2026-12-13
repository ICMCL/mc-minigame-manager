from __future__ import annotations

import hashlib
import json
import os
import uuid
from collections import deque
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any, cast

import httpx

from mc_manager.enums import ServerCore
from mc_manager.errors import ValidationError
from mc_manager.schemas import ModrinthSearchHitView
from mc_manager.services.addons import (
    MANAGED_MODRINTH_IDS,
    ResolvedAddonJar,
    parse_jar_metadata,
    sanitize_slug,
)
from mc_manager.services.artifacts import validate_https_download_url
from mc_manager.services.storage import sha256_file

HEX_CHARS = set("0123456789abcdef")
PAPER_LOADERS = ("paper", "purpur", "spigot", "bukkit")
VERSION_CHANNEL_RANK = {"release": 3, "beta": 2, "alpha": 1}


@dataclass(frozen=True, slots=True)
class ModrinthProjectInfo:
    project_id: str
    slug: str
    title: str
    description: str
    author: str
    icon_url: str | None
    supported_cores: tuple[ServerCore, ...]
    mc_versions: tuple[str, ...]
    requires_client_mod: bool


class ModrinthClient:
    def __init__(
        self,
        cache_root: Path | None,
        *,
        user_agent: str,
        allowed_hosts: set[str] | None = None,
        max_addon_bytes: int = 128 * 1024**2,
    ) -> None:
        self.cache_root = cache_root
        self.user_agent = user_agent
        self.allowed_hosts = allowed_hosts or {"api.modrinth.com", "cdn.modrinth.com"}
        self.max_addon_bytes = max_addon_bytes

    def _get_json(self, url: str, *, params: dict[str, str] | None = None) -> Any:
        validate_https_download_url(url, self.allowed_hosts, subject="modrinth")
        try:
            response = httpx.get(
                url,
                params=params,
                timeout=30,
                follow_redirects=False,
                headers={"User-Agent": self.user_agent, "Accept": "application/json"},
            )
            if response.is_redirect:
                raise ValidationError("modrinth_redirect_rejected", "拒绝 Modrinth API 重定向")
            if response.status_code == 404:
                return None
            response.raise_for_status()
            return response.json()
        except httpx.HTTPError as error:
            raise ValidationError("modrinth_unavailable", "暂时无法访问 Modrinth API") from error
        except ValueError as error:
            raise ValidationError("modrinth_response_invalid", "Modrinth 返回格式无效") from error

    @staticmethod
    def _extract_cores(loaders: Sequence[object]) -> list[ServerCore]:
        normalized = {str(item).lower() for item in loaders}
        return [
            *([] if "fabric" not in normalized else [ServerCore.FABRIC]),
            *([] if not (normalized & set(PAPER_LOADERS)) else [ServerCore.PAPER]),
        ]

    def search_projects(
        self,
        query: str,
        *,
        core: ServerCore | None = None,
        mc_version: str | None = None,
        limit: int = 20,
        imported_by_project_id: dict[str, int] | None = None,
    ) -> list[ModrinthSearchHitView]:
        loader_facet = (
            ["categories:fabric"]
            if core == ServerCore.FABRIC
            else [f"categories:{x}" for x in PAPER_LOADERS]
            if core == ServerCore.PAPER
            else ["categories:fabric", *(f"categories:{x}" for x in PAPER_LOADERS)]
        )
        facets: list[list[str]] = [
            ["project_type:mod", "project_type:plugin"],
            ["server_side:required", "server_side:optional"],
            loader_facet,
        ]
        if mc_version and mc_version.strip():
            facets.append([f"versions:{mc_version.strip()}"])
        payload = self._get_json(
            "https://api.modrinth.com/v2/search",
            params={
                "query": query.strip(),
                "facets": json.dumps(facets, separators=(",", ":")),
                "limit": str(max(1, min(limit, 50))),
            },
        )
        if not isinstance(payload, dict) or not isinstance(payload.get("hits"), list):
            raise ValidationError("modrinth_response_invalid", "Modrinth 搜索响应格式无效")

        imported = imported_by_project_id or {}
        results: list[ModrinthSearchHitView] = []
        for raw in cast(list[object], payload["hits"]):
            if (
                not isinstance(raw, dict)
                or str(raw.get("server_side", "")).lower() == "unsupported"
            ):
                continue
            pid = str(raw.get("project_id", "")).strip()
            cores = self._extract_cores(cast(list[object], raw.get("categories") or []))
            if not pid or not cores:
                continue
            title = str(raw.get("title") or raw.get("slug") or pid).strip()
            icon = raw.get("icon_url")
            results.append(
                ModrinthSearchHitView(
                    project_id=pid,
                    slug=str(raw.get("slug") or sanitize_slug(title)).strip(),
                    title=title,
                    description=str(raw.get("description", "")).strip()[:300],
                    author=str(raw.get("author", "")).strip(),
                    icon_url=str(icon) if isinstance(icon, str) and icon else None,
                    downloads=int(raw.get("downloads", 0) or 0),
                    supported_cores=cores,
                    requires_client_mod=str(raw.get("client_side", "")).lower() == "required",
                    already_managed=pid in MANAGED_MODRINTH_IDS,
                    already_imported_id=imported.get(pid),
                )
            )
        return results

    def get_project(self, project_id_or_slug: str) -> ModrinthProjectInfo:
        project = self._get_json(
            f"https://api.modrinth.com/v2/project/{project_id_or_slug.strip()}"
        )
        if not isinstance(project, dict):
            raise ValidationError("modrinth_project_not_found", "找不到指定的 Modrinth 项目")
        if str(project.get("server_side", "")).lower() == "unsupported":
            raise ValidationError(
                "client_only_addon", "该项目不支持服务端运行 (server_side: unsupported)"
            )
        cores = self._extract_cores(cast(list[object], project.get("loaders") or []))
        if not cores:
            raise ValidationError("addon_core_mismatch", "该项目不支持 Fabric 或 Paper 服务端")
        versions = [
            str(v).strip()
            for v in cast(list[object], project.get("game_versions") or [])
            if isinstance(v, str) and v.strip()
        ]
        icon = project.get("icon_url")
        return ModrinthProjectInfo(
            project_id=str(project["id"]).strip(),
            slug=str(project.get("slug") or project["id"]).strip(),
            title=str(project.get("title") or project.get("slug") or project["id"]).strip()[:255],
            description=str(project.get("description", "")).strip()[:500],
            author="",
            icon_url=str(icon) if isinstance(icon, str) and icon else None,
            supported_cores=tuple(cores),
            mc_versions=tuple(versions[-12:]),
            requires_client_mod=str(project.get("client_side", "")).lower() == "required",
        )

    def _download_version_file(self, file_info: dict[str, Any], slug: str) -> tuple[Path, str]:
        if self.cache_root is None:
            raise RuntimeError("ModrinthClient cache_root is required for downloads")
        self.cache_root.mkdir(parents=True, exist_ok=True)
        url = str(file_info.get("url", "")).strip()
        validate_https_download_url(url, self.allowed_hosts, subject="modrinth")
        hashes = cast(dict[str, object], file_info.get("hashes") or {})
        raw512, raw1 = (
            str(hashes.get("sha512", "")).strip().lower(),
            str(hashes.get("sha1", "")).strip().lower(),
        )
        exp512 = raw512 if len(raw512) == 128 and set(raw512) <= HEX_CHARS else None
        exp1 = raw1 if len(raw1) == 40 and set(raw1) <= HEX_CHARS else None
        if exp512 is None and exp1 is None:
            raise ValidationError(
                "addon_checksum_missing", f"扩展 {slug} 缺少有效的 Modrinth 校验摘要"
            )
        if not str(file_info.get("filename", "")).lower().endswith(".jar"):
            raise ValidationError(
                "modrinth_file_invalid", f"扩展文件不是 JAR: {file_info.get('filename')}"
            )

        index_meta = self.cache_root / f".{(exp512 or str(exp1))[:32]}.sha256"
        if index_meta.is_file():
            cached_sha = index_meta.read_text(encoding="utf-8").strip().lower()
            cached_path = self.cache_root / f"{cached_sha}.jar"
            if (
                len(cached_sha) == 64
                and cached_path.is_file()
                and sha256_file(cached_path) == cached_sha
            ):
                return cached_path, cached_sha

        temporary = self.cache_root / f".{slug}.{uuid.uuid4().hex}.tmp"
        h256, h512, h1 = hashlib.sha256(), hashlib.sha512(), hashlib.sha1()
        try:
            with httpx.stream(
                "GET",
                url,
                headers={"User-Agent": self.user_agent},
                timeout=120,
                follow_redirects=False,
            ) as resp:
                if resp.is_redirect:
                    raise ValidationError("modrinth_redirect_rejected", "拒绝 Modrinth 下载重定向")
                resp.raise_for_status()
                written = 0
                with temporary.open("xb") as out:
                    for chunk in resp.iter_bytes(1024 * 1024):
                        written += len(chunk)
                        if written > self.max_addon_bytes:
                            raise ValidationError("addon_too_large", "扩展 JAR 超过大小限制")
                        h256.update(chunk)
                        h512.update(chunk)
                        h1.update(chunk)
                        out.write(chunk)
            if (exp512 and h512.hexdigest() != exp512) or (exp1 and h1.hexdigest() != exp1):
                raise ValidationError("addon_checksum_mismatch", f"扩展 {slug} 摘要校验失败")
            sha256 = h256.hexdigest()
            destination = self.cache_root / f"{sha256}.jar"
            os.replace(temporary, destination)
            index_meta.write_text(sha256, encoding="utf-8")
            return destination, sha256
        except httpx.HTTPError as error:
            raise ValidationError("modrinth_unavailable", f"下载扩展 {slug} 失败") from error
        finally:
            temporary.unlink(missing_ok=True)

    def resolve_project_jars(
        self,
        project_id: str,
        *,
        slug_hint: str,
        core: ServerCore,
        mc_version: str,
        extra_project_ids: Sequence[str] = (),
        max_depth: int = 3,
    ) -> list[ResolvedAddonJar]:
        loaders = ["fabric"] if core == ServerCore.FABRIC else list(PAPER_LOADERS)
        queue: deque[tuple[str, str, int, bool]] = deque([(project_id, slug_hint, 0, False)])
        queue.extend((eid, eid.lower(), 1, True) for eid in extra_project_ids)
        visited: set[str] = set()
        resolved: list[ResolvedAddonJar] = []

        while queue:
            cid, cslug, depth, is_dep = queue.popleft()
            if cid in visited:
                continue
            visited.add(cid)
            versions = self._get_json(
                f"https://api.modrinth.com/v2/project/{cid}/version",
                params={
                    "loaders": json.dumps(loaders, separators=(",", ":")),
                    "game_versions": json.dumps([mc_version.strip()], separators=(",", ":")),
                },
            )
            candidates = [
                cast(dict[str, Any], v)
                for v in (cast(list[object], versions) if isinstance(versions, list) else [])
                if isinstance(v, dict) and isinstance(v.get("files"), list) and v["files"]
            ]
            if not candidates:
                raise ValidationError(
                    "addon_version_not_found",
                    f"扩展 {cslug} 暂无适配 {core.value} / MC {mc_version} 的可用构建",
                )
            candidates.sort(
                key=lambda v: (
                    VERSION_CHANNEL_RANK.get(str(v.get("version_type", "")).lower(), 0),
                    str(v.get("date_published", "")),
                ),
                reverse=True,
            )
            selected = candidates[0]
            jars = [
                f
                for f in cast(list[object], selected["files"])
                if isinstance(f, dict) and str(f.get("filename", "")).lower().endswith(".jar")
            ]
            jar_file = next(
                (f for f in jars if f.get("primary") is True), jars[0] if jars else None
            )
            if jar_file is None:
                raise ValidationError("addon_version_not_found", f"扩展 {cslug} 缺少 .jar 制品")
            path, sha256 = self._download_version_file(
                cast(dict[str, Any], jar_file), sanitize_slug(cslug)
            )
            parsed = parse_jar_metadata(path)
            resolved.append(
                ResolvedAddonJar(
                    sanitize_slug(cslug), path, sha256, tuple(sorted(parsed.identifiers)), is_dep
                )
            )
            if depth < max_depth:
                for dep in cast(list[object], selected.get("dependencies") or []):
                    if (
                        isinstance(dep, dict)
                        and dep.get("dependency_type") == "required"
                        and isinstance(dep.get("project_id"), str)
                    ):
                        dep_id = dep["project_id"].strip()
                        if dep_id and dep_id not in visited:
                            queue.append((dep_id, dep_id.lower(), depth + 1, True))
        return resolved
