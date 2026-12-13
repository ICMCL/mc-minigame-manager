from __future__ import annotations

import io
import json
import zipfile

import pytest
from fastapi.testclient import TestClient
from pydantic import SecretStr

from mc_manager.app import create_app
from mc_manager.config import Settings
from mc_manager.enums import ServerCore
from mc_manager.runtime.fake import FakeRuntime
from mc_manager.services.modrinth import ModrinthProjectInfo
from mc_manager.worker import Worker


def _make_jar_bytes(files: dict[str, str]) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr("META-INF/MANIFEST.MF", "Manifest-Version: 1.0\n")
        for name, content in files.items():
            zf.writestr(name, content)
    return buf.getvalue()


def _drain_worker(worker: Worker, limit: int = 10) -> int:
    ran = 0
    while ran < limit and worker.run_once():
        ran += 1
    return ran


def test_fabric_auto_start_voice_recordings_download_ticket_and_patch(
    settings: Settings, map_zip: bytes
) -> None:
    configured = settings.model_copy(
        update={
            "api_token": SecretStr("secret-token-for-download-ticket-tests"),
            "public_game_host": "mc.example.com",
            "public_game_port_min": 30000,
        }
    )
    headers = {"Authorization": "Bearer secret-token-for-download-ticket-tests"}
    app = create_app(configured)
    runtime = FakeRuntime()
    with TestClient(app) as client:
        worker = Worker(configured, app.state.database, runtime, worker_id="test-worker")

        # 1) Upload a custom Fabric server mod JAR
        mod_bytes = _make_jar_bytes(
            {
                "fabric.mod.json": json.dumps(
                    {
                        "id": "carpet",
                        "name": "Carpet Mod",
                        "version": "1.4.148",
                        "environment": "*",
                    }
                )
            }
        )
        uploaded_addon = client.post(
            "/api/addons/upload",
            headers=headers,
            data={"default_enabled": "true"},
            files={"file": ("carpet.jar", mod_bytes, "application/java-archive")},
        )
        assert uploaded_addon.status_code == 201, uploaded_addon.text
        addon_id = uploaded_addon.json()["addon_id"]
        assert uploaded_addon.json()["supported_cores"] == ["fabric"]
        assert uploaded_addon.json()["default_enabled"] is True

        # Reject client-only mod upload
        client_mod = _make_jar_bytes(
            {
                "fabric.mod.json": json.dumps(
                    {"id": "sodium", "name": "Sodium", "environment": "client"}
                )
            }
        )
        rejected = client.post(
            "/api/addons/upload",
            headers=headers,
            files={"file": ("sodium.jar", client_mod, "application/java-archive")},
        )
        assert rejected.status_code == 422
        assert rejected.json()["error"]["code"] == "client_only_addon"

        # 2) Upload a 1.21.4 map
        map_res = client.post(
            "/api/maps",
            headers=headers,
            data={"name": "SkyWars", "mc_version": "1.21.4", "paper_build": "100"},
            files={"map": ("map.zip", map_zip, "application/zip")},
        )
        assert map_res.status_code == 201, map_res.text
        map_id = map_res.json()["map_id"]

        # 3) Create Fabric game with recording + voice + custom addon + auto_start
        create_res = client.post(
            "/api/games",
            headers=headers,
            json={
                "map_id": map_id,
                "name": "SkyWars Film Session",
                "server_core": "fabric",
                "auto_start": True,
                "addon_config": {
                    "managed_addons": ["lithium", "ferrite-core"],
                    "custom_addon_ids": [addon_id],
                    "voice_enabled": True,
                    "voice_broadcast_range": 160.0,
                    "recording_enabled": True,
                },
            },
        )
        assert create_res.status_code == 202, create_res.text
        game_id = create_res.json()["game_id"]
        create_task_id = create_res.json()["task_id"]

        # Worker executes CREATE_GAME then chained START
        assert _drain_worker(worker) == 2
        create_task = client.get(f"/api/tasks/{create_task_id}", headers=headers).json()
        assert create_task["status"] == "succeeded"
        start_task_id = create_task["result"]["start_task_id"]
        start_task = client.get(f"/api/tasks/{start_task_id}", headers=headers).json()
        assert start_task["status"] == "succeeded"

        # Verify game is running on Fabric with UDP, 4g memory, voice & replay configs
        game_detail = client.get(f"/api/games/{game_id}", headers=headers).json()
        assert game_detail["server_core"] == "fabric"
        assert game_detail["runtime_state"] == "ready"
        assert game_detail["addon_config"]["recording_enabled"] is True

        game_dir = configured.game_root / str(game_id)
        assert not (game_dir / "bukkit.yml").exists()
        assert "enable-query=false" in (game_dir / "server.properties").read_text(encoding="utf-8")
        vc_text = (game_dir / "config" / "voicechat" / "voicechat-server.properties").read_text(
            encoding="utf-8"
        )
        assert "port=-1" in vc_text
        assert f"voice_host={game_detail['public_address']}" in vc_text
        assert "broadcast_range=160.0" in vc_text
        replay_cfg = json.loads(
            (game_dir / "config" / "server-replay" / "config.json").read_text(encoding="utf-8")
        )
        assert replay_cfg["player_predicate"] == {"type": "all"}
        assert replay_cfg["record_voice_chat"] is True
        assert any(p.name.startswith("__mcm_carpet-") for p in (game_dir / "mods").iterdir())

        run_id = next(iter(runtime.managed_run_ids()))
        spec = runtime.last_spec(run_id)
        assert spec is not None
        assert spec.enable_voice_udp is True
        assert spec.java_memory == "4g"
        assert spec.jvm_heap == "3276m"
        assert spec.recordings_path is not None

        # Cannot PATCH game while running, cannot delete referenced addon
        assert (
            client.patch(
                f"/api/games/{game_id}", headers=headers, json={"name": "Nope"}
            ).status_code
            == 409
        )
        assert client.delete(f"/api/addons/{addon_id}", headers=headers).status_code == 409

        # 4) Simulate ServerReplay writing a Flashback zip to /recordings
        p_dir = spec.recordings_path / "players" / "Alex_00000000-0000-0000-0000-000000000001"
        p_dir.mkdir(parents=True, exist_ok=True)
        replay_file = p_dir / "2026-12-13_01-00.zip"
        with zipfile.ZipFile(replay_file, "w") as zf:
            zf.writestr("metadata.json", json.dumps({"total_ticks": 1200}))
            zf.writestr("c0.bin", b"video-audio-packets")

        # Stop game with backup -> recording is indexed and NOT copied into backup
        stop_res = client.post(
            "/api/stop", headers=headers, json={"game_id": game_id, "backup": True}
        )
        assert stop_res.status_code == 202
        assert _drain_worker(worker) == 1

        game_after = client.get(f"/api/games/{game_id}", headers=headers).json()
        assert game_after["recording_count"] == 1
        backup_id = game_after["backups"][0]["backup_id"]
        backup_dir = configured.backup_root / str(game_id) / backup_id
        assert not list(backup_dir.rglob("*.zip"))

        groups = client.get(f"/api/games/{game_id}/recordings", headers=headers).json()
        assert len(groups) == 1
        assert groups[0]["run_id"] == run_id
        assert groups[0]["voice_recorded"] is True
        rec = groups[0]["recordings"][0]
        assert rec["target_name"] == "Alex"
        assert rec["duration_ms"] == 60_000

        # Signed download ticket works WITHOUT Authorization header
        ticket_res = client.post(
            "/api/downloads/ticket",
            headers=headers,
            json={
                "resource_type": "recording",
                "game_id": game_id,
                "recording_id": rec["recording_id"],
            },
        )
        assert ticket_res.status_code == 200
        dl = client.get(ticket_res.json()["url"])
        assert dl.status_code == 200
        assert dl.content == replay_file.read_bytes()

        # Streaming bundle zip works with ticket
        bundle_ticket = client.post(
            "/api/downloads/ticket",
            headers=headers,
            json={
                "resource_type": "recording_bundle",
                "game_id": game_id,
                "run_id": run_id,
            },
        )
        assert bundle_ticket.status_code == 200
        bundle_dl = client.get(bundle_ticket.json()["url"])
        assert bundle_dl.status_code == 200
        with zipfile.ZipFile(io.BytesIO(bundle_dl.content), "r") as zf:
            assert zf.testzip() is None
            assert "session_meta.json" in zf.namelist()
            assert any(name.startswith("players/") for name in zf.namelist())

        # Soft-delete recording & GC
        assert (
            client.delete(
                f"/api/games/{game_id}/recordings/{rec['recording_id']}", headers=headers
            ).status_code
            == 204
        )
        assert client.get(f"/api/games/{game_id}/recordings", headers=headers).json() == []
        worker.collect_recording_garbage()
        assert not replay_file.exists()

        # 5) Edit game config while stopped (uncheck custom addon, disable recording)
        patched = client.patch(
            f"/api/games/{game_id}",
            headers=headers,
            json={
                "addon_config": {
                    "managed_addons": ["lithium"],
                    "custom_addon_ids": [],
                    "voice_enabled": False,
                    "recording_enabled": False,
                }
            },
        )
        assert patched.status_code == 200, patched.text
        assert patched.json()["addon_config"]["recording_enabled"] is False
        # Now unused custom addon can be deleted
        assert client.delete(f"/api/addons/{addon_id}", headers=headers).status_code == 204


