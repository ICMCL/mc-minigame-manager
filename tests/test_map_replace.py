import hashlib
import json
import uuid
from pathlib import Path

from fastapi.testclient import TestClient

from mc_manager.app import create_app
from mc_manager.config import Settings
from mc_manager.reconcile import Reconciler
from mc_manager.runtime.fake import FakeRuntime
from mc_manager.worker import Worker
from tests.conftest import make_map_zip, make_resource_pack_zip


def test_put_replaces_map_files_preserves_settings_and_existing_games(
    app_client: tuple[TestClient, Worker, FakeRuntime],
    settings: Settings,
) -> None:
    client, worker, _ = app_client
    original_zip = make_map_zip(
        {
            "level.dat": b"level-v1",
            "region/r.0.0.mca": b"old-region",
        }
    )
    created = client.post(
        "/api/maps",
        data={
            "name": "Spleef Arena",
            "mc_version": "1.20.4",
            "paper_build": "497",
            "server_settings": json.dumps({"pvp": False, "max_players": 16}),
        },
        files={"map": ("spleef.zip", original_zip, "application/zip")},
    )
    assert created.status_code == 201, created.text
    map_id = created.json()["map_id"]

    # Create a game from v1 before replacing the map
    game_v1_resp = client.post("/api/games", json={"map_id": map_id, "name": "Match 1"})
    assert game_v1_resp.status_code == 202
    game_v1_id = game_v1_resp.json()["game_id"]
    assert worker.run_once()

    # Replace the map with v2 while Match 1 exists
    updated_zip = make_map_zip(
        {
            "level.dat": b"level-v2",
            "region/r.0.0.mca": b"new-region",
            "datapacks/arena.txt": b"v2-datapack",
        }
    )
    replaced = client.put(
        f"/api/maps/{map_id}",
        data={"mc_version": "1.20.4"},
        files={"map": ("spleef-v2.zip", updated_zip, "application/zip")},
    )
    assert replaced.status_code == 200, replaced.text
    body = replaced.json()
    assert body["map_id"] == map_id
    assert body["name"] == "Spleef Arena"
    assert body["mc_version"] == "1.20.4"
    assert body["paper_build"] == "497"
    assert body["java_major"] == 21
    assert body["server_settings"]["pvp"] is False
    assert body["server_settings"]["max_players"] == 16

    map_dir = settings.map_root / str(map_id)
    assert (map_dir / "world" / "level.dat").read_bytes() == b"level-v2"
    assert (map_dir / "world" / "region" / "r.0.0.mca").read_bytes() == b"new-region"
    assert (map_dir / "world" / "datapacks" / "arena.txt").read_bytes() == b"v2-datapack"
    props = (map_dir / "server.properties").read_text(encoding="utf-8")
    assert "pvp=false" in props
    assert "max-players=16" in props

    # Existing game v1 still has v1 files
    game_v1_dir = settings.game_root / str(game_v1_id)
    assert (game_v1_dir / "world" / "level.dat").read_bytes() == b"level-v1"

    # New game created after replacement gets v2 files
    game_v2_resp = client.post("/api/games", json={"map_id": map_id, "name": "Match 2"})
    assert game_v2_resp.status_code == 202
    game_v2_id = game_v2_resp.json()["game_id"]
    assert worker.run_once()
    game_v2_dir = settings.game_root / str(game_v2_id)
    assert (game_v2_dir / "world" / "level.dat").read_bytes() == b"level-v2"
    assert (game_v2_dir / "world" / "datapacks" / "arena.txt").read_bytes() == b"v2-datapack"


