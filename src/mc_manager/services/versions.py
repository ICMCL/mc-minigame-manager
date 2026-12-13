import gzip
import io
import logging
import re
import struct
import zipfile
import zlib
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from typing import Any, Protocol, TypeGuard, cast

import nbtlib  # type: ignore[import-untyped]

from mc_manager.errors import ValidationError
from mc_manager.services.archive import (
    open_zip_archive,
    read_zip_member,
    validate_zip_entry,
)

logger = logging.getLogger(__name__)
MAX_LEVEL_DAT_BYTES = 16 * 1024**2
MINECRAFT_VERSION = re.compile(
    r"^\s*(\d+)\.(\d+)(?:\.(\d+))?(?:[-+][0-9A-Za-z.-]+)?\s*$"
)


@dataclass(frozen=True, slots=True)
class MapArchiveInspection:
    mc_version: str | None
    version_error_code: str | None = None
    version_error_message: str | None = None


def parse_mc_release(mc_version: str) -> tuple[int, int, int] | None:
    match = MINECRAFT_VERSION.fullmatch(mc_version)
    if match is None:
        return None
    major, minor, patch = (int(value or 0) for value in match.groups())
    return (major, minor, patch)


def version_at_least(mc_version: str, minimum: tuple[int, int, int]) -> bool:
    parsed = parse_mc_release(mc_version)
    return parsed is not None and parsed >= minimum


def supports_fabric(mc_version: str) -> bool:
    return version_at_least(mc_version, (1, 14, 0))


def supports_server_replay(mc_version: str) -> bool:
    return version_at_least(mc_version, (1, 17, 1))


def supports_voice_chat(mc_version: str) -> bool:
    return version_at_least(mc_version, (1, 16, 5))


def paper_bundles_spark(mc_version: str) -> bool:
    return version_at_least(mc_version, (1, 21, 0))


def required_java_major(mc_version: str) -> int:
    """Return the Java major required by Paper/Fabric for a Minecraft release."""
    stripped = mc_version.strip()
    match = MINECRAFT_VERSION.fullmatch(mc_version)
    if match is None:
        detail = f"“{stripped}”" if stripped else ""
        raise ValueError(f"无法识别 Minecraft 版本{detail}")
    major, minor, patch = (int(value or 0) for value in match.groups())
    if major == 1:
        if (minor == 7 and patch >= 10) or 8 <= minor <= 11:
            return 8
        if 12 <= minor <= 15 or (minor == 16 and patch <= 4):
            return 11
        if minor == 16 and patch >= 5:
            return 16
        if 17 <= minor <= 19:
            return 17
        if minor == 20 or (minor == 21 and patch <= 11):
            return 21
    elif major == 26 and minor >= 1:
        return 25
    raise ValueError(
        f"Minecraft {stripped} 不在当前 Java 兼容表中 (支持 1.7.10-1.21.11 及 26.1+)"
    )


def _level_dat_files(map_root: Path) -> list[Path]:
    return sorted(
        map_root.rglob("level.dat"),
        key=lambda path: (len(path.parts), path.as_posix()),
    )


def _is_compound(value: object) -> TypeGuard[dict[str, Any]]:
    return isinstance(value, dict)


class _NBTFile(Protocol):
    def parse(self, stream: io.BytesIO, /) -> object: ...


class _NBTReader(Protocol):
    File: _NBTFile

    def load(self, path: Path, /) -> dict[str, Any]: ...


_nbt = cast(_NBTReader, nbtlib)


def read_data_version(map_root: Path) -> int | None:
    """Read Minecraft DataVersion from level.dat without guessing an exact release."""
    for level_dat in _level_dat_files(map_root):
        try:
            document = _nbt.load(level_dat)
            data = document.get("Data")
            if data is None or "DataVersion" not in data:
                continue
            return int(data["DataVersion"])
        except Exception:
            # nbtlib does not expose a stable public base exception across releases.
            logger.warning("Unable to parse DataVersion from %s", level_dat)
    return None


def _missing_version(
    message: str, code: str = "mc_version_required"
) -> MapArchiveInspection:
    return MapArchiveInspection(
        mc_version=None, version_error_code=code, version_error_message=message
    )