def test_runtime_overview_prepare_and_modrinth_import(
    settings: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    app = create_app(settings)
    runtime = FakeRuntime()
    with TestClient(app) as client:
        worker = Worker(settings, app.state.database, runtime, worker_id="test-worker")
        worker.publish_runtime_snapshot()

        overview = client.get("/api/runtime")
        assert overview.status_code == 200
        body = overview.json()
        assert body["backend"] == "fake"
        assert len(body["images"]) >= 4
        assert all(img["present"] is False for img in body["images"])

        prep = client.post("/api/runtime/prepare", json={"java_majors": [21]})
        assert prep.status_code == 202
        assert _drain_worker(worker) == 1

        after = client.get("/api/runtime").json()
        java21 = next(img for img in after["images"] if img["java_major"] == 21)
        assert java21["present"] is True

        # Mock Modrinth get_project and import
        monkeypatch.setattr(
            "mc_manager.services.modrinth.ModrinthClient.get_project",
            lambda _self, _pid: ModrinthProjectInfo(
                project_id="1eAoo2KR",
                slug="worldedit",
                title="WorldEdit",
                description="Map editor",
                author="sk89q",
                icon_url=None,
                supported_cores=(ServerCore.FABRIC, ServerCore.PAPER),
                mc_versions=("1.21.4",),
                requires_client_mod=False,
            ),
        )
        imported = client.post(
            "/api/addons/modrinth", json={"project_id": "1eAoo2KR", "default_enabled": True}
        )
        assert imported.status_code == 201
        assert imported.json()["supported_cores"] == ["fabric", "paper"]
        assert imported.json()["default_enabled"] is True

        listed_fabric = client.get("/api/addons?core=fabric").json()
        listed_paper = client.get("/api/addons?core=paper").json()
        assert len(listed_fabric) == 1 and len(listed_paper) == 1
