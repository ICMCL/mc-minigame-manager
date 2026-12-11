import io
import random
import stat
import struct
import zipfile
import zlib
from pathlib import Path

import pytest

from mc_manager.config import Settings
from mc_manager.errors import ValidationError
from mc_manager.services.archive import SafeZipExtractor
from tests.conftest import make_map_zip, make_resource_pack_zip


@pytest.mark.parametrize(
    "name",
    [
        "../escape.txt",
        "/absolute.txt",
        "C:/windows.txt",
        "world\nresource-pack=https:/attacker.invalid/level.dat",
        "world\u0085resource-pack=https:/attacker.invalid/level.dat",
    ],
)
def test_rejects_unsafe_paths(tmp_path: Path, settings: Settings, name: str) -> None:
    archive = tmp_path / "bad.zip"
    archive.write_bytes(make_map_zip({name: b"bad", "level.dat": b"level"}))
    with pytest.raises(ValidationError, match=r"非法路径|绝对路径|控制字符"):
        SafeZipExtractor(settings).extract(archive, tmp_path / "out")
    assert not (tmp_path / "escape.txt").exists()


def test_requires_level_dat(tmp_path: Path) -> None:
    directory = tmp_path / "map"
    directory.mkdir()
    (directory / "readme.txt").write_text("not a world")
    with pytest.raises(ValidationError, match=r"level\.dat"):
        SafeZipExtractor.validate_map_layout(directory)


def test_rejects_symlink_entry(tmp_path: Path, settings: Settings) -> None:
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        info = zipfile.ZipInfo("world/link")
        info.create_system = 3
        info.external_attr = (stat.S_IFLNK | 0o777) << 16
        archive.writestr(info, "../../outside")
    source = tmp_path / "symlink.zip"
    source.write_bytes(buffer.getvalue())
    with pytest.raises(ValidationError, match="符号链接"):
        SafeZipExtractor(settings).extract(source, tmp_path / "out")


def test_validates_resource_pack_metadata(tmp_path: Path, settings: Settings) -> None:
    source = tmp_path / "pack.zip"
    source.write_bytes(make_resource_pack_zip(pack_format=22))
    assert SafeZipExtractor(settings).validate_resource_pack(source) == 22


def test_accepts_utf8_bom_resource_pack_metadata(
    tmp_path: Path, settings: Settings
) -> None:
    source = tmp_path / "bom-pack.zip"
    with zipfile.ZipFile(source, "w") as archive:
        archive.writestr(
            "pack.mcmeta",
            b'\xef\xbb\xbf{"pack":{"pack_format":7,"description":"Map pack"}}',
        )

    assert SafeZipExtractor(settings).validate_resource_pack(source) == 7


def test_accepts_highly_compressible_file_in_normal_map(
    tmp_path: Path, settings: Settings
) -> None:
    source = tmp_path / "normal-map.zip"
    with zipfile.ZipFile(source, "w", compression=zipfile.ZIP_DEFLATED) as archive:
        archive.writestr("level.dat", random.Random(0).randbytes(256 * 1024))
        archive.writestr(
            "datapacks/functions.mcfunction",
            b"scoreboard players add @s x 1\n" * 20_000,
        )
    destination = tmp_path / "out"
    SafeZipExtractor(settings).extract(source, destination)
    assert (destination / "level.dat").is_file()


def test_rejects_archive_with_excessive_total_compression_ratio(
    tmp_path: Path, settings: Settings
) -> None:
    source = tmp_path / "bomb.zip"
    with zipfile.ZipFile(source, "w", compression=zipfile.ZIP_DEFLATED) as archive:
        archive.writestr("level.dat", b"0" * 2 * 1024 * 1024)
    with pytest.raises(ValidationError, match="ZIP 总压缩比"):
        SafeZipExtractor(settings).extract(source, tmp_path / "out")


@pytest.mark.parametrize(
    ("files", "message"),
    [
        ({"nested/pack.mcmeta": b'{}'}, "根目录"),
        ({"pack.mcmeta": b'{}'}, "元数据"),
        ({"pack.mcmeta": b'{"pack":{"pack_format":true}}'}, "必须是整数"),
    ],
)
def test_rejects_invalid_resource_pack_metadata(
    tmp_path: Path,
    settings: Settings,
    files: dict[str, bytes],
    message: str,
) -> None:
    source = tmp_path / "bad-pack.zip"
    source.write_bytes(make_map_zip(files))
    with pytest.raises(ValidationError, match=message):
        SafeZipExtractor(settings).validate_resource_pack(source)