def test_chunked_upload_replaces_map_and_handles_resource_pack_modes(
    tmp_path: Path,
) -> None:
    settings = Settings(
        database_url=f"sqlite:///{tmp_path / 'manager.db'}",
        storage_root=tmp_path / "storage",
        port_min=31000,
        port_max=31002,
        runtime_backend="fake",
        resource_pack_base_url="https://packs.example.com",
    )
    app = create_app(settings)
    with TestClient(app) as client:
        pack_v1 = make_resource_pack_zip(22)
        created = client.post(
            "/api/maps",
            data={
                "name": "Parkour",
                "mc_version": "1.20.4",
                "paper_build": "497",
                "resource_pack_required": "true",
                "resource_pack_prompt": "Need textures",
            },
            files={
                "map": ("parkour.zip", make_map_zip({"level.dat": b"v1"}), "application/zip"),
                "resource_pack": ("parkour-pack.zip", pack_v1, "application/zip"),
            },
        )
        assert created.status_code == 201, created.text
        map_id = created.json()["map_id"]

        # 1. Chunked replace with keep_resource_pack=True preserves original pack
        v2_bytes = make_map_zip({"level.dat": b"v2"})
        upload_id = str(uuid.uuid4())
        init = client.post(
            f"/api/uploads/{upload_id}",
            json={
                "replace_map_id": map_id,
                "keep_resource_pack": True,
                "map_size": len(v2_bytes),
                "mc_version": "1.20.4",
            },
        )
        assert init.status_code == 201, init.text
        put_chunk = client.put(
            f"/api/uploads/{upload_id}/map/0",
            headers={"X-Chunk-SHA256": hashlib.sha256(v2_bytes).hexdigest()},
            content=v2_bytes,
        )
        assert put_chunk.status_code == 204
        done = client.post(f"/api/uploads/{upload_id}/complete")
        assert done.status_code == 200, done.text
        assert done.json() == {
            "map_id": map_id,
            "name": "Parkour",
            "mc_version": "1.20.4",
        }
        detail = client.get(f"/api/maps/{map_id}").json()
        assert detail["resource_pack"] is not None
        assert detail["resource_pack"]["filename"] == "parkour-pack.zip"
        assert detail["resource_pack"]["required"] is True
        assert detail["resource_pack"]["prompt"] == "Need textures"

        # 2. Chunked replace with new resource pack replaces it
        v3_bytes = make_map_zip({"level.dat": b"v3"})
        pack_v2 = make_resource_pack_zip(34)
        upload_id_2 = str(uuid.uuid4())
        init_2 = client.post(
            f"/api/uploads/{upload_id_2}",
            json={
                "replace_map_id": map_id,
                "keep_resource_pack": True,
                "map_size": len(v3_bytes),
                "resource_pack_size": len(pack_v2),
                "resource_pack_filename": "new-pack.zip",
                "resource_pack_required": False,
                "resource_pack_prompt": "Updated pack",
                "mc_version": "1.21.4",
                "paper_build": "212",
            },
        )
        assert init_2.status_code == 201, init_2.text
        assert (
            client.put(
                f"/api/uploads/{upload_id_2}/map/0",
                headers={"X-Chunk-SHA256": hashlib.sha256(v3_bytes).hexdigest()},
                content=v3_bytes,
            ).status_code
            == 204
        )
        assert (
            client.put(
                f"/api/uploads/{upload_id_2}/resource_pack/0",
                headers={"X-Chunk-SHA256": hashlib.sha256(pack_v2).hexdigest()},
                content=pack_v2,
            ).status_code
            == 204
        )
        done_2 = client.post(f"/api/uploads/{upload_id_2}/complete")
        assert done_2.status_code == 200, done_2.text
        detail_2 = client.get(f"/api/maps/{map_id}").json()
        assert detail_2["mc_version"] == "1.21.4"
        assert detail_2["java_major"] == 21
        assert detail_2["paper_build"] == "212"
        assert detail_2["resource_pack"]["filename"] == "new-pack.zip"
        assert detail_2["resource_pack"]["pack_format"] == 34
        assert detail_2["resource_pack"]["required"] is False
        assert detail_2["resource_pack"]["prompt"] == "Updated pack"

        # 3. Replace with keep_resource_pack=False removes resource pack
        removed = client.put(
            f"/api/maps/{map_id}",
            data={"mc_version": "1.21.4", "keep_resource_pack": "false"},
            files={"map": ("v4.zip", make_map_zip({"level.dat": b"v4"}), "application/zip")},
        )
        assert removed.status_code == 200, removed.text
        assert removed.json()["resource_pack"] is None


def test_replace_map_rejects_generated_busy_missing_and_invalid_zip(
    app_client: tuple[TestClient, Worker, FakeRuntime],
    settings: Settings,
    upload_map,
) -> None:
    client, worker, _ = app_client

    # Missing map
    missing = client.put(
        "/api/maps/99999",
        data={"mc_version": "1.20.4"},
        files={"map": ("map.zip", make_map_zip(), "application/zip")},
    )
    assert missing.status_code == 404

    # Generated map rejected at both chunked init and PUT
    generated = client.post(
        "/api/maps/generated",
        json={"name": "Survival", "mc_version": "1.20.4", "paper_build": "497"},
    )
    assert generated.status_code == 201
    gen_id = generated.json()["map_id"]

    gen_put = client.put(
        f"/api/maps/{gen_id}",
        data={"mc_version": "1.20.4"},
        files={"map": ("map.zip", make_map_zip(), "application/zip")},
    )
    assert gen_put.status_code == 422
    assert gen_put.json()["error"]["code"] == "map_not_uploaded"

    gen_chunk_init = client.post(
        f"/api/uploads/{uuid.uuid4()}",
        json={"replace_map_id": gen_id, "map_size": 100},
    )
    assert gen_chunk_init.status_code == 422
    assert gen_chunk_init.json()["error"]["code"] == "map_not_uploaded"

    # Busy map (pending create_game task)
    map_id = upload_map(client, make_map_zip({"level.dat": b"keep-me"}))
    pending_game = client.post("/api/games", json={"map_id": map_id})
    assert pending_game.status_code == 202
    busy = client.put(
        f"/api/maps/{map_id}",
        data={"mc_version": "1.20.4"},
        files={"map": ("map.zip", make_map_zip({"level.dat": b"v2"}), "application/zip")},
    )
    assert busy.status_code == 409
    assert busy.json()["error"]["code"] == "map_busy"
    assert worker.run_once()

    # Invalid ZIP leaves original map intact
    invalid_zip = make_map_zip({"readme.txt": b"no level.dat"})
    failed = client.put(
        f"/api/maps/{map_id}",
        data={"mc_version": "1.20.4"},
        files={"map": ("bad.zip", invalid_zip, "application/zip")},
    )
    assert failed.status_code == 422
    assert (settings.map_root / str(map_id) / "world" / "level.dat").read_bytes() == b"keep-me"
    assert client.get(f"/api/maps/{map_id}").json()["state"] == "ready"