def inspect_map_archive(
    archive: Path, *, max_files: int | None = None
) -> MapArchiveInspection:
    with open_zip_archive(archive) as bundle:
        infos = bundle.infolist()
        if max_files is not None and len(infos) > max_files:
            raise ValidationError("too_many_files", "压缩包文件数量超过限制")
        if not any(not info.is_dir() for info in infos):
            raise ValidationError("invalid_map", "地图压缩包为空, 未包含任何文件")
        normalized = [(info, validate_zip_entry(info, label="地图压缩包")) for info in infos]
        top_level = {path.parts[0] for _, path in normalized}
        wrapped = len(top_level) == 1 and not any(
            len(path.parts) == 1 and not info.is_dir() for info, path in normalized
        )

        level_dats: list[tuple[zipfile.ZipInfo, PurePosixPath, PurePosixPath]] = []
        has_pack_mcmeta = has_mcworld = has_world_entry = False
        for info, raw_path in normalized:
            unwrapped = PurePosixPath(*raw_path.parts[1:]) if wrapped else raw_path
            if unwrapped.parts[:1] == ("world",):
                has_world_entry = True
            if info.is_dir():
                continue
            if raw_path.name == "level.dat":
                level_dats.append((info, raw_path, unwrapped))
            elif unwrapped.parts == ("pack.mcmeta",):
                has_pack_mcmeta = True
            elif raw_path.suffix.lower() == ".mcworld":
                has_mcworld = True

        if not level_dats:
            detail = (
                " (检测到 pack.mcmeta, 这似乎是玩家资源包而非世界存档)"
                if has_pack_mcmeta
                else " (检测到基岩版 .mcworld 文件, 仅支持 Minecraft Java 版地图)"
                if has_mcworld
                else ", 请确认上传的是 Minecraft Java 版世界存档"
            )
            raise ValidationError("invalid_map", f"地图压缩包中未找到 level.dat{detail}")

        root_level = next(
            ((i, r) for i, r, u in level_dats if u.parts == ("level.dat",)), None
        )
        if root_level is not None:
            if has_world_entry:
                raise ValidationError(
                    "ambiguous_world_root",
                    "压缩包根目录同时包含 level.dat 和 world 目录, 世界目录结构冲突",
                )
            selected, selected_raw_path = root_level
        else:
            shallow = min(
                ((i, r, u) for i, r, u in level_dats if len(u.parent.parts) == 1),
                key=lambda item: item[2].as_posix(),
                default=None,
            )
            if shallow is None:
                example = min(
                    level_dats, key=lambda item: (len(item[1].parts), item[1].as_posix())
                )[1].as_posix()
                hint = (
                    " (包含 __MACOSX 目录导致外层文件夹无法自动展开, 请直接打包世界目录内容)"
                    if "__MACOSX" in top_level
                    else ", 请确保 level.dat 位于压缩包根目录或一级世界目录内"
                )
                raise ValidationError(
                    "ambiguous_world_root", f"检测到 level.dat 位于“{example}”, 目录层级过深{hint}"
                )
            selected, selected_raw_path = shallow[0], shallow[1]

        display_path = selected_raw_path.as_posix()
        if selected.file_size > MAX_LEVEL_DAT_BYTES:
            return _missing_version(f"无法从 {display_path} 读取版本: 文件大小超过 16 MiB 限制")
        raw = read_zip_member(bundle, selected, MAX_LEVEL_DAT_BYTES + 1)

    if len(raw) > MAX_LEVEL_DAT_BYTES:
        return _missing_version(f"无法从 {display_path} 读取版本: 文件大小超过 16 MiB 限制")
    if raw.startswith(b"\x1f\x8b"):
        try:
            with gzip.GzipFile(fileobj=io.BytesIO(raw)) as gzip_stream:
                raw = gzip_stream.read(MAX_LEVEL_DAT_BYTES + 1)
        except (OSError, EOFError, zlib.error):
            return _missing_version(f"无法解析 {display_path}: GZip 数据已损坏")
        if len(raw) > MAX_LEVEL_DAT_BYTES:
            return _missing_version(f"无法从 {display_path} 读取版本: 解压后超过 16 MiB 限制")

    if len(raw) >= 9:
        storage_version, payload_length = struct.unpack_from("<II", raw, 0)
        if 1 <= storage_version <= 32 and payload_length == len(raw) - 8 and raw[8] == 0x0A:
            return _missing_version(
                f"检测到 {display_path} 为 Minecraft 基岩版存档格式, 当前仅支持 Java 版地图"
            )

    try:
        document = _nbt.File.parse(io.BytesIO(raw))
    except Exception:
        return _missing_version(
            f"无法解析 {display_path}: 不是有效的 Minecraft Java 版存档文件或文件已损坏"
        )

    if not _is_compound(document) or not _is_compound(document.get("Data")):
        return _missing_version(f"{display_path} 缺少有效的世界 Data 结构, 无法识别版本")
    version = document["Data"].get("Version")
    raw_name = str(version.get("Name", "")).strip() if _is_compound(version) else ""
    if not raw_name:
        return _missing_version(
            f"{display_path} 中未记录版本号 (常见于 Minecraft 1.8.9 及更早存档), 无法自动识别版本"
        )
    if MINECRAFT_VERSION.fullmatch(raw_name) is None:
        return _missing_version(
            f"地图版本“{raw_name}”不受支持 (仅支持正式发布版本, 不支持快照或实验版)",
            code="mc_version_unsupported",
        )
    return MapArchiveInspection(mc_version=raw_name)


def read_minecraft_version_from_zip(archive: Path) -> str | None:
    try:
        return inspect_map_archive(archive).mc_version
    except ValidationError:
        return None
