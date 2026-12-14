import gzip
import hashlib
import io
import json
import subprocess
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import cast

import nbtlib
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from pydantic import SecretStr
from ruamel.yaml import YAML
from sqlalchemy import event
from starlette.datastructures import FormData, State

from mc_manager.app import _map_import_hash, create_app
from mc_manager.config import Settings
from mc_manager.enums import DesiredState, ObservedState, PortState, ResourceState
from mc_manager.models import MapRecord, PortLease, RunRecord
from mc_manager.runtime.fake import FakeRuntime
from mc_manager.services.maps import MapService
from mc_manager.worker import Worker
from tests.conftest import make_map_zip, make_resource_pack_zip


def app_state(client: TestClient) -> State:
    return cast(FastAPI, client.app).state


def make_versioned_level_dat(version: str) -> bytes:
    document = nbtlib.File(
        {
            "Data": nbtlib.Compound(
                {
                    "Version": nbtlib.Compound({"Name": nbtlib.String(version)}),
                    "DataVersion": nbtlib.Int(3700),
                }
            )
        }
    )
    output = io.BytesIO()
    document.write(output)
    return gzip.compress(output.getvalue())


def make_versioned_map_zip(version: str) -> bytes:
    return make_map_zip({"level.dat": make_versioned_level_dat(version)})


def run_task(client: TestClient, worker: Worker, task_id: str) -> dict:
    assert worker.run_once()
    response = client.get(f"/api/tasks/{task_id}")
    assert response.status_code == 200, response.text
    return response.json()


def test_status_only_returns_configured_port_pool(app_client) -> None:
    client, _, _ = app_client
    database = app_state(client).database
    with database.session_factory.begin() as session:
        session.add_all(
            [
                PortLease(port=30999, state=PortState.FREE),
                PortLease(port=31003, state=PortState.FREE),
            ]
        )

    ports = client.get("/api/status").json()["ports"]

    assert [port["port"] for port in ports] == [31000, 31001, 31002]


def create_ready_game(
    client: TestClient,
    worker: Worker,
    map_id: int,
    *,
    key: str | None = None,
    server_settings: dict[str, object] | None = None,
) -> int:
    headers = {"Idempotency-Key": key} if key else {}
    payload: dict[str, object] = {"map_id": map_id}
    if server_settings is not None:
        payload["server_settings"] = server_settings
    response = client.post("/api/games", json=payload, headers=headers)
    assert response.status_code == 202, response.text
    body = response.json()
    task = run_task(client, worker, body["task_id"])
    assert task["status"] == "succeeded"
    assert task["result"] == {"game_id": body["game_id"], "map_id": map_id}
    return int(body["game_id"])


def test_upload_map_persists_managed_server_settings(
    app_client: tuple[TestClient, Worker, FakeRuntime],
    settings: Settings,
    map_zip: bytes,
) -> None:
    client, _worker, _runtime = app_client
    response = client.post(
        "/api/maps",
        data={
            "name": "Configured map",
            "mc_version": "1.20.4",
            "paper_build": "497",
            "server_settings": json.dumps(
                {
                    "spawn_protection": 0,
                    "pvp": False,
                    "custom": {"network-compression-threshold": "512"},
                }
            ),
        },
        files={"map": ("map.zip", map_zip, "application/zip")},
    )

    assert response.status_code == 201, response.text
    map_id = response.json()["map_id"]
    detail = client.get(f"/api/maps/{map_id}").json()
    assert detail["source_type"] == "uploaded"
    assert detail["server_settings"] == {
        "spawn_protection": 0,
        "gamemode": None,
        "difficulty": None,
        "hardcore": None,
        "pvp": False,
        "allow_flight": None,
        "max_players": None,
        "white_list": None,
        "view_distance": None,
        "simulation_distance": None,
        "level_seed": None,
        "level_type": None,
        "generate_structures": None,
        "custom": {"network-compression-threshold": "512"},
    }
    properties = (settings.map_root / str(map_id) / "server.properties").read_text()
    assert "spawn-protection=0" in properties
    assert "pvp=false" in properties
    assert "network-compression-threshold=512" in properties
    assert "server-port=25565" in properties


def test_edit_map_settings_and_resource_pack(settings, map_zip) -> None:
    configured = Settings.model_validate({
        **settings.model_dump(),
        "resource_pack_base_url": "https://packs.example.com",
    })
    with TestClient(create_app(configured)) as client:
        worker = Worker(
            configured, app_state(client).database, FakeRuntime(), worker_id="test-worker"
        )
        check_edit_map_settings_and_resource_pack(client, worker, configured, map_zip)


def check_edit_map_settings_and_resource_pack(client, worker, settings, map_zip) -> None:
    uploaded = client.post(
        "/api/maps",
        data={
            "name": "Before",
            "mc_version": "1.20.4",
            "paper_build": "497",
            "server_settings": json.dumps({"pvp": False, "custom": {"motd": "Old"}}),
        },
        files={
            "map": ("map.zip", map_zip, "application/zip"),
            "resource_pack": ("pack.zip", make_resource_pack_zip(), "application/zip"),
        },
    )
    assert uploaded.status_code == 201, uploaded.text
    map_id = uploaded.json()["map_id"]
    old_game_id = create_ready_game(client, worker, map_id)
    old_properties = (settings.game_root / str(old_game_id) / "server.properties").read_text()
    response = client.patch(
        f"/api/maps/{map_id}",
        json={
            "name": " After ",
            "server_settings": {"spawn_protection": 0, "custom": {}},
            "resource_pack_required": True,
            "resource_pack_prompt": " Please accept ",
        },
    )
    assert response.status_code == 200, response.text
    assert response.json()["name"] == "After"
    assert response.json()["resource_pack"]["required"] is True
    assert response.json()["resource_pack"]["prompt"] == "Please accept"
    map_path = settings.map_root / str(map_id)
    properties = (map_path / "server.properties").read_text()
    assert "require-resource-pack=true" in properties
    assert "spawn-protection=0" in properties
    assert "pvp=" not in properties
    assert "motd=" not in properties
    assert "Please accept" in properties
    metadata = json.loads((map_path / ".mc-manager-resources" / "metadata.json").read_text())
    assert metadata["required"] is True
    assert metadata["prompt"] == "Please accept"
    old_path = settings.game_root / str(old_game_id) / "server.properties"
    assert old_path.read_text() == old_properties
    new_game_id = create_ready_game(client, worker, map_id)
    new_path = settings.game_root / str(new_game_id) / "server.properties"
    assert "require-resource-pack=true" in new_path.read_text()
    cleared = client.patch(f"/api/maps/{map_id}", json={"resource_pack_prompt": None})
    assert cleared.status_code == 200
    assert cleared.json()["resource_pack"]["prompt"] is None
    assert "resource-pack-prompt=" not in (map_path / "server.properties").read_text()
    assert client.patch(f"/api/maps/{map_id}", json={"name": " "}).status_code == 422


