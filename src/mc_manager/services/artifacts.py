import hashlib
import json
import os
import re
import uuid
import zipfile
from dataclasses import dataclass
from ipaddress import ip_address
from pathlib import Path
from typing import Any, cast
from urllib.parse import urlparse

import httpx

from mc_manager.errors import ValidationError
from mc_manager.services.versions import parse_mc_release, required_java_major, supports_fabric

FABRIC_JAR_RE = re.compile(r"^fabric-server-mc\.(.+)-loader\.(.+)-launcher\.(.+)\.jar$")


@dataclass(frozen=True, slots=True)
class PaperArtifact:
    url: str
    sha256: str


@dataclass(frozen=True, slots=True)
class FabricArtifact:
    mc_version: str
    loader_version: str
    installer_version: str
    url: str


RELEASE_VERSION = re.compile(r"^\d+\.\d+(?:\.\d+)?$")


def validate_https_download_url(url: str, allowed_hosts: set[str], *, subject: str) -> str:
    parsed = urlparse(url)
    hostname = (parsed.hostname or "").lower()
    if parsed.scheme != "https" or not hostname:
        raise ValidationError(f"{subject}_url_invalid", f"{subject} 下载地址必须使用 HTTPS")
    if parsed.username is not None or parsed.password is not None:
        raise ValidationError(f"{subject}_url_invalid", f"{subject} 下载地址无效")
    try:
        ip_address(hostname)
    except ValueError:
        pass
    else:
        raise ValidationError(f"{subject}_host_not_allowed", f"拒绝访问 IP 地址作为 {subject} 主机")
    if hostname not in allowed_hosts:
        raise ValidationError(
            f"{subject}_host_not_allowed", f"{subject} 下载主机不在允许列表中: {hostname}"
        )
    return url


def _fetch_json(
    endpoint: str,
    user_agent: str,
    subject: str,
    *,
    error_prefix: str = "papermc",
    allow_not_found: bool = False,
) -> Any:
    try:
        response = httpx.get(
            endpoint,
            headers={"User-Agent": user_agent, "Accept": "application/json"},
            timeout=30,
            follow_redirects=False,
        )
        if response.is_redirect:
            raise ValidationError(f"{error_prefix}_redirect_rejected", f"拒绝 {subject} API 重定向")
        if allow_not_found and getattr(response, "status_code", 200) == 404:
            return None
        response.raise_for_status()
    except httpx.HTTPError as error:
        raise ValidationError(f"{error_prefix}_unavailable", f"暂时无法查询 {subject}") from error
    try:
        return response.json()
    except ValueError as error:
        raise ValidationError(
            f"{error_prefix}_response_invalid", f"{subject} 返回格式无效"
        ) from error


def _fetch_papermc_json(
    endpoint: str,
    user_agent: str,
    subject: str,
    *,
    allow_not_found: bool = False,
) -> Any:
    return _fetch_json(
        endpoint,
        user_agent,
        f"PaperMC {subject}",
        error_prefix="papermc",
        allow_not_found=allow_not_found,
    )


def _parse_release_version(version: str) -> tuple[int, int, int] | None:
    normalized = version.strip()
    if RELEASE_VERSION.fullmatch(normalized) is None:
        return None
    parts = [int(part) for part in normalized.split(".")]
    if len(parts) == 2:
        return (parts[0], parts[1], 0)
    return (parts[0], parts[1], parts[2])


def supported_paper_versions(user_agent: str) -> list[tuple[str, int]]:
    payload = _fetch_papermc_json("https://fill.papermc.io/v3/projects/paper", user_agent, "版本")
    payload_dict = cast(dict[str, Any], payload) if isinstance(payload, dict) else None
    versions = payload_dict.get("versions") if payload_dict is not None else None
    if not isinstance(versions, dict):
        raise ValidationError("papermc_response_invalid", "PaperMC 返回格式无效")
    versions_dict = cast(dict[str, Any], versions)
    supported: list[tuple[str, int]] = []
    for releases in versions_dict.values():
        if not isinstance(releases, list):
            raise ValidationError("papermc_response_invalid", "PaperMC 返回格式无效")
        for release in cast(list[object], releases):
            if not isinstance(release, str) or RELEASE_VERSION.fullmatch(release) is None:
                continue
            try:
                java_major = required_java_major(release)
            except ValueError:
                continue
            supported.append((release, java_major))
    return list(dict.fromkeys(supported))


