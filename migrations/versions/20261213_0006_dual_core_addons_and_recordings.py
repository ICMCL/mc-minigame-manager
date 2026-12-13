"""Add dual server core, addons library, recordings index, and runtime KV.

Revision ID: 20261213_0006
Revises: 20260904_0005
Create Date: 2026-12-13
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "20261213_0006"
down_revision: str | None = "20260904_0005"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def _recover_interrupted_batch(table_name: str) -> set[str]:
    temporary_name = f"_alembic_tmp_{table_name}"
    bind = op.get_bind()
    tables = set(sa.inspect(bind).get_table_names())
    if table_name in tables and temporary_name in tables:
        op.drop_table(temporary_name)
    elif table_name not in tables and temporary_name in tables:
        op.rename_table(temporary_name, table_name)
    elif table_name not in tables:
        raise RuntimeError(f"Migration requires the {table_name} table")
    return {column["name"] for column in sa.inspect(bind).get_columns(table_name)}


def upgrade() -> None:
    bind = op.get_bind()
    existing_tables = set(sa.inspect(bind).get_table_names())

    game_columns = _recover_interrupted_batch("games")
    if "server_core" not in game_columns:
        op.add_column(
            "games",
            sa.Column(
                "server_core",
                sa.Enum("paper", "fabric", name="server_core", native_enum=False),
                nullable=False,
                server_default="paper",
            ),
        )
    if "addon_config" not in game_columns:
        op.add_column(
            "games",
            sa.Column(
                "addon_config",
                sa.JSON(),
                nullable=False,
                server_default=sa.text("'{}'"),
            ),
        )

    task_columns = _recover_interrupted_batch("tasks")
    if "auto_start" not in task_columns:
        op.add_column(
            "tasks",
            sa.Column(
                "auto_start",
                sa.Boolean(),
                nullable=False,
                server_default=sa.false(),
            ),
        )

    if "addons" not in existing_tables:
        op.create_table(
            "addons",
            sa.Column("addon_id", sa.Integer(), primary_key=True, autoincrement=True),
            sa.Column("name", sa.String(length=255), nullable=False),
            sa.Column("slug", sa.String(length=128), nullable=False),
            sa.Column(
                "source_type",
                sa.Enum("uploaded", "modrinth", name="addon_source_type", native_enum=False),
                nullable=False,
            ),
            sa.Column(
                "supported_cores",
                sa.JSON(),
                nullable=False,
                server_default=sa.text("'[]'"),
            ),
            sa.Column("modrinth_project_id", sa.String(length=32), nullable=True),
            sa.Column("version", sa.String(length=128), nullable=True),
            sa.Column(
                "mc_versions",
                sa.JSON(),
                nullable=False,
                server_default=sa.text("'[]'"),
            ),
            sa.Column("sha256", sa.String(length=64), nullable=True),
            sa.Column("filename", sa.String(length=255), nullable=True),
            sa.Column("size_bytes", sa.Integer(), nullable=True),
            sa.Column(
                "requires_client_mod",
                sa.Boolean(),
                nullable=False,
                server_default=sa.false(),
            ),
            sa.Column(
                "default_enabled",
                sa.Boolean(),
                nullable=False,
                server_default=sa.false(),
            ),
            sa.Column(
                "extra_metadata",
                sa.JSON(),
                nullable=False,
                server_default=sa.text("'{}'"),
            ),
            sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
            sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
            sa.UniqueConstraint("modrinth_project_id", name="uq_addons_modrinth_project"),
        )
        op.create_index("ix_addons_slug", "addons", ["slug"])
        op.create_index("ix_addons_sha256", "addons", ["sha256"])

    if "recordings" not in existing_tables:
        op.create_table(
            "recordings",
            sa.Column("recording_id", sa.Integer(), primary_key=True, autoincrement=True),
            sa.Column(
                "game_id",
                sa.Integer(),
                sa.ForeignKey("games.game_id", ondelete="CASCADE"),
                nullable=False,
            ),
            sa.Column(
                "run_id",
                sa.String(length=36),
                sa.ForeignKey("runs.run_id", ondelete="SET NULL"),
                nullable=True,
            ),
            sa.Column(
                "kind",
                sa.Enum("player", "chunk", name="recording_kind", native_enum=False),
                nullable=False,
            ),
            sa.Column(
                "format",
                sa.Enum(
                    "flashback",
                    "replay_mod",
                    name="recording_format",
                    native_enum=False,
                ),
                nullable=False,
            ),
            sa.Column("target_name", sa.String(length=128), nullable=False),
            sa.Column("player_uuid", sa.String(length=36), nullable=True),
            sa.Column("mc_version", sa.String(length=32), nullable=False),
            sa.Column(
                "voice_recorded",
                sa.Boolean(),
                nullable=False,
                server_default=sa.false(),
            ),
            sa.Column("duration_ms", sa.Integer(), nullable=True),
            sa.Column("size_bytes", sa.Integer(), nullable=False),
            sa.Column("sha256", sa.String(length=64), nullable=False),
            sa.Column("filename", sa.String(length=255), nullable=False),
            sa.Column("relative_path", sa.String(length=1024), nullable=False, unique=True),
            sa.Column(
                "clean_shutdown",
                sa.Boolean(),
                nullable=False,
                server_default=sa.true(),
            ),
            sa.Column(
                "retained",
                sa.Boolean(),
                nullable=False,
                server_default=sa.true(),
            ),
            sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        )
        op.create_index("ix_recordings_game_id", "recordings", ["game_id"])
        op.create_index("ix_recordings_run_id", "recordings", ["run_id"])
        op.create_index("ix_recordings_retained", "recordings", ["retained"])

    if "runtime_kv" not in existing_tables:
        op.create_table(
            "runtime_kv",
            sa.Column("key", sa.String(length=255), primary_key=True),
            sa.Column(
                "value",
                sa.JSON(),
                nullable=False,
                server_default=sa.text("'{}'"),
            ),
            sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        )


def downgrade() -> None:
    op.drop_table("runtime_kv")
    op.drop_table("recordings")
    op.drop_table("addons")
    with op.batch_alter_table("tasks") as batch:
        batch.drop_column("auto_start")
    with op.batch_alter_table("games") as batch:
        batch.drop_column("addon_config")
        batch.drop_column("server_core")