def test_edit_map_rejects_invalid_or_busy_updates(app_client, map_zip) -> None:
    client, _worker, _runtime = app_client
    response = client.post(
        "/api/maps", data={"name": "Original", "mc_version": "1.20.4", "paper_build": "497"},
        files={"map": ("map.zip", map_zip, "application/zip")},
    )
    assert response.status_code == 201
    map_id = response.json()["map_id"]
    for payload in (
        {"name": " "}, {"name": None}, {"server_settings": None},
        {"resource_pack_required": None}, {"resource_pack_prompt": "x" * 257},
        {"server_settings": {"max_players": 0}}, {"unknown": True},
        {"server_settings": {"custom": {"require-resource-pack": "false"}}},
    ):
        assert client.patch(f"/api/maps/{map_id}", json=payload).status_code == 422
    missing_pack = client.patch(f"/api/maps/{map_id}", json={"resource_pack_required": True})
    assert missing_pack.status_code == 422
    assert missing_pack.json()["error"]["code"] == "resource_pack_missing"
    assert client.patch("/api/maps/99999", json={"name": "Missing"}).status_code == 404
    with app_state(client).database.session_factory.begin() as session:
        record = session.get(MapRecord, map_id)
        record.state = ResourceState.PREPARING
    assert client.patch(f"/api/maps/{map_id}", json={"name": "Wait"}).status_code == 409
    with app_state(client).database.session_factory.begin() as session:
        record = session.get(MapRecord, map_id)
        record.state = ResourceState.READY
    assert client.post("/api/games", json={"map_id": map_id}).status_code == 202
    busy = client.patch(f"/api/maps/{map_id}", json={"name": "Busy"})
    assert busy.status_code == 409
    assert busy.json()["error"]["code"] == "map_busy"
    assert client.get(f"/api/maps/{map_id}").json()["name"] == "Original"


def test_edit_map_name_skips_template_digest(app_client, map_zip, monkeypatch) -> None:
    client, _worker, _runtime = app_client
    response = client.post(
        "/api/maps", data={"name": "Original", "mc_version": "1.20.4", "paper_build": "497"},
        files={"map": ("map.zip", map_zip, "application/zip")},
    )
    assert response.status_code == 201
    map_id = response.json()["map_id"]

    def fail_digest(*_args):
        pytest.fail("Renaming must not hash the template")

    monkeypatch.setattr("mc_manager.services.maps.Storage.tree_digest", fail_digest)
    renamed = client.patch(f"/api/maps/{map_id}", json={"name": "Renamed"})
    assert renamed.status_code == 200
    assert renamed.json()["name"] == "Renamed"


def test_edit_map_restores_files_when_commit_fails(app_client, settings, map_zip) -> None:
    client, _worker, _runtime = app_client
    response = client.post(
        "/api/maps", data={"name": "Original", "mc_version": "1.20.4", "paper_build": "497"},
        files={"map": ("map.zip", map_zip, "application/zip")},
    )
    assert response.status_code == 201
    map_id = response.json()["map_id"]
    path = settings.map_root / str(map_id) / "server.properties"
    original = path.read_bytes()
    database = app_state(client).database
    with database.session_factory() as session:
        digest = session.get(MapRecord, map_id).content_sha256

    def fail_commit(_session):
        raise RuntimeError("injected commit failure")

    event.listen(database.session_factory, "before_commit", fail_commit)
    try:
        with pytest.raises(RuntimeError, match="injected commit failure"):
            client.patch(f"/api/maps/{map_id}", json={
                "name": "Changed", "server_settings": {"max_players": 42},
            })
    finally:
        event.remove(database.session_factory, "before_commit", fail_commit)
    assert path.read_bytes() == original
    assert client.get(f"/api/maps/{map_id}").json()["name"] == "Original"
    with database.session_factory() as session:
        assert session.get(MapRecord, map_id).content_sha256 == digest


def test_create_generated_map_template_without_world(
    app_client: tuple[TestClient, Worker, FakeRuntime],
    settings: Settings,
) -> None:
    client, worker, _runtime = app_client
    payload = {
        "name": "Fresh survival",
        "mc_version": "1.20.4",
        "paper_build": "497",
        "server_settings": {
            "gamemode": "survival",
            "difficulty": "hard",
            "level_seed": "8675309",
            "level_type": "minecraft:normal",
            "generate_structures": True,
        },
    }
    headers = {"Idempotency-Key": "generated-map-1"}

    response = client.post("/api/maps/generated", json=payload, headers=headers)
    duplicate = client.post("/api/maps/generated", json=payload, headers=headers)

    assert response.status_code == 201, response.text
    assert duplicate.json() == response.json()
    map_id = response.json()["map_id"]
    detail = client.get(f"/api/maps/{map_id}").json()
    assert detail["source_type"] == "generated"
    assert detail["server_settings"]["level_seed"] == "8675309"
    map_path = settings.map_root / str(map_id)
    assert map_path.is_dir()
    assert not list(map_path.rglob("level.dat"))
    properties = (map_path / "server.properties").read_text()
    assert "level-name=world" in properties
    assert "level-seed=8675309" in properties
    assert "generate-structures=true" in properties
    assert "server-port=25565" in properties

    create = client.post(
        "/api/games",
        json={
            "map_id": map_id,
            "name": "Independent world",
            "server_settings": {
                "gamemode": "adventure",
                "spawn_protection": 0,
            },
        },
        headers={"Idempotency-Key": "generated-game-1"},
    )
    assert create.status_code == 202, create.text
    create_task = run_task(client, worker, create.json()["task_id"])
    assert create_task["status"] == "succeeded"
    game_id = create.json()["game_id"]
    game = client.get(f"/api/games/{game_id}").json()
    assert game["server_settings"]["gamemode"] == "adventure"
    assert game["server_settings"]["spawn_protection"] == 0
    game_path = settings.game_root / str(game_id)
    game_properties = (game_path / "server.properties").read_text()
    assert "gamemode=adventure" in game_properties
    assert "spawn-protection=0" in game_properties
    assert "level-seed=" not in game_properties
    assert not list(game_path.rglob("level.dat"))

    edited_properties = game_properties.replace("gamemode=adventure", "gamemode=survival")
    (game_path / "server.properties").write_text(edited_properties, encoding="utf-8")

    start = client.post("/api/start", json={"game_id": game_id})
    assert start.status_code == 202, start.text
    assert run_task(client, worker, start.json()["task_id"])["status"] == "succeeded"
    assert (game_path / "server.properties").read_text() == edited_properties


