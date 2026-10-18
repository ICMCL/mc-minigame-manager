import json
import shutil
import stat
import struct
import unicodedata
import zipfile
import zlib
from pathlib import Path, PurePosixPath
from typing import cast

from mc_manager.config import Settings
from mc_manager.errors import ValidationError


class SafeZipExtractor:
    def __init__(self, settings: Settings) -> None:
        self.settings = settings

    @staticmethod
    def _validate_name(name: str) -> PurePosixPath:
        normalized = name.replace("\\", "/")
        if any(unicodedata.category(character) == "Cc" for character in normalized):
            raise ValidationError("unsafe_archive_path", "压缩包路径不能包含控制字符")
        path = PurePosixPath(normalized)
        if path.is_absolute() or ".." in path.parts or not path.parts:
            raise ValidationError("unsafe_archive_path", f"压缩包包含非法路径: {name}")
        if path.parts[0].endswith(":"):
            raise ValidationError("unsafe_archive_path", f"压缩包包含绝对路径: {name}")
        return path

    def extract(self, archive: Path, destination: Path) -> None:
        destination.mkdir(parents=True, exist_ok=False)
        try:
            with zipfile.ZipFile(archive) as bundle:
                infos = bundle.infolist()
                if len(infos) > self.settings.max_archive_files:
                    raise ValidationError("too_many_files", "压缩包文件数量超过限制")
                total = sum(info.file_size for info in infos)
                compressed_total = sum(info.compress_size for info in infos)
                if total > self.settings.max_extracted_bytes:
                    raise ValidationError("archive_too_large", "压缩包展开后超过总大小限制")
                ratio = total / max(compressed_total, 1)
                if ratio > self.settings.max_compression_ratio:
                    raise ValidationError(
                        "compression_bomb",
                        f"ZIP 总压缩比 {ratio:.1f} 超过安全限制 "
                        f"{self.settings.max_compression_ratio:g}",
                    )
                for info in infos:
                    relative = self._validate_name(info.filename)
                    mode = info.external_attr >> 16
                    file_type = stat.S_IFMT(mode)
                    if file_type == stat.S_IFLNK:
                        raise ValidationError("symlink_not_allowed", "压缩包中禁止符号链接")
                    if file_type not in {0, stat.S_IFREG, stat.S_IFDIR}:
                        raise ValidationError("special_file_not_allowed", "压缩包中禁止特殊文件")
                    if info.file_size > self.settings.max_single_file_bytes:
                        raise ValidationError(
                            "file_too_large", f"文件超过大小限制: {info.filename}"
                        )

                    target = destination.joinpath(*relative.parts)
                    if info.is_dir():
                        target.mkdir(parents=True, exist_ok=True)
                        continue
                    target.parent.mkdir(parents=True, exist_ok=True)
                    with bundle.open(info) as source, target.open("xb") as output:
                        shutil.copyfileobj(source, output, length=1024 * 1024)
        except Exception:
            shutil.rmtree(destination, ignore_errors=True)
            raise

    def validate_resource_pack(self, archive: Path) -> int:
        if archive.stat().st_size > self.settings.max_resource_pack_bytes:
            raise ValidationError(
                "resource_pack_too_large", "客户端资源包不能超过 250 MiB"
            )
        try:
            bundle = zipfile.ZipFile(archive)
        except zipfile.BadZipFile as error:
            raise ValidationError(
                "resource_pack_invalid_zip", "客户端资源包不是有效的 ZIP"
            ) from error
        with bundle:
            infos = bundle.infolist()
            if len(infos) > self.settings.max_archive_files:
                raise ValidationError("too_many_files", "资源包文件数量超过限制")
            metadata_entries: list[zipfile.ZipInfo] = []
            total = 0
            compressed_total = 0
            for info in infos:
                relative = self._validate_name(info.filename)
                if info.flag_bits & 0x1:
                    raise ValidationError(
                        "encrypted_resource_pack", "客户端资源包不能包含加密文件"
                    )
                mode = info.external_attr >> 16
                file_type = stat.S_IFMT(mode)
                if file_type == stat.S_IFLNK:
                    raise ValidationError("symlink_not_allowed", "资源包中禁止符号链接")
                if file_type not in {0, stat.S_IFREG, stat.S_IFDIR}:
                    raise ValidationError("special_file_not_allowed", "资源包中禁止特殊文件")
                total += info.file_size
                compressed_total += info.compress_size
                if relative.parts == ("pack.mcmeta",):
                    metadata_entries.append(info)

            metadata_info = metadata_entries[0] if len(metadata_entries) == 1 else None
            raw_metadata: bytes | None = None
            ratio = total / max(compressed_total, 1)
            if (
                total > self.settings.max_extracted_bytes
                or ratio > self.settings.max_compression_ratio
            ):
                raw_metadata, metadata_size = self._scan_raw_resource_pack(
                    archive, infos, metadata_info, compressed_total
                )
            else:
                metadata_size = (
                    metadata_info.file_size if metadata_info is not None else 0
                )

            if len(metadata_entries) != 1 or metadata_info is None:
                raise ValidationError(
                    "resource_pack_metadata_invalid",
                    "资源包 ZIP 根目录必须且只能包含一个 pack.mcmeta",
                )
            if raw_metadata is None and metadata_size > 1024 * 1024:
                raw_metadata, metadata_size = self._scan_raw_resource_pack(
                    archive, infos, metadata_info, compressed_total
                )
            if metadata_size > 1024 * 1024:
                raise ValidationError("resource_pack_metadata_too_large", "pack.mcmeta 过大")
            try:
                if raw_metadata is None:
                    try:
                        raw_metadata = bundle.read(metadata_info)
                    except (RuntimeError, zipfile.BadZipFile, zlib.error):
                        raw_metadata, metadata_size = self._scan_raw_resource_pack(
                            archive, infos, metadata_info, compressed_total
                        )
                        if metadata_size > 1024 * 1024:
                            raise ValidationError(
                                "resource_pack_metadata_too_large", "pack.mcmeta 过大"
                            ) from None
                assert raw_metadata is not None
                metadata = json.loads(raw_metadata.decode("utf-8-sig"))
                if not isinstance(metadata, dict):
                    raise TypeError("metadata must be a mapping")
                metadata_dict = cast(dict[str, object], metadata)
                raw_pack = metadata_dict["pack"]
                if not isinstance(raw_pack, dict):
                    raise TypeError("pack section must be a mapping")
                pack = cast(dict[str, object], raw_pack)
                pack_format = pack.get("pack_format")
                if pack_format is None and "min_format" in pack:
                    min_format = pack["min_format"]
                    if isinstance(min_format, list):
                        min_format_items = cast(list[object], min_format)
                        pack_format = min_format_items[0] if min_format_items else None
                    else:
                        pack_format = min_format
            except (
                KeyError,
                TypeError,
                RuntimeError,
                UnicodeDecodeError,
                json.JSONDecodeError,
                zipfile.BadZipFile,
            ) as error:
                raise ValidationError(
                    "resource_pack_metadata_invalid", "pack.mcmeta 不是有效的资源包元数据"
                ) from error
            if (
                not isinstance(pack_format, int)
                or isinstance(pack_format, bool)
                or pack_format < 1
            ):
                raise ValidationError(
                    "resource_pack_metadata_invalid", "pack.pack_format 必须是整数"
                )
            return pack_format

    def _scan_raw_resource_pack(
        self,
        archive: Path,
        infos: list[zipfile.ZipInfo],
        metadata_info: zipfile.ZipInfo | None,
        compressed_total: int,
    ) -> tuple[bytes | None, int]:
        archive_size = archive.stat().st_size
        actual_total = 0
        metadata_chunks: list[bytes] | None = (
            [] if metadata_info is not None else None
        )
        metadata_size = 0
        try:
            with archive.open("rb") as raw_file:
                for info in infos:
                    if info.is_dir() and info.compress_size == 0:
                        continue
                    if info.header_offset < 0 or info.header_offset + 30 > archive_size:
                        raise zipfile.BadZipFile("Invalid local header offset")
                    raw_file.seek(info.header_offset)
                    header = raw_file.read(30)
                    if len(header) != 30 or header[:4] != b"PK\x03\x04":
                        raise zipfile.BadZipFile("Invalid local file header")
                    fnlen, exlen = struct.unpack_from("<HH", header, 26)
                    data_offset = info.header_offset + 30 + fnlen + exlen
                    if (
                        info.compress_size < 0
                        or data_offset + info.compress_size > archive_size
                    ):
                        raise zipfile.BadZipFile("Entry payload exceeds archive bounds")
                    raw_file.seek(data_offset)
                    if info.compress_type == zipfile.ZIP_STORED:
                        decompressor = None
                    elif info.compress_type == zipfile.ZIP_DEFLATED:
                        decompressor = zlib.decompressobj(-15)
                    else:
                        raise zipfile.BadZipFile("Unsupported compression method")

                    is_metadata = info is metadata_info
                    remaining = info.compress_size
                    while remaining > 0:
                        chunk = raw_file.read(min(65536, remaining))
                        if not chunk:
                            raise zipfile.BadZipFile("Unexpected EOF in zip entry")
                        remaining -= len(chunk)
                        budget = self.settings.max_extracted_bytes - actual_total
                        if decompressor is not None:
                            decoded = decompressor.decompress(chunk, max(budget, 0) + 1)
                        else:
                            decoded = chunk
                        actual_total += len(decoded)
                        if actual_total > self.settings.max_extracted_bytes:
                            raise ValidationError(
                                "resource_pack_expanded_too_large", "资源包展开后过大"
                            )
                        if is_metadata and metadata_chunks is not None:
                            if metadata_size <= 1024 * 1024:
                                metadata_chunks.append(
                                    decoded[: max(1024 * 1024 + 1 - metadata_size, 0)]
                                )
                            metadata_size += len(decoded)
                    if decompressor is not None:
                        flushed = decompressor.flush()
                        actual_total += len(flushed)
                        if actual_total > self.settings.max_extracted_bytes:
                            raise ValidationError(
                                "resource_pack_expanded_too_large", "资源包展开后过大"
                            )
                        if is_metadata and metadata_chunks is not None and flushed:
                            if metadata_size <= 1024 * 1024:
                                metadata_chunks.append(
                                    flushed[: max(1024 * 1024 + 1 - metadata_size, 0)]
                                )
                            metadata_size += len(flushed)
        except (OSError, zipfile.BadZipFile, zlib.error) as error:
            raise ValidationError(
                "resource_pack_metadata_invalid", "pack.mcmeta 不是有效的资源包元数据"
            ) from error

        ratio = actual_total / max(compressed_total, 1)
        if ratio > self.settings.max_compression_ratio:
            raise ValidationError(
                "compression_bomb",
                f"资源包 ZIP 总压缩比 {ratio:.1f} 超过安全限制 "
                f"{self.settings.max_compression_ratio:g}",
            )
        return (
            b"".join(metadata_chunks) if metadata_chunks is not None else None,
            metadata_size,
        )

    @staticmethod
    def validate_map_layout(directory: Path) -> None:
        found_level = any(
            path.name == "level.dat" and path.is_file()
            for path in directory.rglob("level.dat")
        )
        if not found_level:
            raise ValidationError("invalid_map", "地图压缩包中未找到 level.dat")
