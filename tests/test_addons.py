from __future__ import annotations

import hashlib
import json
import zipfile
from pathlib import Path
from typing import Any

import httpx
import pytest

from mc_manager.enums import MapSourceType, ServerCore
from mc_manager.errors import ValidationError
from mc_manager.schemas import GameAddonConfig
from mc_manager.services.addons import (
    MANAGED_MANIFEST_NAME,
    AddonSyncService,
    ResolvedAddonJar,
    catalog_for_context,
    compute_jvm_heap_mb,
    default_managed_addons,
    parse_jar_metadata,
    resolve_effective_memory,
    validate_game_addon_config,
)
from mc_manager.services.artifacts import ArtifactManager, merged_core_versions
from mc_manager.services.modrinth import ModrinthClient


def _make_jar(path: Path, files: dict[str, str]) -> Path:
    with zipfile.ZipFile(path, "w") as archive:
        archive.writestr("META-INF/MANIFEST.MF", "Manifest-Version: 1.0\n")
        for name, content in files.items():
            archive.writestr(name, content)
    return path


def test_parse_jar_metadata_fabric_paper_and_rejects_client_only(tmp_path: Path) -> None:
    fabric_jar = _make_jar(
        tmp_path / "lithium.jar",
        {
            "fabric.mod.json": json.dumps(
                {
                    "schemaVersion": 1,
                    "id": "lithium",
                    "name": "Lithium",
                    "version": "0.14.0",
                    "environment": "*",
                    "depends": {"minecraft": "~1.21.4"},
                }
            )
        },
    )
    meta = parse_jar_metadata(fabric_jar)
    assert meta.name == "Lithium"
    assert meta.slug == "lithium"
    assert meta.version == "0.14.0"
    assert meta.supported_cores == (ServerCore.FABRIC,)
    assert meta.mc_versions == ("~1.21.4",)

    client_jar = _make_jar(
        tmp_path / "iris.jar",
        {
            "fabric.mod.json": json.dumps(
                {"id": "iris", "name": "Iris", "version": "1.8.0", "environment": "client"}
            )
        },
    )
    with pytest.raises(ValidationError) as error:
        parse_jar_metadata(client_jar)
    assert error.value.code == "client_only_addon"

    paper_jar = _make_jar(
        tmp_path / "chunky.jar",
        {"paper-plugin.yml": "name: Chunky\nversion: 1.4.0\napi-version: '1.21'\n"},
    )
    paper_meta = parse_jar_metadata(paper_jar)
    assert paper_meta.name == "Chunky"
    assert paper_meta.supported_cores == (ServerCore.PAPER,)
    assert paper_meta.mc_versions == ("1.21",)


def test_catalog_and_validation_rules() -> None:
    fabric_defaults = default_managed_addons(ServerCore.FABRIC, "1.21.4")
    assert fabric_defaults == ["lithium", "ferrite-core", "krypton", "scalablelux", "spark"]
    assert "scalablelux" not in default_managed_addons(ServerCore.FABRIC, "1.20.4")

    paper_catalog = {
        item.key: item
        for item in catalog_for_context(
            ServerCore.PAPER, "1.21.4", source_type=MapSourceType.GENERATED
        )
    }
    assert paper_catalog["spark"].bundled_by_core is True
    assert paper_catalog["spark"].available is False
    assert paper_catalog["chunky"].recommended is True

    with pytest.raises(ValidationError) as err:
        validate_game_addon_config(
            ServerCore.PAPER,
            "1.21.4",
            GameAddonConfig(recording_enabled=True),
            max_container_memory="12g",
        )
    assert err.value.code == "recording_requires_fabric"

    with pytest.raises(ValidationError) as old_err:
        validate_game_addon_config(
            ServerCore.FABRIC,
            "1.12.2",
            GameAddonConfig(),
            max_container_memory="12g",
        )
    assert old_err.value.code == "fabric_unsupported_version"


def test_memory_headroom_and_recording_elevation() -> None:
    assert compute_jvm_heap_mb("2g") == 1638
    assert compute_jvm_heap_mb("4g") == 3276
    container_mem, heap = resolve_effective_memory(
        GameAddonConfig(recording_enabled=True),
        default_memory="2g",
        recording_memory="4g",
        max_container_memory="12g",
    )
    assert container_mem == "4g"
    assert heap == "3276m"