def test_generated_map_retry_keeps_automatic_build_idempotent(
    app_client: tuple[TestClient, Worker, FakeRuntime],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client, _worker, _runtime = app_client
    builds = iter(["497", "498"])
    monkeypatch.setattr(
        "mc_manager.app.latest_stable_paper_build",
        lambda *_args, **_kwargs: next(builds),
    )
    original_publish = MapService.publish_generated
    publish_attempts = 0

    def fail_first_publish(self, session, record):
        nonlocal publish_attempts
        publish_attempts += 1
        if publish_attempts == 1:
            raise RuntimeError("interrupted publish")
        return original_publish(self, session, record)

    monkeypatch.setattr(MapService, "publish_generated", fail_first_publish)
    payload = {
        "name": "Retry generated map",
        "mc_version": "1.20.4",
        "server_settings": {"custom": {}},
    }
    headers = {"Idempotency-Key": "generated-map-retry"}

    with pytest.raises(RuntimeError, match="interrupted publish"):
        client.post("/api/maps/generated", json=payload, headers=headers)
    response = client.post("/api/maps/generated", json=payload, headers=headers)

    assert response.status_code == 201, response.text
    assert client.get(f"/api/maps/{response.json()['map_id']}").json()[
        "paper_build"
    ] == "497"


def test_map_game_start_stop_backup_load_and_delete(
    app_client: tuple[TestClient, Worker, FakeRuntime],
    settings: Settings,
    map_zip: bytes,
    upload_map,
) -> None:
    client, worker, _runtime = app_client
    map_id = upload_map(client, map_zip)

    maps = client.get("/api/maps")
    assert maps.status_code == 200
    assert maps.json()[0]["map_id"] == map_id
    assert "kind" not in maps.json()[0]

    create = client.post(
        "/api/games",
        json={"map_id": map_id, "name": "Round one"},
        headers={"Idempotency-Key": "create-game-1"},
    )
    assert create.status_code == 202, create.text
    duplicate_create = client.post(
        "/api/games",
        json={"map_id": map_id, "name": "Round one"},
        headers={"Idempotency-Key": "create-game-1"},
    )
    assert duplicate_create.json() == create.json()
    game_id = create.json()["game_id"]
    create_task = run_task(client, worker, create.json()["task_id"])
    assert create_task["status"] == "succeeded"

    game = client.get(f"/api/games/{game_id}").json()
    assert game["game_id"] == game_id
    assert game["map_id"] == map_id
    assert game["map_name"] == "Spleef"
    assert game["mc_version"] == "1.20.4"
    assert game["paper_build"] == "497"
    assert game["java_major"] == 21
    assert game["name"] == "Round one"
    assert game["state"] == "ready"

    start = client.post(
        "/api/start",
        json={"game_id": game_id},
        headers={"Idempotency-Key": "start-1"},
    )
    assert start.status_code == 202, start.text
    assert start.json()["port"] == 31000
    assert "run_id" not in start.json()
    reserved_port = next(
        port
        for port in client.get("/api/status").json()["ports"]
        if port["port"] == 31000
    )
    assert reserved_port["state"] == "reserved"
    assert reserved_port["game_id"] == game_id
    duplicate_start = client.post(
        "/api/start",
        json={"game_id": game_id},
        headers={"Idempotency-Key": "start-1"},
    )
    assert duplicate_start.json() == start.json()
    start_task = run_task(client, worker, start.json()["task_id"])
    assert start_task["status"] == "succeeded"
    assert start_task["result"] == {"game_id": game_id, "port": 31000}
    assert "run_id" not in start_task

    running_game = client.get(f"/api/games/{game_id}").json()
    assert running_game["public_address"] == "play.example.com:41000"
    running_status = client.get("/api/status").json()["running_games"][0]
    assert running_status["game_name"] == "Round one"
    assert running_status["mc_version"] == "1.20.4"
    assert running_status["public_address"] == "play.example.com:41000"

    already_running = client.post("/api/start", json={"game_id": game_id})
    assert already_running.status_code == 409

    game_path = settings.game_root / str(game_id)
    assert (game_path / "world" / "level.dat").is_file()
    assert "server-port=25565" in (game_path / "server.properties").read_text()
    (game_path / "progress.dat").write_bytes(b"checkpoint-one")

    map_in_use = client.delete(f"/api/maps/{map_id}")
    assert map_in_use.status_code == 409
    stop = client.post(
        "/api/stop",
        json={"game_id": game_id},
        headers={"Idempotency-Key": "stop-1"},
    )
    assert stop.status_code == 202, stop.text
    duplicate_stop = client.post("/api/stop", json={"game_id": game_id})
    assert duplicate_stop.status_code == 202
    assert duplicate_stop.json()["task_id"] == stop.json()["task_id"]
    stop_task = run_task(client, worker, stop.json()["task_id"])
    assert stop_task["status"] == "succeeded"

    backups = client.get(f"/api/games/{game_id}/backups").json()
    assert len(backups) == 1
    backup_id = backups[0]["backup_id"]
    assert backups[0]["clean_shutdown"] is True

    (game_path / "progress.dat").write_bytes(b"checkpoint-two")
    load = client.post(
        "/api/load",
        json={"game_id": game_id, "backup_id": backup_id},
        headers={"Idempotency-Key": "load-1"},
    )
    assert load.status_code == 202, load.text
    load_task = run_task(client, worker, load.json()["task_id"])
    assert load_task["status"] == "succeeded"
    assert load_task["result"]["game_id"] == game_id
    assert load_task["result"]["protection_backup_id"] != backup_id
    assert (game_path / "progress.dat").read_bytes() == b"checkpoint-one"

    assert client.delete(f"/api/games/{game_id}/backups/{backup_id}").status_code == 204
    remaining = client.get(f"/api/games/{game_id}/backups").json()
    assert all(backup["backup_id"] != backup_id for backup in remaining)

    delete_game = client.delete(
        f"/api/games/{game_id}", headers={"Idempotency-Key": "delete-game-1"}
    )
    assert delete_game.status_code == 202
    delete_task = run_task(client, worker, delete_game.json()["task_id"])
    assert delete_task["status"] == "succeeded"
    assert client.get(f"/api/games/{game_id}").status_code == 404
    assert client.delete(f"/api/maps/{map_id}").status_code == 204


def test_each_game_has_its_own_id_and_files(
    app_client: tuple[TestClient, Worker, FakeRuntime], map_zip: bytes, upload_map
) -> None:
    client, worker, _runtime = app_client
    map_id = upload_map(client, map_zip)
    first = create_ready_game(client, worker, map_id)
    second = create_ready_game(client, worker, map_id)
    assert first != second
    games = client.get("/api/games").json()
    assert {game["game_id"] for game in games} == {first, second}
    assert {game["map_id"] for game in games} == {map_id}


@pytest.mark.parametrize("hook_fails", [False, True])
def test_start_runs_hook_only_after_committing_ready_state(
    app_client: tuple[TestClient, Worker, FakeRuntime],
    map_zip: bytes,
    upload_map,
    monkeypatch: pytest.MonkeyPatch,
    game_started_hook: Path,
    hook_fails: bool,
) -> None:
    client, worker, runtime = app_client
    map_id = upload_map(client, map_zip)
    game_id = create_ready_game(client, worker, map_id)
    worker.settings.api_token = SecretStr("test-token")
    client.headers["Authorization"] = "Bearer test-token"
    game_started_hook.parent.mkdir(parents=True)
    game_started_hook.touch()
    events: list[dict] = []
    wait_ready = runtime.wait_ready

    def checked_wait_ready(run_id: str, port: int, timeout_seconds: int) -> bool:
        assert events == []
        return wait_ready(run_id, port, timeout_seconds)

    monkeypatch.setattr(runtime, "wait_ready", checked_wait_ready)
    start = client.post(
        "/api/start",
        json={"game_id": game_id, "port": 31002},
        headers={"Idempotency-Key": "hook-start"},
    )
    assert start.status_code == 202
    assert events == []
    task_id = start.json()["task_id"]

    def handle(command, **kwargs):
        event = json.loads(kwargs["input"])
        events.append(event)
        task = client.get(f"/api/tasks/{task_id}").json()
        game = client.get(f"/api/games/{game_id}").json()
        assert task["status"] == "succeeded"
        assert task["result"] == {"game_id": game_id, "port": 31002}
        assert game["runtime_state"] == "ready"
        assert game["public_address"] == "play.example.com:41002"
        assert event == {
            "game_name": game["name"],
            "port": 31002,
            "mc_version": "1.20.4",
        }
        assert kwargs["env"]["MC_API_TOKEN"] == "test-token"
        if hook_fails:
            raise subprocess.CalledProcessError(1, command)
        return subprocess.CompletedProcess(command, 0)

    monkeypatch.setattr("mc_manager.services.hooks.subprocess.run", handle)
    assert run_task(client, worker, task_id)["status"] == "succeeded"
    duplicate = client.post(
        "/api/start",
        json={"game_id": game_id, "port": 31002},
        headers={"Idempotency-Key": "hook-start"},
    )
    assert duplicate.json() == {
        **start.json(),
        "status": "succeeded",
    }
    assert not worker.run_once()
    assert len(events) == 1
    assert client.get(f"/api/games/{game_id}").json()["runtime_state"] == "ready"


@pytest.mark.parametrize("canceled", [False, True])
def test_failed_or_canceled_start_does_not_run_hook(
    app_client: tuple[TestClient, Worker, FakeRuntime],
    map_zip: bytes,
    upload_map,
    monkeypatch: pytest.MonkeyPatch,
    game_started_hook: Path,
    canceled: bool,
) -> None:
    client, worker, runtime = app_client
    map_id = upload_map(client, map_zip)
    game_id = create_ready_game(client, worker, map_id)
    worker.settings.api_token = SecretStr("test-token")
    client.headers["Authorization"] = "Bearer test-token"
    game_started_hook.parent.mkdir(parents=True)
    game_started_hook.touch()
    start = client.post("/api/start", json={"game_id": game_id})
    assert start.status_code == 202
    if canceled:
        with worker.database.session_factory.begin() as session:
            run = session.query(RunRecord).filter_by(game_id=game_id).one()
            run.desired_state = DesiredState.STOPPED
    else:
        monkeypatch.setattr(runtime, "wait_ready", lambda *args, **kwargs: False)

    def unexpected_run(*args, **kwargs):
        pytest.fail("Failed or canceled starts must not run the hook")

    monkeypatch.setattr("mc_manager.services.hooks.subprocess.run", unexpected_run)
    task = run_task(client, worker, start.json()["task_id"])
    assert task["status"] == ("canceled" if canceled else "failed")


@pytest.mark.parametrize("throttle", [None, 1500])
def test_connection_throttle_is_set_at_creation_only(
    app_client: tuple[TestClient, Worker, FakeRuntime], upload_map, throttle: int | None
) -> None:
    client, worker, _runtime = app_client
    files = {
        "world/level.dat": b"test-level",
        "bukkit.yml": b"# Map\nsettings: {allow-end: false, connection-throttle: 4000}\n",
    }
    map_id = upload_map(client, make_map_zip(files))
    game_id = create_ready_game(
        client, worker, map_id,
        server_settings={"connection_throttle": throttle} if throttle is not None else None,
    )
    game_path = worker.settings.game_root / str(game_id)
    bukkit = game_path / "bukkit.yml"
    bukkit_settings = YAML(typ="safe").load(bukkit)["settings"]
    assert bukkit_settings["connection-throttle"] == (throttle or 0)
    assert "connection-throttle" not in (game_path / "server.properties").read_text()
    assert bukkit.read_text().startswith("# Map\n")
    assert bukkit_settings["allow-end"] is False
    edited = "settings:\n  connection-throttle: 2500\n"
    bukkit.write_text(edited, encoding="utf-8")
    start = client.post("/api/start", json={"game_id": game_id})
    assert start.status_code == 202, start.text
    assert run_task(client, worker, start.json()["task_id"])["status"] == "succeeded"
    assert bukkit.read_text() == edited


@pytest.mark.parametrize("invalid", [-1, 0.5])
def test_create_rejects_invalid_connection_throttle(
    app_client: tuple[TestClient, Worker, FakeRuntime], invalid: int | float
) -> None:
    client, _, _ = app_client
    response = client.post(
        "/api/games", json={"map_id": 1, "server_settings": {"connection_throttle": invalid}}
    )
    assert response.status_code == 422, response.text


def test_paper_permissions_are_set_on_import_and_creation(
    app_client: tuple[TestClient, Worker, FakeRuntime], upload_map
) -> None:
    client, worker, _runtime = app_client
    worker.settings.default_operators_json = (
        '{"TestOperator":"123e4567e89b42d3a456426614174000"}'
    )
    archive = make_map_zip(
        {
            "world/level.dat": b"test-level",
            "server.properties": (
                b"enable-command-block=false\n"
                b"function-permission-level=1\n"
                b"op-permission-level=1\n"
            ),
        }
    )
    map_id = upload_map(client, archive)
    map_properties = (
        app_state(client).settings.map_root / str(map_id) / "server.properties"
    ).read_text()
    assert "enable-command-block=true" in map_properties
    assert "function-permission-level=4" in map_properties
    assert "op-permission-level=4" in map_properties

    game_id = create_ready_game(client, worker, map_id)
    properties_path = (
        app_state(client).settings.game_root / str(game_id) / "server.properties"
    )
    created_properties = properties_path.read_text()
    assert "enable-command-block=true" in created_properties
    assert "function-permission-level=4" in created_properties
    assert "op-permission-level=4" in created_properties
    start = client.post("/api/start", json={"game_id": game_id})
    assert start.status_code == 202, start.text
    task = run_task(client, worker, start.json()["task_id"])
    assert task["status"] == "succeeded"
    operators = json.loads((properties_path.parent / "ops.json").read_text())
    assert operators == [
        {
            "uuid": "123e4567-e89b-42d3-a456-426614174000",
            "name": "TestOperator",
            "level": 4,
            "bypassesPlayerLimit": False,
        }
    ]


def test_game_list_avoids_per_game_run_queries(
    app_client: tuple[TestClient, Worker, FakeRuntime], map_zip: bytes, upload_map
) -> None:
    client, worker, _runtime = app_client
    map_id = upload_map(client, map_zip)
    for _ in range(5):
        create_ready_game(client, worker, map_id)

    statements: list[str] = []

    def capture_statement(
        _connection, _cursor, statement: str, _parameters, _context, _executemany
    ) -> None:
        if statement.lstrip().upper().startswith("SELECT"):
            statements.append(statement)

    engine = app_state(client).database.engine
    event.listen(engine, "before_cursor_execute", capture_statement)
    try:
        response = client.get("/api/games")
    finally:
        event.remove(engine, "before_cursor_execute", capture_statement)

    assert response.status_code == 200
    assert len(response.json()) == 5
    assert len(statements) <= 2


def test_game_views_use_latest_run(
    app_client: tuple[TestClient, Worker, FakeRuntime], map_zip: bytes, upload_map
) -> None:
    client, worker, _runtime = app_client
    game_id = create_ready_game(client, worker, upload_map(client, map_zip))
    now = datetime.now(UTC)
    with app_state(client).database.session_factory.begin() as session:
        session.add_all(
            [
                RunRecord(
                    run_id="00000000-0000-4000-8000-000000000001",
                    game_id=game_id,
                    port=31000,
                    desired_state=DesiredState.STOPPED,
                    observed_state=ObservedState.STOPPED,
                    container_name="mc-test-old-run",
                    created_at=now - timedelta(minutes=1),
                ),
                RunRecord(
                    run_id="00000000-0000-4000-8000-000000000002",
                    game_id=game_id,
                    port=31001,
                    desired_state=DesiredState.RUNNING,
                    observed_state=ObservedState.READY,
                    container_name="mc-test-new-run",
                    created_at=now,
                ),
            ]
        )

    listed = next(
        game for game in client.get("/api/games").json() if game["game_id"] == game_id
    )
    detail = client.get(f"/api/games/{game_id}").json()
    assert listed["runtime_state"] == detail["runtime_state"] == "ready"
    assert listed["port"] == detail["port"] == 31001


def test_errors_are_not_tied_to_map_id(
    app_client: tuple[TestClient, Worker, FakeRuntime],
) -> None:
    client, _worker, _runtime = app_client
    response = client.post("/api/games", json={"map_id": 999999})
    assert response.status_code == 404
    assert "map_id" not in response.json()
    assert response.json()["error"]["code"] == "map_not_found"


def test_old_routes_are_removed(app_client: tuple[TestClient, Worker, FakeRuntime]) -> None:
    client, _worker, _runtime = app_client
    assert client.get("/api/list").status_code == 404
    assert client.post("/api/start?map_id=1").status_code == 422
    assert client.post("/api/map/upload").status_code == 404
    assert client.get("/api/operations/old").status_code == 404


def test_fastapi_serves_frontend_without_swallowing_api_routes(
    app_client: tuple[TestClient, Worker, FakeRuntime],
) -> None:
    client, _worker, _runtime = app_client
    root = client.get("/")
    assert root.status_code == 200
    assert "<!doctype html>" in root.text.lower()
    assert client.get("/games/42").status_code == 200
    assert client.get("/api/not-a-real-route").status_code == 404


def test_api_token_protects_api(settings: Settings) -> None:
    from mc_manager.app import create_app

    values = settings.model_dump()
    values["api_token"] = "secret-token"
    protected = Settings.model_validate(values)
    with TestClient(create_app(protected)) as client:
        assert client.get("/api/maps").status_code == 401
        allowed = client.get(
            "/api/maps", headers={"Authorization": "Bearer secret-token"}
        )
        assert allowed.status_code == 200
        assert client.get("/healthz").status_code == 200


def test_api_serializes_database_timestamps_as_utc(
    app_client: tuple[TestClient, Worker, FakeRuntime], map_zip: bytes, upload_map
) -> None:
    client, _worker, _runtime = app_client
    map_id = upload_map(client, map_zip)
    created_at = client.get(f"/api/maps/{map_id}").json()["created_at"]
    assert created_at.endswith("Z")


def test_map_upload_automatically_locks_latest_stable_paper_build(
    app_client: tuple[TestClient, Worker, FakeRuntime],
    map_zip: bytes,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client, _worker, _runtime = app_client
    monkeypatch.setattr(
        "mc_manager.app.latest_stable_paper_build",
        lambda mc_version, *, user_agent: "497",
    )
    upload = client.post(
        "/api/maps",
        data={"name": "Auto build", "mc_version": "1.20.4"},
        files={"map": ("map.zip", map_zip, "application/zip")},
    )
    assert upload.status_code == 201, upload.text
    details = client.get(f"/api/maps/{upload.json()['map_id']}").json()
    assert details["paper_build"] == "497"
    assert details["java_major"] == 21


def test_map_upload_passes_allow_unstable_paper_setting(
    settings: Settings, map_zip: bytes, monkeypatch: pytest.MonkeyPatch
) -> None:
    seen: list[tuple[str, bool]] = []
    monkeypatch.setattr(
        "mc_manager.app.latest_stable_paper_build",
        lambda mc_version, *, user_agent, allow_unstable=False: (
            seen.append((mc_version, allow_unstable)) or "114"
        ),
    )
    configured = settings.model_copy(update={"allow_unstable_paper": True})
    with TestClient(create_app(configured)) as client:
        upload = client.post(
            "/api/maps",
            data={"name": "Unstable build", "mc_version": "1.21.5"},
            files={"map": ("map.zip", map_zip, "application/zip")},
        )
        assert upload.status_code == 201, upload.text
    assert seen == [("1.21.5", True)]


def test_map_upload_reads_minecraft_version_from_level_dat(
    app_client: tuple[TestClient, Worker, FakeRuntime],
) -> None:
    client, _worker, _runtime = app_client
    upload = client.post(
        "/api/maps",
        data={"name": "Detected", "paper_build": "497"},
        files={
            "map": (
                "map.zip",
                make_versioned_map_zip("1.20.4"),
                "application/zip",
            )
        },
    )

    assert upload.status_code == 201, upload.text
    assert upload.json()["mc_version"] == "1.20.4"


def test_map_upload_rejects_version_that_disagrees_with_level_dat(
    app_client: tuple[TestClient, Worker, FakeRuntime],
) -> None:
    client, _worker, _runtime = app_client
    upload = client.post(
        "/api/maps",
        data={"name": "Mismatch", "mc_version": "1.21.4", "paper_build": "497"},
        files={
            "map": (
                "map.zip",
                make_versioned_map_zip("1.20.4"),
                "application/zip",
            )
        },
    )

    assert upload.status_code == 422
    assert upload.json()["error"]["code"] == "mc_version_mismatch"


def test_map_upload_requires_manual_version_only_when_detection_fails(
    app_client: tuple[TestClient, Worker, FakeRuntime], map_zip: bytes
) -> None:
    client, _worker, _runtime = app_client
    upload = client.post(
        "/api/maps",
        data={"name": "Old map", "paper_build": "497"},
        files={"map": ("map.zip", map_zip, "application/zip")},
    )

    assert upload.status_code == 422
    assert upload.json()["error"]["code"] == "mc_version_required"


@pytest.mark.parametrize("description", ["", "  双人跑酷\n轮流接力  "])
def test_chunked_upload_is_verified_completed_and_retried(
    app_client: tuple[TestClient, Worker, FakeRuntime],
    description: str,
) -> None:
    client, _worker, _runtime = app_client
    archive = make_versioned_map_zip("1.20.4")
    upload_id = "a850d3d9-c305-438a-b81d-43fcfafad85e"
    metadata = {
        "map_size": len(archive),
        "resource_pack_size": 0,
        "name": "Chunked map",
        "description": description,
        "paper_build": "497",
    }
    created = client.post(f"/api/uploads/{upload_id}", json=metadata)
    assert created.status_code == 201, created.text
    assert created.json()["completed"] is False
    chunk_size = created.json()["chunk_size"]
    for index, offset in enumerate(range(0, len(archive), chunk_size)):
        chunk = archive[offset : offset + chunk_size]
        uploaded = client.put(
            f"/api/uploads/{upload_id}/map/{index}",
            content=chunk,
            headers={"X-Chunk-SHA256": hashlib.sha256(chunk).hexdigest()},
        )
        assert uploaded.status_code == 204, uploaded.text

    first = client.post(
        f"/api/uploads/{upload_id}/complete",
        headers={"Idempotency-Key": "chunked-map-1"},
    )
    second = client.post(
        f"/api/uploads/{upload_id}/complete",
        headers={"Idempotency-Key": "different-key-is-ignored-after-completion"},
    )
    recreated = client.post(f"/api/uploads/{upload_id}", json=metadata)
    assert first.status_code == second.status_code == 200
    assert first.json() == second.json()
    assert first.json()["mc_version"] == "1.20.4"
    assert recreated.json()["completed"] is True
    saved = client.get(f"/api/maps/{first.json()['map_id']}")
    assert saved.json()["description"] == (description.strip() or None)


@pytest.mark.parametrize("description", [42, "图" * 2001])
def test_chunked_upload_rejects_invalid_description(
    app_client: tuple[TestClient, Worker, FakeRuntime], description: object
) -> None:
    client, _worker, _runtime = app_client
    response = client.post(
        "/api/uploads/a850d3d9-c305-438a-b81d-43fcfafad85e",
        json={"map_size": 1, "name": "Test", "description": description},
    )
    assert response.status_code == 422
    assert response.json()["error"]["code"] == "upload_metadata_invalid"


def test_chunked_complete_is_idempotent_if_result_write_crashes(
    app_client: tuple[TestClient, Worker, FakeRuntime],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client, _worker, _runtime = app_client
    archive = make_versioned_map_zip("1.20.4")
    upload_id = "ce273691-5695-4930-8711-d050e64f13d9"
    created = client.post(
        f"/api/uploads/{upload_id}",
        json={"map_size": len(archive), "name": "Crash safe", "paper_build": "497"},
    )
    chunk_size = created.json()["chunk_size"]
    for index, offset in enumerate(range(0, len(archive), chunk_size)):
        chunk = archive[offset : offset + chunk_size]
        response = client.put(
            f"/api/uploads/{upload_id}/map/{index}",
            content=chunk,
            headers={"X-Chunk-SHA256": hashlib.sha256(chunk).hexdigest()},
        )
        assert response.status_code == 204

    store = app_state(client).chunked_uploads
    original_finish = store.finish

    def crash_before_result(*_args: object, **_kwargs: object) -> None:
        raise OSError("simulated crash before result.json")

    monkeypatch.setattr(store, "finish", crash_before_result)
    with pytest.raises(OSError, match="simulated crash"):
        client.post(f"/api/uploads/{upload_id}/complete")
    monkeypatch.setattr(store, "finish", original_finish)

    retried = client.post(f"/api/uploads/{upload_id}/complete")
    assert retried.status_code == 200, retried.text
    assert len(client.get("/api/maps").json()) == 1


def test_chunked_upload_reports_missing_chunks(
    app_client: tuple[TestClient, Worker, FakeRuntime],
) -> None:
    client, _worker, _runtime = app_client
    upload_id = "a1fece6d-3409-43d9-83e9-e3a128e9ff62"
    created = client.post(
        f"/api/uploads/{upload_id}",
        json={"map_size": 4, "name": "Incomplete", "mc_version": "1.20.4"},
    )
    assert created.status_code == 201
    completed = client.post(f"/api/uploads/{upload_id}/complete")
    assert completed.status_code == 409
    assert completed.json()["error"]["code"] == "upload_incomplete"
    assert completed.json()["error"]["details"] == {"missing": [0]}


def test_map_upload_reuses_highest_existing_build_for_same_version(
    app_client: tuple[TestClient, Worker, FakeRuntime],
    map_zip: bytes,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client, _worker, _runtime = app_client
    for build in ("496", "497"):
        response = client.post(
            "/api/maps",
            data={
                "name": f"Existing {build}",
                "mc_version": "1.20.4",
                "paper_build": build,
            },
            files={"map": ("map.zip", map_zip, "application/zip")},
        )
        assert response.status_code == 201, response.text

    def unexpected_papermc_query(*_args: object, **_kwargs: object) -> str:
        raise AssertionError("同版本已有 build 时不应查询 PaperMC")

    monkeypatch.setattr(
        "mc_manager.app.latest_stable_paper_build", unexpected_papermc_query
    )
    upload = client.post(
        "/api/maps",
        data={"name": "Reuse build", "mc_version": "1.20.4"},
        files={"map": ("map.zip", map_zip, "application/zip")},
    )
    assert upload.status_code == 201, upload.text
    details = client.get(f"/api/maps/{upload.json()['map_id']}").json()
    assert details["paper_build"] == "497"


def test_resource_pack_is_configured_and_publicly_downloadable(
    settings: Settings, map_zip: bytes
) -> None:
    values = settings.model_dump()
    values.update(
        api_token="secret-token",
        resource_pack_base_url="https://play.example.com",
    )
    configured = Settings.model_validate(values)
    resource_pack = make_resource_pack_zip()
    with TestClient(create_app(configured)) as client:
        upload = client.post(
            "/api/maps",
            data={
                "name": "Pack map",
                "mc_version": "1.20.4",
                "paper_build": "497",
                "resource_pack_required": "true",
                "resource_pack_prompt": '需要此材质包, 输入 "go" 后正常游玩',
            },
            files={
                "map": ("map.zip", map_zip, "application/zip"),
                "resource_pack": ("visuals.zip", resource_pack, "application/zip"),
            },
            headers={"Authorization": "Bearer secret-token"},
        )
        assert upload.status_code == 201, upload.text
        map_id = upload.json()["map_id"]
        details = client.get(
            f"/api/maps/{map_id}",
            headers={"Authorization": "Bearer secret-token"},
        ).json()
        assert details["java_major"] == 21
        pack = details["resource_pack"]
        assert pack["filename"] == "visuals.zip"
        assert pack["pack_format"] == 22
        assert pack["required"] is True
        assert pack["sha1"] == hashlib.sha1(
            resource_pack, usedforsecurity=False
        ).hexdigest()
        assert pack["url"].startswith(
            f"https://play.example.com/resource-packs/maps/{map_id}/"
        )

        properties = (configured.map_root / str(map_id) / "server.properties").read_text()
        assert f"resource-pack={pack['url']}" in properties
        assert f"resource-pack-sha1={pack['sha1']}" in properties
        assert "require-resource-pack=true" in properties
        assert (
            'resource-pack-prompt={"text":"需要此材质包, 输入 \\\\"go\\\\" 后正常游玩"}'
            in properties
        )

        create = client.post(
            "/api/games",
            json={"map_id": map_id},
            headers={"Authorization": "Bearer secret-token"},
        )
        assert create.status_code == 202, create.text
        worker = Worker(
            configured,
            app_state(client).database,
            FakeRuntime(),
            worker_id="resource-pack-test-worker",
        )
        assert worker.run_once()
        game_id = create.json()["game_id"]
        game_properties = (
            configured.game_root / str(game_id) / "server.properties"
        ).read_text()
        assert f"resource-pack={pack['url']}" in game_properties

        download_path = pack["url"].removeprefix("https://play.example.com")
        download = client.get(download_path)
        assert download.status_code == 200
        assert download.content == resource_pack
        assert download.headers["content-type"] == "application/zip"
        assert download.headers["cache-control"].endswith("immutable")
        assert download.headers["etag"] == f'"sha1-{pack["sha1"]}"'
        assert download.headers["x-content-type-options"] == "nosniff"


def test_resource_pack_with_unsafe_filename_is_renamed(
    settings: Settings, map_zip: bytes
) -> None:
    values = settings.model_dump()
    values["resource_pack_base_url"] = "https://packs.example.com"
    configured = Settings.model_validate(values)
    with TestClient(create_app(configured)) as client:
        upload = client.post(
            "/api/maps",
            data={
                "name": "Renamed pack",
                "mc_version": "1.20.4",
                "paper_build": "497",
            },
            files={
                "map": ("map.zip", map_zip, "application/zip"),
                "resource_pack": (
                    "中文材质包.zip",
                    make_resource_pack_zip(),
                    "application/zip",
                ),
            },
        )
        assert upload.status_code == 201, upload.text
        details = client.get(f"/api/maps/{upload.json()['map_id']}").json()
        assert details["resource_pack"]["filename"] == "resources.zip"
        assert details["resource_pack"]["url"].endswith("/resources.zip")


def test_failed_resource_pack_upload_removes_temporary_files(
    settings: Settings, map_zip: bytes
) -> None:
    values = settings.model_dump()
    values["resource_pack_base_url"] = "https://packs.example.com"
    configured = Settings.model_validate(values)
    with TestClient(create_app(configured)) as client:
        response = client.post(
            "/api/maps",
            data={
                "name": "Invalid pack",
                "mc_version": "1.20.4",
                "paper_build": "497",
            },
            files={
                "map": ("map.zip", map_zip, "application/zip"),
                "resource_pack": ("中文材质包.zip", b"not a zip", "application/zip"),
            },
        )
    assert response.status_code == 422
    assert not any(configured.upload_root.iterdir())
    assert not any(configured.map_root.iterdir())


def test_uses_bundled_resources_zip_when_no_pack_is_uploaded(
    settings: Settings,
) -> None:
    values = settings.model_dump()
    values["resource_pack_base_url"] = "https://packs.example.com"
    configured = Settings.model_validate(values)
    resource_pack = make_resource_pack_zip()
    archive = make_map_zip(
        {"level.dat": b"test-level", "resources.zip": resource_pack}
    )
    with TestClient(create_app(configured)) as client:
        upload = client.post(
            "/api/maps",
            data={
                "name": "Bundled pack",
                "mc_version": "1.20.4",
                "paper_build": "497",
            },
            files={"map": ("map.zip", archive, "application/zip")},
        )
        assert upload.status_code == 201, upload.text
        map_id = upload.json()["map_id"]
        details = client.get(f"/api/maps/{map_id}").json()
        assert details["resource_pack"]["filename"] == "resources.zip"
        assert details["resource_pack"]["required"] is False
        assert not (configured.map_root / str(map_id) / "world" / "resources.zip").exists()


def test_uploaded_resource_pack_overrides_bundled_resources_zip(
    settings: Settings,
) -> None:
    values = settings.model_dump()
    values["resource_pack_base_url"] = "https://packs.example.com"
    configured = Settings.model_validate(values)
    archive = make_map_zip(
        {"level.dat": b"test-level", "resources.zip": b"invalid bundled pack"}
    )
    with TestClient(create_app(configured)) as client:
        upload = client.post(
            "/api/maps",
            data={
                "name": "Explicit pack",
                "mc_version": "1.20.4",
                "paper_build": "497",
            },
            files={
                "map": ("map.zip", archive, "application/zip"),
                "resource_pack": (
                    "visuals.zip",
                    make_resource_pack_zip(),
                    "application/zip",
                ),
            },
        )
        assert upload.status_code == 201, upload.text
        map_id = upload.json()["map_id"]
        details = client.get(f"/api/maps/{map_id}").json()
        assert details["resource_pack"]["filename"] == "visuals.zip"
        assert not (configured.map_root / str(map_id) / "world" / "resources.zip").exists()


def test_interrupted_import_recovers_bundled_resource_pack_metadata(
    settings: Settings,
) -> None:
    values = settings.model_dump()
    values["resource_pack_base_url"] = "https://packs.example.com"
    configured = Settings.model_validate(values)
    archive = make_map_zip(
        {"level.dat": b"test-level", "resources.zip": make_resource_pack_zip()}
    )
    headers = {"Idempotency-Key": "bundled-pack-crash"}
    fields = {
        "name": "Recovered bundled pack",
        "mc_version": "1.20.4",
        "paper_build": "497",
    }
    with TestClient(create_app(configured)) as client:
        first = client.post(
            "/api/maps",
            data=fields,
            files={"map": ("map.zip", archive, "application/zip")},
            headers=headers,
        )
        assert first.status_code == 201, first.text
        map_id = first.json()["map_id"]
        expected = client.get(f"/api/maps/{map_id}").json()["resource_pack"]
        with app_state(client).database.session_factory.begin() as session:
            record = session.get(MapRecord, map_id)
            assert record is not None
            record.state = ResourceState.PREPARING
            record.extra_metadata = {}

    changed_values = configured.model_dump()
    changed_values["resource_pack_base_url"] = "https://new-packs.example.com"
    changed = Settings.model_validate(changed_values)
    with TestClient(create_app(changed)) as client:
        retried = client.post(
            "/api/maps",
            data=fields,
            files={"map": ("map.zip", archive, "application/zip")},
            headers=headers,
        )
        assert retried.status_code == 201, retried.text
        recovered = client.get(f"/api/maps/{map_id}").json()["resource_pack"]
        assert recovered == expected
        assert recovered["url"].startswith("https://packs.example.com/")


def test_interrupted_import_rejects_resource_pack_url_digest_mismatch(
    settings: Settings,
) -> None:
    values = settings.model_dump()
    values["resource_pack_base_url"] = "https://packs.example.com"
    configured = Settings.model_validate(values)
    archive = make_map_zip(
        {"level.dat": b"test-level", "resources.zip": make_resource_pack_zip()}
    )
    fields = {
        "name": "Tampered pack URL",
        "mc_version": "1.20.4",
        "paper_build": "497",
    }
    headers = {"Idempotency-Key": "tampered-pack-url"}
    with TestClient(create_app(configured)) as client:
        first = client.post(
            "/api/maps",
            data=fields,
            files={"map": ("map.zip", archive, "application/zip")},
            headers=headers,
        )
        map_id = first.json()["map_id"]
        map_directory = configured.map_root / str(map_id)
        metadata_path = map_directory / ".mc-manager-resources" / "metadata.json"
        metadata = json.loads(metadata_path.read_text(encoding="utf-8"))
        original_url = metadata["url"]
        metadata["url"] = original_url.replace(metadata["sha1"], "0" * 40)
        metadata_path.write_text(json.dumps(metadata), encoding="utf-8")
        properties_path = map_directory / "server.properties"
        properties_path.write_text(
            properties_path.read_text(encoding="utf-8").replace(
                original_url, metadata["url"]
            ),
            encoding="utf-8",
        )
        with app_state(client).database.session_factory.begin() as session:
            record = session.get(MapRecord, map_id)
            assert record is not None
            record.state = ResourceState.PREPARING
            record.extra_metadata = {}

        retried = client.post(
            "/api/maps",
            data=fields,
            files={"map": ("map.zip", archive, "application/zip")},
            headers=headers,
        )
        assert retried.status_code == 422
        assert retried.json()["error"]["code"] == "resource_pack_metadata_mismatch"


def test_map_publish_uses_target_filesystem_for_atomic_replace(
    app_client: tuple[TestClient, Worker, FakeRuntime],
    map_zip: bytes,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client, _worker, _runtime = app_client
    original_replace = __import__("os").replace

    def same_parent_replace(source: str, destination: str) -> None:
        assert Path(source).parent == Path(destination).parent
        original_replace(source, destination)

    def reject_metadata_copy(*_args: object, **_kwargs: object) -> None:
        raise PermissionError("directory metadata cannot be copied")

    monkeypatch.setattr("mc_manager.services.storage.os.replace", same_parent_replace)
    monkeypatch.setattr("mc_manager.services.storage.shutil.copystat", reject_metadata_copy)
    upload = client.post(
        "/api/maps",
        data={"name": "Cross mount", "mc_version": "1.20.4", "paper_build": "497"},
        files={"map": ("map.zip", map_zip, "application/zip")},
    )
    assert upload.status_code == 201, upload.text


def test_resource_pack_requires_public_base_url(
    app_client: tuple[TestClient, Worker, FakeRuntime], map_zip: bytes
) -> None:
    client, _worker, _runtime = app_client
    response = client.post(
        "/api/maps",
        data={
            "name": "Pack map",
            "mc_version": "1.20.4",
            "paper_build": "497",
        },
        files={
            "map": ("map.zip", map_zip, "application/zip"),
            "resource_pack": (
                "visuals.zip",
                make_resource_pack_zip(),
                "application/zip",
            ),
        },
    )
    assert response.status_code == 422
    assert response.json()["error"]["code"] == "resource_pack_base_url_missing"


def test_rejects_additional_upload_files(settings: Settings, map_zip: bytes) -> None:
    values = settings.model_dump()
    values["resource_pack_base_url"] = "https://packs.example.com"
    configured = Settings.model_validate(values)
    files = [
        ("map", ("map.zip", map_zip, "application/zip")),
        ("res1", ("attachment.zip", b"ordinary attachment", "application/zip")),
    ]

    with TestClient(create_app(configured)) as client:
        response = client.post(
            "/api/maps",
            data={
                "name": "Reserved resource name",
                "mc_version": "1.20.4",
                "paper_build": "497",
            },
            files=files,
        )

    assert response.status_code == 422
    assert response.json()["error"]["code"] == "unexpected_upload"


def test_map_import_removes_untrusted_resource_pack_url(
    app_client: tuple[TestClient, Worker, FakeRuntime], upload_map
) -> None:
    client, _worker, _runtime = app_client
    archive = make_map_zip(
        {
            "world/level.dat": b"test-level",
            "server.properties": (
                b"motd=Trusted map\n"
                b"resource-pack=https://attacker.invalid/pack.zip\n"
                b"resource-pack-sha1=0000000000000000000000000000000000000000\n"
                b"require-resource-pack=true\n"
            ),
        }
    )
    map_id = upload_map(client, archive)
    properties = (
        app_state(client).settings.map_root / str(map_id) / "server.properties"
    ).read_text()
    assert "motd=Trusted map" in properties
    assert "resource-pack=" not in properties
    assert "resource-pack-sha1=" not in properties
    assert "require-resource-pack=" not in properties


def test_map_upload_is_idempotent(
    app_client: tuple[TestClient, Worker, FakeRuntime], map_zip: bytes
) -> None:
    client, _worker, _runtime = app_client
    data = {
        "name": "Idempotent map",
        "mc_version": "1.20.4",
        "paper_build": "497",
        "java_major": "17",
    }
    headers = {"Idempotency-Key": "map-upload-1"}
    first = client.post(
        "/api/maps",
        data=data,
        files={"map": ("map.zip", map_zip, "application/zip")},
        headers=headers,
    )
    second = client.post(
        "/api/maps",
        data=data,
        files={"map": ("map.zip", map_zip, "application/zip")},
        headers=headers,
    )
    assert first.status_code == 201
    assert second.status_code == 201
    assert second.json()["map_id"] == first.json()["map_id"]

    changed = client.post(
        "/api/maps",
        data={**data, "name": "Different map"},
        files={"map": ("map.zip", map_zip, "application/zip")},
        headers=headers,
    )
    assert changed.status_code == 409
    assert changed.json()["error"]["code"] == "idempotency_key_reused"


@pytest.mark.parametrize("interrupted_state", [ResourceState.PREPARING, ResourceState.FAILED])
def test_map_upload_resumes_interrupted_record_after_crash(
    app_client: tuple[TestClient, Worker, FakeRuntime],
    map_zip: bytes,
    interrupted_state: ResourceState,
) -> None:
    client, _worker, _runtime = app_client
    fields = {
        "name": "Recovered map",
        "mc_version": "1.20.4",
        "paper_build": "497",
        "java_major": "17",
    }
    import_hash = _map_import_hash(
        map_digest=hashlib.sha256(map_zip).hexdigest(),
        fields=fields,
        java_major=21,
    )
    with app_state(client).database.session_factory() as session:
        record = MapRecord(
            state=interrupted_state,
            name="Recovered map",
            mc_version="1.20.4",
            paper_build="497",
            java_major=21,
            relative_path="pending",
            import_idempotency_key="map-upload-crashed",
            import_request_hash=import_hash,
            extra_metadata={},
        )
        session.add(record)
        session.flush()
        record.relative_path = f"maps/{record.map_id}"
        expected_map_id = record.map_id
        session.commit()

    response = client.post(
        "/api/maps",
        data=fields,
        files={"map": ("map.zip", map_zip, "application/zip")},
        headers={"Idempotency-Key": "map-upload-crashed"},
    )
    assert response.status_code == 201
    assert response.json()["map_id"] == expected_map_id
    assert (app_state(client).settings.map_root / str(expected_map_id)).is_dir()


def test_map_upload_rejects_oversized_request_before_form_parsing(
    app_client: tuple[TestClient, Worker, FakeRuntime], settings: Settings
) -> None:
    client, _worker, _runtime = app_client
    limit = settings.max_upload_bytes + settings.max_upload_overhead_bytes
    response = client.post(
        "/api/maps",
        content=b"not-a-multipart-body",
        headers={
            "Content-Type": "multipart/form-data; boundary=test",
            "Content-Length": str(limit + 1),
        },
    )
    assert response.status_code == 413
    assert response.json()["error"]["code"] == "upload_too_large"


def test_map_upload_closes_form_files_on_early_validation_error(
    app_client: tuple[TestClient, Worker, FakeRuntime],
    map_zip: bytes,
    monkeypatch,
) -> None:
    client, _worker, _runtime = app_client
    closed = False
    original_close = FormData.close

    async def track_close(form: FormData) -> None:
        nonlocal closed
        closed = True
        await original_close(form)

    monkeypatch.setattr(FormData, "close", track_close)
    response = client.post(
        "/api/maps",
        data={
            "name": "Duplicate map",
            "mc_version": "1.20.4",
            "paper_build": "497",
        },
        files=[
            ("map", ("map.zip", map_zip, "application/zip")),
            ("map", ("other.zip", map_zip, "application/zip")),
        ],
    )

    assert response.status_code == 422
    assert response.json()["error"]["code"] == "duplicate_map"
    assert closed


def test_stop_without_backup_releases_game_and_port(
    app_client: tuple[TestClient, Worker, FakeRuntime],
    map_zip: bytes,
    upload_map,
) -> None:
    client, worker, _runtime = app_client
    map_id = upload_map(client, map_zip)
    game_id = create_ready_game(client, worker, map_id)
    start = client.post("/api/start", json={"game_id": game_id}).json()
    run_task(client, worker, start["task_id"])

    stop = client.post("/api/stop", json={"game_id": game_id, "backup": False})
    assert stop.status_code == 202
    stopped = run_task(client, worker, stop.json()["task_id"])
    assert stopped["status"] == "succeeded"
    assert stopped["result"] == {
        "game_id": game_id,
        "backup_id": None,
        "clean_shutdown": True,
    }
    assert client.get(f"/api/games/{game_id}/backups").json() == []

    status_body = client.get("/api/status").json()
    assert status_body["running_games"] == []
    port = next(item for item in status_body["ports"] if item["port"] == start["port"])
    assert port["state"] == "free"
    assert port["game_id"] is None


def test_backup_failure_releases_stopped_game(
    app_client: tuple[TestClient, Worker, FakeRuntime],
    map_zip: bytes,
    upload_map,
    monkeypatch,
) -> None:
    client, worker, _runtime = app_client
    map_id = upload_map(client, map_zip)
    game_id = create_ready_game(client, worker, map_id)
    start = client.post("/api/start", json={"game_id": game_id}).json()
    run_task(client, worker, start["task_id"])

    def fail_backup(*args, **kwargs):
        raise OSError("disk full")

    monkeypatch.setattr(worker.backups, "create", fail_backup)
    stop = client.post("/api/stop", json={"game_id": game_id})
    assert stop.status_code == 202
    failed = run_task(client, worker, stop.json()["task_id"])
    assert failed["status"] == "failed"
    assert failed["error_code"] == "storage_error"
    assert "disk full" not in failed["error_message"]
    status_body = client.get("/api/status").json()
    assert status_body["running_games"] == []
    port = next(item for item in status_body["ports"] if item["port"] == start["port"])
    assert port["state"] == "free"
    assert port["game_id"] is None


def test_map_upload_explains_specific_import_failures(
    app_client: tuple[TestClient, Worker, FakeRuntime],
) -> None:
    client, _worker, _runtime = app_client
    cases = [
        ({"name": "Fake"}, b"Rar!\x1a\x07\x00bad", "invalid_zip", "RAR"),
        ({"name": "Pack"}, make_resource_pack_zip(), "invalid_map", "pack.mcmeta"),
        (
            {"name": "Bundled", "paper_build": "497"},
            make_map_zip(
                {
                    "world/level.dat": make_versioned_level_dat("1.20.4"),
                    "resources.zip": make_resource_pack_zip(),
                }
            ),
            "resource_pack_base_url_missing",
            "内置的 resources.zip",
        ),
        (
            {"name": "Conflict", "mc_version": "1.20.4", "paper_build": "497"},
            make_map_zip({"level.dat": b"a", "world/other.txt": b"b"}),
            "ambiguous_world_root",
            "world",
        ),
    ]
    for data, payload, code, snippet in cases:
        resp = client.post(
            "/api/maps", data=data, files={"map": ("map.zip", payload, "application/zip")}
        )
        assert resp.status_code == 422
        assert resp.json()["error"]["code"] == code
        assert snippet in resp.json()["error"]["message"]