def _compatible_paper_versions(mc_version: str, user_agent: str) -> list[str]:
    target = _parse_release_version(mc_version)
    if target is None:
        return []
    try:
        catalog = supported_paper_versions(user_agent)
    except ValidationError as error:
        if error.code == "papermc_response_invalid":
            return []
        raise
    candidates: list[tuple[int, str]] = []
    for release, _ in catalog:
        if release == mc_version.strip():
            continue
        parsed = _parse_release_version(release)
        if (
            parsed is not None
            and parsed[0] == target[0]
            and parsed[1] == target[1]
            and parsed[2] >= target[2]
        ):
            candidates.append((parsed[2], release))
    candidates.sort(key=lambda item: item[0], reverse=True)
    return [release for _, release in candidates]


def _fetch_paper_builds(
    mc_version: str, user_agent: str, *, allow_not_found: bool = False
) -> list[object] | None:
    endpoint = f"https://fill.papermc.io/v3/projects/paper/versions/{mc_version}/builds"
    payload = _fetch_papermc_json(endpoint, user_agent, "build", allow_not_found=allow_not_found)
    if payload is None:
        return None
    if not isinstance(payload, list):
        raise ValidationError("papermc_response_invalid", "PaperMC 返回格式无效")
    return cast(list[object], payload)


def _select_build_id(builds: list[object], *, allow_unstable: bool = False) -> int | None:
    stable_ids: list[int] = []
    any_ids: list[int] = []
    for raw_item in builds:
        if not isinstance(raw_item, dict):
            continue
        item = cast(dict[str, Any], raw_item)
        if not (
            str(item.get("id", "")).isdigit()
            and isinstance(item.get("downloads"), dict)
            and "server:default" in cast(dict[str, Any], item["downloads"])
        ):
            continue
        build_id = int(item["id"])
        any_ids.append(build_id)
        if item.get("channel") == "STABLE":
            stable_ids.append(build_id)
    if stable_ids:
        return max(stable_ids)
    if allow_unstable and any_ids:
        return max(any_ids)
    return None


def latest_stable_paper_build(
    mc_version: str,
    *,
    user_agent: str,
    allow_unstable: bool = False,
) -> str:
    builds = _fetch_paper_builds(mc_version, user_agent, allow_not_found=True)
    if builds is not None:
        selected = _select_build_id(builds, allow_unstable=allow_unstable)
        if selected is not None:
            return str(selected)
    for candidate in _compatible_paper_versions(mc_version, user_agent):
        candidate_builds = _fetch_paper_builds(candidate, user_agent, allow_not_found=True)
        if candidate_builds is None:
            continue
        selected = _select_build_id(candidate_builds, allow_unstable=allow_unstable)
        if selected is not None:
            return str(selected)
    stripped = mc_version.strip()
    raise ValidationError(
        "paper_build_not_found",
        (
            f"Minecraft {stripped} 没有可用的 Paper build"
            if allow_unstable
            else (
                f"Minecraft {stripped} 没有可用的稳定 Paper build "
                "(可在后端开启 MC_ALLOW_UNSTABLE_PAPER 或指定自定义 Paper JAR)"
            )
        ),
    )


def supported_fabric_versions(user_agent: str) -> list[tuple[str, int]]:
    payload = _fetch_json(
        "https://meta.fabricmc.net/v2/versions/game",
        user_agent,
        "Fabric 游戏版本",
        error_prefix="fabric",
    )
    if not isinstance(payload, list):
        raise ValidationError("fabric_response_invalid", "Fabric Meta 返回格式无效")
    supported: list[tuple[str, int]] = []
    for raw_item in cast(list[object], payload):
        if not isinstance(raw_item, dict):
            continue
        item = cast(dict[str, Any], raw_item)
        if not item.get("stable"):
            continue
        version = item.get("version")
        if not isinstance(version, str) or RELEASE_VERSION.fullmatch(version) is None:
            continue
        if not supports_fabric(version):
            continue
        try:
            java_major = required_java_major(version)
        except ValueError:
            continue
        supported.append((version, java_major))
    return list(dict.fromkeys(supported))