def test_addon_sync_preserves_native_jars_skips_duplicate_dep_and_prunes_stale(
    tmp_path: Path,
) -> None:
    game_path = tmp_path / "game"
    mods_dir = game_path / "mods"
    mods_dir.mkdir(parents=True)

    # Map ships its own native fabric-api jar.
    native_jar = _make_jar(
        mods_dir / "map-bundled-fabric-api.jar",
        {"fabric.mod.json": json.dumps({"id": "fabric-api", "name": "Fabric API"})},
    )
    # Stale managed jar from previous run.
    stale_jar = mods_dir / "__mcm_old-mod-000000000000.jar"
    stale_jar.write_bytes(b"stale")

    source_dir = tmp_path / "cache"
    source_dir.mkdir()
    lithium_src = _make_jar(
        source_dir / "lithium.jar",
        {"fabric.mod.json": json.dumps({"id": "lithium", "name": "Lithium"})},
    )
    dep_src = _make_jar(
        source_dir / "fabric-api.jar",
        {"fabric.mod.json": json.dumps({"id": "fabric-api", "name": "Fabric API"})},
    )

    synced = AddonSyncService().sync_game_addons(
        game_path,
        ServerCore.FABRIC,
        [
            ResolvedAddonJar("lithium", lithium_src, "a" * 64, ("lithium",), False),
            ResolvedAddonJar("fabric-api", dep_src, "b" * 64, ("fabric-api",), True),
        ],
    )
    assert synced == ["mods/__mcm_lithium-aaaaaaaaaaaa.jar"]
    assert native_jar.exists()
    assert not stale_jar.exists()
    assert (mods_dir / "__mcm_lithium-aaaaaaaaaaaa.jar").is_file()
    manifest = json.loads((game_path / MANAGED_MANIFEST_NAME).read_text(encoding="utf-8"))
    assert manifest["files"] == ["mods/__mcm_lithium-aaaaaaaaaaaa.jar"]


