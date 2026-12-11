import hashlib
import os
import re
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Any, cast
from urllib.parse import urlparse

import httpx

from mc_manager.errors import ValidationError
from mc_manager.services.versions import required_java_major


@dataclass(frozen=True, slots=True)
class PaperArtifact:
    url: str
    sha256: str


RELEASE_VERSION = re.compile(r"^\d+\.\d+(?:\.\d+)?$")


def _fetch_papermc_json(
    endpoint: str,
    user_agent: str,
    subject: str,
    *,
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
            raise ValidationError("papermc_redirect_rejected", "拒绝 PaperMC API 重定向")
        if allow_not_found and getattr(response, "status_code", 200) == 404:
            return None
        response.raise_for_status()
    except httpx.HTTPError as error:
        raise ValidationError(
            "papermc_unavailable", f"暂时无法查询 PaperMC {subject}"
        ) from error
    try:
        return response.json()
    except ValueError as error:
        raise ValidationError("papermc_response_invalid", "PaperMC 返回格式无效") from error


def _parse_release_version(version: str) -> tuple[int, int, int] | None:
    normalized = version.strip()
    if RELEASE_VERSION.fullmatch(normalized) is None:
        return None
    parts = [int(part) for part in normalized.split(".")]
    if len(parts) == 2:
        return (parts[0], parts[1], 0)
    return (parts[0], parts[1], parts[2])


def supported_paper_versions(user_agent: str) -> list[tuple[str, int]]:
    payload = _fetch_papermc_json(
        "https://fill.papermc.io/v3/projects/paper", user_agent, "版本"
    )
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
    payload = _fetch_papermc_json(
        endpoint, user_agent, "build", allow_not_found=allow_not_found
    )
    if payload is None:
        return None
    if not isinstance(payload, list):
        raise ValidationError("papermc_response_invalid", "PaperMC 返回格式无效")
    return cast(list[object], payload)


def _select_build_id(
    builds: list[object], *, allow_unstable: bool = False
) -> int | None:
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
        candidate_builds = _fetch_paper_builds(
            candidate, user_agent, allow_not_found=True
        )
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


class ArtifactManager:
    def __init__(
        self,
        root: Path,
        *,
        user_agent: str,
        allow_unstable: bool = False,
        allowed_hosts: set[str] | None = None,
        max_artifact_bytes: int = 512 * 1024**2,
    ) -> None:
        self.root = root
        self.user_agent = user_agent
        self.allow_unstable = allow_unstable
        self.allowed_hosts = allowed_hosts or {"fill.papermc.io", "fill-data.papermc.io"}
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
        payload = _fetch_paper_builds(
            mc_version, self.user_agent, allow_not_found=True
        )
        build = self._find_build(payload, paper_build) if payload is not None else None
        if build is None or (
            not self.allow_unstable and build.get("channel") != "STABLE"
        ):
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
            with httpx.stream(
                "GET",
                url,
                headers={"User-Agent": self.user_agent},
                timeout=120,
                follow_redirects=False,
            ) as response:
                if response.is_redirect:
                    raise ValidationError("paper_redirect_rejected", "拒绝 Paper 下载重定向")
                response.raise_for_status()
                written = 0
                with temporary.open("xb") as output:
                    for chunk in response.iter_bytes(1024 * 1024):
                        written += len(chunk)
                        if written > self.max_artifact_bytes:
                            raise ValidationError("paper_too_large", "Paper JAR 超过大小限制")
                        output.write(chunk)
            if self._sha256(temporary) != sha256.lower():
                raise ValidationError("paper_checksum_mismatch", "Paper JAR 校验失败")
            os.replace(temporary, destination)
            return destination
        finally:
            if temporary.exists():
                temporary.unlink()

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
