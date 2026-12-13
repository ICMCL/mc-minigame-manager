from pathlib import Path

from alembic import command
from alembic.config import Config
from sqlalchemy import create_engine, inspect, select, text

from mc_manager.config import Settings, get_settings
from mc_manager.db import Database
from mc_manager.models import PortLease


def test_initial_migration_creates_control_plane_schema(
    monkeypatch, tmp_path: Path
) -> None:
    database_path = tmp_path / "migrated.db"
    monkeypatch.setenv("MC_DATABASE_URL", f"sqlite:///{database_path}")
    get_settings.cache_clear()
    config = Config("alembic.ini")
    command.upgrade(config, "head")
    engine = create_engine(f"sqlite:///{database_path}")
    tables = set(inspect(engine).get_table_names())
    assert {
        "alembic_version",
        "maps",
        "games",
        "backups",
        "runs",
        "port_leases",
        "tasks",
        "addons",
        "recordings",
        "runtime_kv",
    } <= tables
    assert "runtime_instances" not in tables
    assert "operations" not in tables
    with engine.connect() as connection:
        revision = connection.scalar(text("SELECT version_num FROM alembic_version"))
    assert revision == "20261213_0006"
    get_settings.cache_clear()


def test_nonempty_v1_schema_migrates_to_maps_and_games(monkeypatch, tmp_path: Path) -> None:
    database_path = tmp_path / "legacy.db"
    monkeypatch.setenv("MC_DATABASE_URL", f"sqlite:///{database_path}")
    get_settings.cache_clear()
    config = Config("alembic.ini")
    command.upgrade(config, "20260831_0001")
    engine = create_engine(f"sqlite:///{database_path}")
    now = "2026-08-31 00:00:00"
    with engine.begin() as connection:
        connection.execute(
            text(
                """
                INSERT INTO maps (
                    map_id, kind, state, source_map_id, name, mc_version, data_version,
                    paper_build, java_major, relative_path, extra_metadata,
                    created_at, updated_at
                ) VALUES
                    (1, 'repository', 'ready', NULL, 'Source', '1.20.4', 3700,
                     '497', 17, 'repository/1', '{}', :now, :now),
                    (2, 'active', 'ready', 1, 'Game', '1.20.4', 3700,
                     '497', 17, 'active/2', '{}', :now, :now)
                """
            ),
            {"now": now},
        )
        connection.execute(
            text(
                """
                INSERT INTO runtime_instances (
                    instance_id, map_id, port, desired_state, observed_state,
                    container_name, generation, row_version, created_at, updated_at
                ) VALUES ('run-old', 2, 30000, 'running', 'ready', 'mc-run-old',
                          1, 1, :now, :now)
                """
            ),
            {"now": now},
        )
        connection.execute(
            text(
                """
                INSERT INTO backups (
                    id, active_map_id, backup_id, relative_path, reason,
                    clean_shutdown, retained, size_bytes, sha256, created_at
                ) VALUES (1, 2, '20260831T000000000000Z', 'backups/2/old',
                          'normal_stop', 1, 1, 1, :sha, :now)
                """
            ),
            {"sha": "a" * 64, "now": now},
        )
        connection.execute(
            text(
                """
                INSERT INTO port_leases (
                    port, state, instance_id, generation, reserved_at, updated_at
                ) VALUES (30000, 'active', 'run-old', 1, :now, :now)
                """
            ),
            {"now": now},
        )
        connection.execute(
            text(
                """
                INSERT INTO operations (
                    operation_id, type, status, step, requested_map_id,
                    target_map_id, requested_port, instance_id, attempt_count,
                    next_attempt_at, progress, row_version, created_at, updated_at
                ) VALUES ('task-old', 'start', 'succeeded', 'completed', 1, 2,
                          30000, 'run-old', 1, :now, 1.0, 1, :now, :now)
                """
            ),
            {"now": now},
        )

    command.upgrade(config, "head")
    with engine.connect() as connection:
        assert connection.execute(text("SELECT map_id, name FROM maps")).all() == [
            (1, "Source")
        ]
        assert connection.execute(
            text("SELECT game_id, map_id, name FROM games")
        ).all() == [(2, 1, "Game")]
        assert connection.execute(
            text("SELECT source_type, server_settings FROM maps")
        ).all() == [("uploaded", "{}")]
        assert connection.execute(text("SELECT server_settings FROM games")).all() == [
            ("{}",)
        ]
        assert connection.execute(text("SELECT run_id, game_id FROM runs")).all() == [
            ("run-old", 2)
        ]
        assert connection.execute(
            text("SELECT task_id, map_id, game_id, run_id, backup_requested FROM tasks")
        ).all() == [("task-old", 1, 2, "run-old", 1)]
        assert connection.scalar(text("SELECT game_id FROM backups")) == 2
        assert connection.scalar(text("SELECT run_id FROM port_leases")) == "run-old"
    get_settings.cache_clear()