def test_accepts_obfuscated_resource_pack_headers(
    tmp_path: Path, settings: Settings
) -> None:
    mcmeta = b'{"pack":{"pack_format":84,"min_format":[84,0],"description":"Obfuscated"}}'
    compressed_mcmeta = zlib.compress(mcmeta)[2:-4]
    local_header = struct.pack(
        "<4sHHHHHIIIHH",
        b"PK\x03\x04",
        0,
        0,
        0,
        0,
        0,
        0,
        0,
        0,
        0,
        0,
    )
    name_bytes = b"pack.mcmeta"
    cd_offset = len(local_header) + len(compressed_mcmeta)
    central_header = (
        struct.pack(
            "<4sHHHHHHIIIHHHHHII",
            b"PK\x01\x02",
            20,
            20,
            0,
            zipfile.ZIP_DEFLATED,
            0,
            0,
            0x12345678,
            len(compressed_mcmeta),
            0xFFFFFF7F,
            len(name_bytes),
            0,
            0,
            0,
            0,
            0,
            0,
        )
        + name_bytes
    )
    eocd = struct.pack(
        "<4sHHHHIIH",
        b"PK\x05\x06",
        0,
        0,
        1,
        1,
        len(central_header),
        cd_offset,
        0,
    )
    source = tmp_path / "obfuscated-pack.zip"
    source.write_bytes(local_header + compressed_mcmeta + central_header + eocd)

    assert SafeZipExtractor(settings).validate_resource_pack(source) == 84


def test_extract_translates_archive_format_errors_to_validation_errors(
    tmp_path: Path, settings: Settings
) -> None:
    extractor = SafeZipExtractor(settings)

    rar = tmp_path / "disguised.zip"
    rar.write_bytes(b"Rar!\x1a\x07\x00fake")
    with pytest.raises(ValidationError, match="RAR") as rar_err:
        extractor.extract(rar, tmp_path / "out-rar")
    assert rar_err.value.code == "invalid_zip"

    name = b"level.dat"
    local = (
        struct.pack("<4sHHHHHIIIHH", b"PK\x03\x04", 20, 1, 0, 0, 0, 0, 1, 1, len(name), 0)
        + name
    )
    central = (
        struct.pack(
            "<4sHHHHHHIIIHHHHHII",
            b"PK\x01\x02", 20, 20, 1, 0, 0, 0, 0, 1, 1, len(name), 0, 0, 0, 0, 0, 0,
        )
        + name
    )
    eocd = struct.pack("<4sHHHHIIH", b"PK\x05\x06", 0, 0, 1, 1, len(central), len(local) + 1, 0)
    encrypted = tmp_path / "encrypted.zip"
    encrypted.write_bytes(local + b"x" + central + eocd)
    with pytest.raises(ValidationError, match="加密") as enc_err:
        extractor.extract(encrypted, tmp_path / "out-enc")
    assert enc_err.value.code == "encrypted_archive"

    dup_buf = io.BytesIO()
    with zipfile.ZipFile(dup_buf, "w") as archive:
        archive.writestr("level.dat", b"one")
        with pytest.warns(UserWarning, match="Duplicate name"):
            archive.writestr("level.dat", b"two")
    duplicate = tmp_path / "duplicate.zip"
    duplicate.write_bytes(dup_buf.getvalue())
    with pytest.raises(ValidationError, match="重复或路径冲突") as dup_err:
        extractor.extract(duplicate, tmp_path / "out-dup")
    assert dup_err.value.code == "duplicate_archive_entry"

    with pytest.raises(ValidationError, match="RAR") as pack_rar_err:
        extractor.validate_resource_pack(rar)
    assert pack_rar_err.value.code == "resource_pack_invalid_zip"

    nested_buf = io.BytesIO()
    with zipfile.ZipFile(nested_buf, "w") as archive:
        archive.writestr("MyPack/pack.mcmeta", '{"pack":{"pack_format":22}}')
    nested_pack = tmp_path / "nested-pack.zip"
    nested_pack.write_bytes(nested_buf.getvalue())
    with pytest.raises(ValidationError, match=r"MyPack/pack\.mcmeta") as nested_err:
        extractor.validate_resource_pack(nested_pack)
    assert nested_err.value.code == "resource_pack_metadata_invalid"