def test_modrinth_client_resolves_required_dependencies_and_verifies_sha512(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    jar_a = _make_jar(
        tmp_path / "a.jar",
        {"fabric.mod.json": json.dumps({"id": "server-replay", "name": "ServerReplay"})},
    ).read_bytes()
    jar_b = _make_jar(
        tmp_path / "b.jar",
        {"fabric.mod.json": json.dumps({"id": "fabric-api", "name": "Fabric API"})},
    ).read_bytes()

    sha512_a = hashlib.sha512(jar_a).hexdigest()
    sha512_b = hashlib.sha512(jar_b).hexdigest()

    class _FakeResponse:
        def __init__(self, *, json_data: Any = None, content: bytes = b"") -> None:
            self._json = json_data
            self._content = content
            self.is_redirect = False
            self.status_code = 200

        def raise_for_status(self) -> None:
            return None

        def json(self) -> Any:
            return self._json

        def iter_bytes(self, _chunk_size: int):
            yield self._content

        def __enter__(self) -> _FakeResponse:
            return self

        def __exit__(self, *_args: object) -> None:
            return None

    def fake_get(url: str, **_kwargs: Any) -> _FakeResponse:
        if "/project/qCvSZ8ra/version" in url:
            return _FakeResponse(
                json_data=[
                    {
                        "version_type": "beta",
                        "date_published": "2026-10-01T00:00:00Z",
                        "files": [
                            {
                                "filename": "server-replay.jar",
                                "primary": True,
                                "url": "https://cdn.modrinth.com/data/qCvSZ8ra/server-replay.jar",
                                "hashes": {"sha512": sha512_a},
                            }
                        ],
                        "dependencies": [
                            {"project_id": "P7dR8mSH", "dependency_type": "required"}
                        ],
                    }
                ]
            )
        if "/project/P7dR8mSH/version" in url:
            return _FakeResponse(
                json_data=[
                    {
                        "version_type": "release",
                        "date_published": "2026-10-02T00:00:00Z",
                        "files": [
                            {
                                "filename": "fabric-api.jar",
                                "primary": True,
                                "url": "https://cdn.modrinth.com/data/P7dR8mSH/fabric-api.jar",
                                "hashes": {"sha512": sha512_b},
                            }
                        ],
                        "dependencies": [],
                    }
                ]
            )
        raise AssertionError(f"Unexpected GET {url}")

    def fake_stream(_method: str, url: str, **_kwargs: Any) -> _FakeResponse:
        if "server-replay.jar" in url:
            return _FakeResponse(content=jar_a)
        if "fabric-api.jar" in url:
            return _FakeResponse(content=jar_b)
        raise AssertionError(f"Unexpected stream {url}")

    monkeypatch.setattr(httpx, "get", fake_get)
    monkeypatch.setattr(httpx, "stream", fake_stream)

    client = ModrinthClient(tmp_path / "cache", user_agent="test/1.0")
    jars = client.resolve_project_jars(
        "qCvSZ8ra", slug_hint="server-replay", core=ServerCore.FABRIC, mc_version="1.21.4"
    )
    assert len(jars) == 2
    assert jars[0].slug == "server-replay"
    assert jars[0].is_dependency is False
    assert jars[1].is_dependency is True
    assert jars[0].path.is_file()
    assert jars[1].path.is_file()


def test_ensure_fabric_downloads_and_caches_launcher(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    launcher_bytes = _make_jar(
        tmp_path / "launcher.jar", {"install.properties": "ok=1"}
    ).read_bytes()

    class _FakeResponse:
        def __init__(self, *, json_data: Any = None, content: bytes = b"") -> None:
            self._json = json_data
            self._content = content
            self.is_redirect = False
            self.status_code = 200

        def raise_for_status(self) -> None:
            return None

        def json(self) -> Any:
            return self._json

        def iter_bytes(self, _chunk_size: int):
            yield self._content

        def __enter__(self) -> _FakeResponse:
            return self

        def __exit__(self, *_args: object) -> None:
            return None

    def fake_get(url: str, **_kwargs: Any) -> _FakeResponse:
        if url.endswith("/versions/loader/1.21.4"):
            return _FakeResponse(json_data=[{"loader": {"version": "0.16.10", "stable": True}}])
        if url.endswith("/versions/installer"):
            return _FakeResponse(json_data=[{"version": "1.0.1", "stable": True}])
        if url.endswith("/versions/game"):
            return _FakeResponse(json_data=[{"version": "1.21.4", "stable": True}])
        if url.endswith("/projects/paper"):
            return _FakeResponse(json_data={"versions": {"1.21": ["1.21.4"]}})
        raise AssertionError(f"Unexpected GET {url}")

    def fake_stream(_method: str, url: str, **_kwargs: Any) -> _FakeResponse:
        assert url.endswith("/loader/1.21.4/0.16.10/1.0.1/server/jar")
        return _FakeResponse(content=launcher_bytes)

    monkeypatch.setattr(httpx, "get", fake_get)
    monkeypatch.setattr(httpx, "stream", fake_stream)

    manager = ArtifactManager(tmp_path / "artifacts", user_agent="test/1.0")
    jar_path = manager.ensure_fabric("1.21.4")
    assert jar_path.is_file()
    assert jar_path.name == "fabric-server-mc.1.21.4-loader.0.16.10-launcher.1.0.1.jar"
    assert merged_core_versions("test/1.0") == [("1.21.4", 21, True, True)]

    paper_dir = tmp_path / "artifacts" / "paper"
    paper_dir.mkdir(parents=True, exist_ok=True)
    _make_jar(
        paper_dir / ("a" * 64 + ".jar"),
        {"META-INF/versions.list": "abc\t1.21.4\tpaper-1.21.4.jar\n"},
    )
    _make_jar(paper_dir / ("b" * 64 + ".jar"), {})
    mod_dir = tmp_path / "artifacts" / "modrinth"
    mod_dir.mkdir(parents=True, exist_ok=True)
    _make_jar(
        mod_dir / ("c" * 64 + ".jar"),
        {"fabric.mod.json": json.dumps({"id": "lithium", "name": "Lithium", "version": "0.14.0"})},
    )
    listed = {
        (kind, label, ver)
        for kind, _fn, _sz, label, ver in manager.list_cached_artifacts(
            paper_info_by_sha={"b" * 64: ("1.20.4", "497")}
        )
    }
    assert ("paper", "Paper 1.21.4", None) in listed
    assert ("paper", "Paper 1.20.4", "Build #497") in listed
    assert ("fabric", "Fabric MC 1.21.4", "Loader 0.16.10") in listed
    assert ("modrinth", "Lithium", "0.14.0") in listed