def merged_core_versions(user_agent: str) -> list[tuple[str, int, bool, bool]]:
    paper_map: dict[str, int] = {}
    fabric_map: dict[str, int] = {}
    paper_error: ValidationError | None = None
    fabric_error: ValidationError | None = None
    try:
        paper_map = dict(supported_paper_versions(user_agent))
    except ValidationError as error:
        paper_error = error
    try:
        fabric_map = dict(supported_fabric_versions(user_agent))
    except ValidationError as error:
        fabric_error = error
    if not paper_map and not fabric_map:
        raise (
            paper_error
            or fabric_error
            or ValidationError("core_versions_unavailable", "暂时无法获取可用 Minecraft 版本列表")
        )
    all_versions = set(paper_map) | set(fabric_map)
    ordered = sorted(
        all_versions,
        key=lambda version: parse_mc_release(version) or (0, 0, 0),
        reverse=True,
    )
    return [
        (
            version,
            paper_map.get(version) or fabric_map[version],
            version in paper_map,
            version in fabric_map,
        )
        for version in ordered
    ]


class ArtifactManager:
    def __init__(
        self,
        root: Path,
        *,
        user_agent: str,
        allow_unstable: bool = False,
        allowed_hosts: set[str] | None = None,
        allowed_fabric_hosts: set[str] | None = None,
        max_artifact_bytes: int = 512 * 1024**2,
    ) -> None:
        self.root = root
        self.user_agent = user_agent
        self.allow_unstable = allow_unstable
        self.allowed_hosts = allowed_hosts or {"fill.papermc.io", "fill-data.papermc.io"}
        self.allowed_fabric_hosts = allowed_fabric_hosts or {
            "meta.fabricmc.net",
            "maven.fabricmc.net",
        }
        self.max_artifact_bytes = max_artifact_bytes
        self.root.mkdir(parents=True, exist_ok=True)

    @staticmethod
    def _find_build(payload: list[object], paper_build: str) -> dict[str, Any] | None:
        for raw_item in payload:
            if not isinstance(raw_item, dict):
                continue
            item = cast(dict[str, Any], raw_item)
            if str(item.get("id")) == str(paper_build):
                return item
        return None

    def resolve_paper(self, mc_version: str, paper_build: str) -> PaperArtifact:
        payload = _fetch_paper_builds(mc_version, self.user_agent, allow_not_found=True)
        build = self._find_build(payload, paper_build) if payload is not None else None
        if build is None or (not self.allow_unstable and build.get("channel") != "STABLE"):
            for candidate in _compatible_paper_versions(mc_version, self.user_agent):
                candidate_payload = _fetch_paper_builds(
                    candidate, self.user_agent, allow_not_found=True
                )
                if candidate_payload is None:
                    continue
                candidate_build = self._find_build(candidate_payload, paper_build)
                if candidate_build is not None and (
                    self.allow_unstable or candidate_build.get("channel") == "STABLE"
                ):
                    build = candidate_build
                    break
                if build is None and candidate_build is not None:
                    build = candidate_build
        if build is None:
            raise ValidationError("paper_build_not_found", "找不到指定的 Paper build")
        if not self.allow_unstable and build.get("channel") != "STABLE":
            raise ValidationError("paper_build_unstable", "指定 Paper build 不是稳定版本")
        try:
            download = build["downloads"]["server:default"]
            url = str(download["url"])
            sha256 = str(download["checksums"]["sha256"])
        except (KeyError, TypeError) as error:
            raise ValidationError("papermc_response_invalid", "Paper 下载信息不完整") from error
        return PaperArtifact(url=url, sha256=sha256)

    def _download_to_temp(self, url: str, temporary: Path, *, subject: str) -> None:
        with httpx.stream(
            "GET",
            url,
            headers={"User-Agent": self.user_agent},
            timeout=120,
            follow_redirects=False,
        ) as response:
            if response.is_redirect:
                raise ValidationError(f"{subject}_redirect_rejected", f"拒绝 {subject} 下载重定向")
            response.raise_for_status()
            written = 0
            with temporary.open("xb") as output:
                for chunk in response.iter_bytes(1024 * 1024):
                    written += len(chunk)
                    if written > self.max_artifact_bytes:
                        raise ValidationError(f"{subject}_too_large", f"{subject} JAR 超过大小限制")
                    output.write(chunk)

    def ensure_paper(self, url: str | None, sha256: str | None) -> Path:
        if not url or not sha256 or len(sha256) != 64:
            raise ValidationError(
                "paper_artifact_missing", "Docker 运行模式需要固定的 Paper URL 和 SHA-256"
            )
        parsed = urlparse(url)
        if parsed.scheme != "https" or not parsed.hostname:
            raise ValidationError("paper_url_invalid", "Paper 下载地址必须使用 HTTPS")
        if parsed.hostname.lower() not in self.allowed_hosts:
            raise ValidationError("paper_host_not_allowed", "Paper 下载主机不在允许列表中")
        destination = self.root / "paper" / f"{sha256.lower()}.jar"
        destination.parent.mkdir(parents=True, exist_ok=True)
        if destination.exists():
            if self._sha256(destination) == sha256.lower():
                return destination
            destination.unlink()

        temporary = destination.with_name(f".{destination.name}.{uuid.uuid4().hex}.tmp")
        try:
            self._download_to_temp(url, temporary, subject="paper")
            if self._sha256(temporary) != sha256.lower():
                raise ValidationError("paper_checksum_mismatch", "Paper JAR 校验失败")
            os.replace(temporary, destination)
            return destination
        finally:
            if temporary.exists():
                temporary.unlink()

    @staticmethod
    def _pick_fabric_version(items: object, *, nested_key: str | None = None) -> str | None:
        if not isinstance(items, list):
            return None
        fallback: str | None = None
        for raw in cast(list[object], items):
            if not isinstance(raw, dict):
                continue
            obj = raw.get(nested_key) if nested_key else raw
            if not isinstance(obj, dict):
                continue
            ver = obj.get("version")
            if not isinstance(ver, str) or not ver.strip():
                continue
            ver = ver.strip()
            if fallback is None:
                fallback = ver
            if obj.get("stable") is True:
                return ver
        return fallback

    def resolve_fabric(self, mc_version: str) -> FabricArtifact:
        version = mc_version.strip()
        if not supports_fabric(version):
            raise ValidationError(
                "fabric_unsupported_version",
                f"Minecraft {version} 不支持官方 Fabric 服务端 (需要 1.14 及以上正式版)",
            )
        loader = self._pick_fabric_version(
            _fetch_json(
                f"https://meta.fabricmc.net/v2/versions/loader/{version}",
                self.user_agent,
                "Fabric Loader",
                error_prefix="fabric",
                allow_not_found=True,
            ),
            nested_key="loader",
        )
        if loader is None:
            raise ValidationError(
                "fabric_loader_not_found", f"Minecraft {version} 暂无可用的 Fabric Loader"
            )
        installer = self._pick_fabric_version(
            _fetch_json(
                "https://meta.fabricmc.net/v2/versions/installer",
                self.user_agent,
                "Fabric Installer",
                error_prefix="fabric",
            )
        )
        if installer is None:
            raise ValidationError("fabric_installer_not_found", "无法获取 Fabric Installer 版本")
        url = (
            f"https://meta.fabricmc.net/v2/versions/loader/"
            f"{version}/{loader}/{installer}/server/jar"
        )
        return FabricArtifact(version, loader, installer, url)

    @staticmethod
    def _is_valid_jar(path: Path) -> bool:
        try:
            with zipfile.ZipFile(path, "r") as archive:
                return "META-INF/MANIFEST.MF" in archive.namelist()
        except (OSError, zipfile.BadZipFile):
            return False

    def ensure_fabric(self, mc_version: str) -> Path:
        version = mc_version.strip()
        fabric_dir = self.root / "fabric"
        fabric_dir.mkdir(parents=True, exist_ok=True)
        try:
            artifact = self.resolve_fabric(version)
        except ValidationError as error:
            if error.code == "fabric_unavailable":
                for cached in sorted(
                    fabric_dir.glob(f"fabric-server-mc.{version}-loader.*.jar"), reverse=True
                ):
                    if self._is_valid_jar(cached):
                        return cached
            raise

        validate_https_download_url(artifact.url, self.allowed_fabric_hosts, subject="fabric")
        destination = fabric_dir / (
            f"fabric-server-mc.{artifact.mc_version}"
            f"-loader.{artifact.loader_version}"
            f"-launcher.{artifact.installer_version}.jar"
        )
        if destination.is_file() and self._is_valid_jar(destination):
            return destination
        destination.unlink(missing_ok=True)

        temporary = destination.with_name(f".{destination.name}.{uuid.uuid4().hex}.tmp")
        try:
            self._download_to_temp(artifact.url, temporary, subject="fabric")
            if not self._is_valid_jar(temporary):
                raise ValidationError("fabric_jar_invalid", "下载的 Fabric 启动器 JAR 无效")
            os.replace(temporary, destination)
            return destination
        except httpx.HTTPError as error:
            raise ValidationError(
                "fabric_unavailable", "暂时无法下载 Fabric 服务端启动器"
            ) from error
        finally:
            temporary.unlink(missing_ok=True)

    @staticmethod
    def _inspect_paper_jar_version(path: Path) -> str | None:
        try:
            with zipfile.ZipFile(path, "r") as archive:
                names = set(archive.namelist())
                if "META-INF/versions.list" in names:
                    first = archive.read("META-INF/versions.list").decode("utf-8", errors="replace")
                    parts = first.strip().splitlines()[0].split("\t") if first.strip() else []
                    if len(parts) >= 2 and parts[1].strip():
                        return parts[1].strip()
                if "version.json" in names:
                    doc = json.loads(archive.read("version.json").decode("utf-8", errors="replace"))
                    if isinstance(doc, dict) and isinstance(doc.get("id"), str):
                        return str(doc["id"]).strip()
                if "patch.properties" in names:
                    for line in (
                        archive.read("patch.properties")
                        .decode("utf-8", errors="replace")
                        .splitlines()
                    ):
                        if line.startswith("version="):
                            return line.split("=", 1)[1].strip() or None
        except (OSError, zipfile.BadZipFile, ValueError):
            pass
        return None

    @classmethod
    def describe_cached_artifact(
        cls,
        kind: str,
        path: Path,
        *,
        paper_info_by_sha: dict[str, tuple[str, str]] | None = None,
    ) -> tuple[str, str | None]:
        if kind == "fabric":
            match = FABRIC_JAR_RE.fullmatch(path.name)
            if match:
                return f"Fabric MC {match.group(1)}", f"Loader {match.group(2)}"
            return "Fabric 启动器", None
        if kind == "paper":
            sha = path.stem.lower()
            if paper_info_by_sha and sha in paper_info_by_sha:
                mc_ver, build = paper_info_by_sha[sha]
                return f"Paper {mc_ver}", f"Build #{build}"
            detected = cls._inspect_paper_jar_version(path)
            return (f"Paper {detected}", None) if detected else ("Paper 核心", None)
        if kind == "modrinth":
            from mc_manager.services.addons import parse_jar_metadata

            try:
                meta = parse_jar_metadata(path)
                return meta.name, meta.version
            except ValidationError:
                return path.name, None
        return path.name, None

    def list_cached_artifacts(
        self,
        *,
        paper_info_by_sha: dict[str, tuple[str, str]] | None = None,
    ) -> list[tuple[str, str, int, str, str | None]]:
        items: list[tuple[str, str, int, str, str | None]] = []
        for kind in ("paper", "fabric", "modrinth"):
            directory = self.root / kind
            if not directory.is_dir():
                continue
            for entry in sorted(directory.iterdir()):
                if entry.is_file() and not entry.name.startswith(".") and entry.suffix == ".jar":
                    try:
                        size = entry.stat().st_size
                    except OSError:
                        continue
                    label, version = self.describe_cached_artifact(
                        kind, entry, paper_info_by_sha=paper_info_by_sha
                    )
                    items.append((kind, entry.name, size, label, version))
        return items

    @staticmethod
    def _sha256(path: Path) -> str:
        digest = hashlib.sha256()
        with path.open("rb") as handle:
            while chunk := handle.read(1024 * 1024):
                digest.update(chunk)
        return digest.hexdigest()

    @staticmethod
    def accept_eula(game_path: Path) -> None:
        target = game_path / "eula.txt"
        temporary = game_path / f".eula-{uuid.uuid4().hex}.tmp"
        temporary.write_text("eula=true\n", encoding="utf-8")
        os.replace(temporary, target)