def test_reconciler_recovers_interrupted_map_replacement(
    app_client: tuple[TestClient, Worker, FakeRuntime],
    settings: Settings,
    upload_map,
) -> None:
    client, worker, runtime = app_client
    map_id = upload_map(client, make_map_zip({"level.dat": b"original"}))
    map_dir = settings.map_root / str(map_id)
    old_dir = settings.map_root / f".replace-map-{map_id}-old-{'a' * 32}.tmp"
    new_dir = settings.map_root / f".replace-map-{map_id}-new-{'b' * 32}.tmp"
    map_dir.rename(old_dir)
    new_dir.mkdir()
    (new_dir / "partial.txt").write_text("incomplete", encoding="utf-8")

    Reconciler(settings, worker.database, runtime).run()

    assert map_dir.is_dir()
    assert (map_dir / "world" / "level.dat").read_bytes() == b"original"
    assert not old_dir.exists()
    assert not new_dir.exists()


def test_map_icon_detection_and_download(
    app_client: tuple[TestClient, Worker, FakeRuntime],
    upload_map,
) -> None:
    client, _, _ = app_client
    png_bytes = b"\x89PNG\r\n\x1a\n" + b"\x00" * 32

    with_icon_id = upload_map(
        client,
        make_map_zip({"level.dat": b"world-a", "icon.png": png_bytes}),
    )
    without_icon_id = upload_map(
        client,
        make_map_zip({"level.dat": b"world-b"}),
    )
    invalid_icon_id = upload_map(
        client,
        make_map_zip({"level.dat": b"world-c", "icon.png": b"<svg>not-a-png</svg>"}),
    )

    listed = {item["map_id"]: item for item in client.get("/api/maps").json()}
    assert listed[with_icon_id]["has_icon"] is True
    assert listed[without_icon_id]["has_icon"] is False
    assert listed[invalid_icon_id]["has_icon"] is False

    assert client.get(f"/api/maps/{with_icon_id}").json()["has_icon"] is True
    icon_resp = client.get(f"/api/maps/{with_icon_id}/icon")
    assert icon_resp.status_code == 200
    assert icon_resp.headers["content-type"] == "image/png"
    assert icon_resp.content == png_bytes

    assert client.get(f"/api/maps/{without_icon_id}/icon").status_code == 404
    assert client.get(f"/api/maps/{invalid_icon_id}/icon").status_code == 404


def test_map_description_create_update_replace_and_clear(
    app_client: tuple[TestClient, Worker, FakeRuntime],
) -> None:
    client, _, _ = app_client
    uploaded = client.post(
        "/api/maps",
        data={
            "name": "Parkour Tower",
            "mc_version": "1.20.4",
            "paper_build": "497",
            "description": "  2-6 人跑酷挑战\n注意不要摔落  ",
        },
        files={"map": ("parkour.zip", make_map_zip({"level.dat": b"v1"}), "application/zip")},
    )
    assert uploaded.status_code == 201, uploaded.text
    map_id = uploaded.json()["map_id"]
    assert client.get(f"/api/maps/{map_id}").json()["description"] == "2-6 人跑酷挑战\n注意不要摔落"

    # Replacing map files preserves existing description
    replaced = client.put(
        f"/api/maps/{map_id}",
        data={"mc_version": "1.20.4"},
        files={"map": ("parkour-v2.zip", make_map_zip({"level.dat": b"v2"}), "application/zip")},
    )
    assert replaced.status_code == 200, replaced.text
    assert replaced.json()["description"] == "2-6 人跑酷挑战\n注意不要摔落"

    # Updating and clearing description via PATCH
    edited = client.patch(f"/api/maps/{map_id}", json={"description": "已更新简介"})
    assert edited.status_code == 200, edited.text
    assert edited.json()["description"] == "已更新简介"

    cleared = client.patch(f"/api/maps/{map_id}", json={"description": "   "})
    assert cleared.status_code == 200, cleared.text
    assert cleared.json()["description"] is None

    # Generated map also accepts description
    generated = client.post(
        "/api/maps/generated",
        json={
            "name": "Speedrun Seed",
            "mc_version": "1.20.4",
            "paper_build": "497",
            "description": "随机速通模板",
        },
    )
    assert generated.status_code == 201, generated.text
    gen_id = generated.json()["map_id"]
    assert client.get(f"/api/maps/{gen_id}").json()["description"] == "随机速通模板"