def test_database_initialize_preserves_absolute_sqlite_path(tmp_path: Path) -> None:
    database_path = tmp_path / "nested" / "manager.db"
    storage = tmp_path / "storage"
    settings = Settings(
        database_url=f"sqlite:///{database_path}",
        storage_root=storage,
        port_min=32000,
        port_max=32000,
    )
    Database(settings).initialize()
    assert database_path.is_file()


def test_database_initialize_removes_free_ports_outside_configured_pool(
    tmp_path: Path,
) -> None:
    database_path = tmp_path / "manager.db"
    storage = tmp_path / "storage"
    wide_database = Database(
        Settings(
            database_url=f"sqlite:///{database_path}",
            storage_root=storage,
            port_min=32000,
            port_max=32099,
        )
    )
    wide_database.initialize()
    wide_database.engine.dispose()

    narrow_database = Database(
        Settings(
            database_url=f"sqlite:///{database_path}",
            storage_root=storage,
            port_min=32000,
            port_max=32002,
        )
    )
    narrow_database.initialize()
    with narrow_database.session_factory() as session:
        ports = list(session.scalars(select(PortLease.port).order_by(PortLease.port)))
    narrow_database.engine.dispose()

    assert ports == [32000, 32001, 32002]


def test_v5_migration_recovers_stale_alembic_batch_tables(
    monkeypatch, tmp_path: Path
) -> None:
    database_path = tmp_path / "interrupted.db"
    monkeypatch.setenv("MC_DATABASE_URL", f"sqlite:///{database_path}")
    get_settings.cache_clear()
    config = Config("alembic.ini")
    command.upgrade(config, "20260904_0004")
    engine = create_engine(f"sqlite:///{database_path}")
    with engine.begin() as connection:
        now = "2026-09-05 00:00:00"
        connection.execute(
            text(
                """
                INSERT INTO maps (
                    map_id, state, name, mc_version, paper_build, java_major,
                    relative_path, extra_metadata, created_at, updated_at
                ) VALUES (1, 'ready', 'Source', '1.20.4', '497', 21,
                          'maps/1', '{}', :now, :now)
                """
            ),
            {"now": now},
        )
        connection.execute(
            text(
                """
                INSERT INTO games (
                    game_id, map_id, state, name, relative_path, created_at, updated_at
                ) VALUES (1, 1, 'ready', 'Game', 'games/1', :now, :now)
                """
            ),
            {"now": now},
        )
        connection.execute(text("CREATE TABLE _alembic_tmp_maps (orphan INTEGER)"))
        connection.execute(text("CREATE TABLE _alembic_tmp_games (orphan INTEGER)"))

    command.upgrade(config, "head")

    inspector = inspect(engine)
    assert "_alembic_tmp_maps" not in inspector.get_table_names()
    assert "_alembic_tmp_games" not in inspector.get_table_names()
    assert {column["name"] for column in inspector.get_columns("maps")} >= {
        "source_type",
        "server_settings",
    }
    assert {column["name"] for column in inspector.get_columns("games")} >= {
        "server_settings",
        "server_core",
        "addon_config",
    }
    assert {column["name"] for column in inspector.get_columns("tasks")} >= {"auto_start"}
    assert {"addons", "recordings", "runtime_kv"} <= set(inspector.get_table_names())
    with engine.connect() as connection:
        assert connection.execute(
            text("SELECT server_core, addon_config FROM games")
        ).all() == [("paper", "{}")]
    get_settings.cache_clear()
