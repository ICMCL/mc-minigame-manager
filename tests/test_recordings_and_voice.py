from __future__ import annotations

import io
import json
import zipfile
from pathlib import Path

from mc_manager.config import Settings
from mc_manager.db import Database
from mc_manager.enums import (
    DesiredState,
    ObservedState,
    RecordingFormat,
    RecordingKind,
    ResourceState,
    ServerCore,
)
from mc_manager.models import GameRecord, MapRecord, RunRecord
from mc_manager.schemas import RecordingChunkArea
from mc_manager.services.recordings import (
    RecordingService,
    configure_server_replay,
    disable_server_replay,
    sign_download_ticket,
    stream_zip_stored,
    verify_download_ticket,
)
from mc_manager.services.server_settings import configure_voicechat
from mc_manager.services.storage import Storage


def test_configure_voicechat_fabric_and_paper_preserves_custom_keys(tmp_path: Path) -> None:
    fabric_game = tmp_path / "fabric"
    existing = fabric_game / "config" / "voicechat" / "voicechat-server.properties"
    existing.parent.mkdir(parents=True)
    existing.write_text("codec=VOIP\nport=24454\n", encoding="utf-8")

    out = configure_voicechat(
        fabric_game,
        ServerCore.FABRIC,
        local_port=30005,
        public_address="play.example.com:30005",
        broadcast_range=192.0,
    )
    text = out.read_text(encoding="utf-8")
    assert "codec=VOIP" in text
    assert "port=-1" in text
    assert "voice_host=play.example.com:30005" in text
    assert "broadcast_range=192.0" in text
    assert "allow_recording=true" in text

    paper_game = tmp_path / "paper"
    paper_out = configure_voicechat(
        paper_game, ServerCore.PAPER, local_port=30012, public_address=None
    )
    assert paper_out == paper_game / "plugins" / "voicechat" / "voicechat-server.properties"
    assert "voice_host=30012" in paper_out.read_text(encoding="utf-8")


def test_configure_server_replay_writes_all_predicate_and_chunks(tmp_path: Path) -> None:
    game_path = tmp_path / "game"
    config_path = configure_server_replay(
        game_path,
        game_name="Bedwars",
        voice_enabled=True,
        recording_chunks=[
            RecordingChunkArea(name="arena", from_x=4, from_z=3, to_x=-4, to_z=-3)
        ],
    )
    doc = json.loads(config_path.read_text(encoding="utf-8"))
    assert config_path == game_path / "config" / "server-replay" / "config.json"
    assert doc["default_encoding"] == "flashback"
    assert doc["automatically_record"] is True
    assert doc["player_predicate"] == {"type": "all"}
    assert doc["record_hotbar"] is True
    assert doc["record_voice_chat"] is True
    assert doc["player_recording_path"] == "/recordings/players"
    assert doc["chunk_recording_path"] == "/recordings/chunks"
    assert doc["chunks"] == [
        {
            "name": "arena",
            "dimension": "minecraft:overworld",
            "from_x": -4,
            "from_z": -3,
            "to_x": 4,
            "to_z": 3,
        }
    ]

    disable_server_replay(game_path)
    assert json.loads(config_path.read_text(encoding="utf-8"))["automatically_record"] is False


def test_finalize_run_rescues_unclean_dir_indexes_recordings_and_streams_zip(
    tmp_path: Path,
) -> None:
    settings = Settings(
        database_url=f"sqlite:///{tmp_path / 'test.db'}",
        storage_root=tmp_path / "storage",
        port_min=30000,
        port_max=30005,
    )
    settings.ensure_directories()
    database = Database(settings)
    database.initialize()
    storage = Storage(settings.storage_root, settings.worker_staging_root)
    service = RecordingService(settings, storage)

    with database.session_factory() as session:
        map_rec = MapRecord(
            state=ResourceState.READY,
            name="Arena",
            mc_version="1.21.4",
            paper_build="100",
            java_major=21,
            relative_path="maps/1",
        )
        session.add(map_rec)
        session.flush()
        game = GameRecord(
            map_id=map_rec.map_id,
            state=ResourceState.READY,
            name="Arena Match",
            relative_path="games/1",
            server_core=ServerCore.FABRIC,
        )
        session.add(game)
        session.flush()
        (settings.game_root / "1").mkdir(parents=True, exist_ok=True)
        run = RunRecord(
            run_id="run-123",
            game_id=game.game_id,
            port=30000,
            desired_state=DesiredState.STOPPED,
            observed_state=ObservedState.STOPPING,
            container_name="mc-run-123",
        )
        session.add(run)
        session.flush()

        run_dir = service.prepare_run_directory(game.game_id, run.run_id)
        # 1) Finished Flashback player zip
        player_dir = run_dir / "players" / "Steve_12345678-1234-1234-1234-123456789abc"
        player_dir.mkdir(parents=True)
        player_zip = player_dir / "2026-12-13.zip"
        with zipfile.ZipFile(player_zip, "w") as zf:
            zf.writestr("metadata.json", json.dumps({"total_ticks": 2400}))
            zf.writestr("c0.bin", b"replay-data")

        # 2) Unclean unsaved chunk directory that should be rescued into a .zip
        chunk_unsaved = run_dir / "chunks" / "arena" / "2026-12-13_crash"
        chunk_unsaved.mkdir(parents=True)
        (chunk_unsaved / "metadata.json").write_text(
            json.dumps({"total_ticks": 600}), encoding="utf-8"
        )
        (chunk_unsaved / "c0.bin").write_bytes(b"partial-chunk")

        records = service.finalize_run(
            session, game, run, clean_shutdown=False, voice_recorded=True
        )
        assert len(records) == 2
        by_kind = {rec.kind: rec for rec in records}
        assert by_kind[RecordingKind.PLAYER].target_name == "Steve"
        assert by_kind[RecordingKind.PLAYER].player_uuid == "12345678-1234-1234-1234-123456789abc"
        assert by_kind[RecordingKind.PLAYER].duration_ms == 120_000
        assert by_kind[RecordingKind.PLAYER].format == RecordingFormat.FLASHBACK
        assert by_kind[RecordingKind.PLAYER].voice_recorded is True
        assert by_kind[RecordingKind.CHUNK].target_name == "arena"
        assert by_kind[RecordingKind.CHUNK].duration_ms == 30_000

        # Verify streaming ZIP_STORED bundle (standard + ZIP64) is valid PKZIP readable by zipfile
        player_resolved = storage.resolve(by_kind[RecordingKind.PLAYER].relative_path)
        for force_zip64 in (False, True):
            bundle_bytes = b"".join(
                stream_zip_stored(
                    [
                        ("players/steve.zip", player_resolved),
                        ("session_meta.json", b'{"run_id":"run-123"}\n'),
                    ],
                    force_zip64=force_zip64,
                )
            )
            with zipfile.ZipFile(io.BytesIO(bundle_bytes), "r") as parsed:
                assert parsed.testzip() is None
                assert set(parsed.namelist()) == {"players/steve.zip", "session_meta.json"}
                assert parsed.read("players/steve.zip") == player_zip.read_bytes()

        # Verify soft-delete GC removes disk files and cleans up run_dir + session_meta.json
        by_kind[RecordingKind.CHUNK].retained = False
        by_kind[RecordingKind.PLAYER].retained = False
        session.flush()
        assert service.collect_garbage(session) == 2
        assert not run_dir.exists()


def test_download_ticket_sign_and_verify() -> None:
    secret = b"super-secret-key"
    token, _ = sign_download_ticket(secret, {"recording_id": 42, "game_id": 7}, ttl_seconds=60)
    verified = verify_download_ticket(secret, token)
    assert verified is not None
    assert verified["recording_id"] == 42
    assert verify_download_ticket(b"wrong-secret", token) is None
    assert verify_download_ticket(secret, "é.abc") is None
    assert verify_download_ticket(secret, "abc.é") is None
    expired, _ = sign_download_ticket(secret, {"recording_id": 42}, ttl_seconds=-5)
    assert verify_download_ticket(secret, expired) is None
