from __future__ import annotations

from datetime import UTC, datetime
from enum import Enum
from typing import Any, TypeVar, cast

from sqlalchemy import (
    JSON,
    Boolean,
    DateTime,
    Float,
    ForeignKey,
    Index,
    Integer,
    String,
    Text,
    UniqueConstraint,
    text,
)
from sqlalchemy import (
    Enum as SAEnum,
)
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column, relationship

from mc_manager.enums import (
    AddonSourceType,
    DesiredState,
    MapSourceType,
    ObservedState,
    PortState,
    RecordingFormat,
    RecordingKind,
    ResourceState,
    ServerCore,
    TaskStatus,
    TaskType,
)

EnumT = TypeVar("EnumT", bound=Enum)


def utcnow() -> datetime:
    return datetime.now(UTC)


def enum_type(enum_class: type[EnumT], name: str) -> SAEnum:
    def values(members: type[Enum]) -> list[str]:
        return [member.value for member in members]

    return SAEnum(
        enum_class,
        name=name,
        native_enum=False,
        values_callable=values,
        validate_strings=True,
    )


class Base(DeclarativeBase):
    pass


class MapRecord(Base):
    __tablename__ = "maps"

    map_id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    state: Mapped[ResourceState] = mapped_column(
        enum_type(ResourceState, "resource_state"),
        default=ResourceState.PREPARING,
        nullable=False,
    )
    name: Mapped[str] = mapped_column(String(255), nullable=False)
    source_type: Mapped[MapSourceType] = mapped_column(
        enum_type(MapSourceType, "map_source_type"),
        default=MapSourceType.UPLOADED,
        nullable=False,
    )
    mc_version: Mapped[str] = mapped_column(String(32), nullable=False)
    data_version: Mapped[int | None] = mapped_column(Integer, nullable=True)
    paper_build: Mapped[str] = mapped_column(String(64), nullable=False)
    java_major: Mapped[int] = mapped_column(Integer, nullable=False)
    paper_url: Mapped[str | None] = mapped_column(Text, nullable=True)
    paper_sha256: Mapped[str | None] = mapped_column(String(64), nullable=True)
    relative_path: Mapped[str] = mapped_column(String(1024), unique=True, nullable=False)
    content_sha256: Mapped[str | None] = mapped_column(String(64), nullable=True)
    import_idempotency_key: Mapped[str | None] = mapped_column(
        String(255), unique=True, nullable=True
    )
    import_request_hash: Mapped[str | None] = mapped_column(String(64), nullable=True)
    extra_metadata: Mapped[dict[str, Any]] = mapped_column(JSON, default=dict, nullable=False)
    server_settings: Mapped[dict[str, Any]] = mapped_column(JSON, default=dict, nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utcnow, onupdate=utcnow
    )
    games: Mapped[list[GameRecord]] = relationship(
        back_populates="map", passive_deletes=True
    )

    @property
    def resource_pack(self) -> dict[str, Any] | None:
        value = self.extra_metadata.get("resource_pack")
        return cast(dict[str, Any], value) if isinstance(value, dict) else None

    @property
    def description(self) -> str | None:
        value = self.extra_metadata.get("description")
        return value if isinstance(value, str) and value else None


class GameRecord(Base):
    __tablename__ = "games"

    game_id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    map_id: Mapped[int] = mapped_column(
        ForeignKey("maps.map_id", ondelete="RESTRICT"), nullable=False, index=True
    )
    state: Mapped[ResourceState] = mapped_column(
        enum_type(ResourceState, "resource_state"),
        default=ResourceState.PREPARING,
        nullable=False,
    )
    name: Mapped[str] = mapped_column(String(255), nullable=False)
    relative_path: Mapped[str] = mapped_column(String(1024), unique=True, nullable=False)
    content_sha256: Mapped[str | None] = mapped_column(String(64), nullable=True)
    server_core: Mapped[ServerCore] = mapped_column(
        enum_type(ServerCore, "server_core"),
        default=ServerCore.PAPER,
        nullable=False,
    )
    server_settings: Mapped[dict[str, Any]] = mapped_column(JSON, default=dict, nullable=False)
    addon_config: Mapped[dict[str, Any]] = mapped_column(JSON, default=dict, nullable=False)
    task_lock_id: Mapped[str | None] = mapped_column(String(36), nullable=True, index=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utcnow, onupdate=utcnow
    )
    last_played_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))

    map: Mapped[MapRecord] = relationship(back_populates="games", lazy="joined")
    backups: Mapped[list[BackupRecord]] = relationship(
        back_populates="game", cascade="all, delete-orphan", lazy="selectin"
    )
    recordings: Mapped[list[RecordingRecord]] = relationship(
        back_populates="game", cascade="all, delete-orphan", lazy="select"
    )

    @property
    def retained_backups(self) -> list[BackupRecord]:
        return [backup for backup in self.backups if backup.retained]

    @property
    def retained_recordings(self) -> list[RecordingRecord]:
        return [recording for recording in self.recordings if recording.retained]


class BackupRecord(Base):
    __tablename__ = "backups"
    __table_args__ = (
        UniqueConstraint("game_id", "backup_id", name="uq_backup_game_time"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    game_id: Mapped[int] = mapped_column(
        ForeignKey("games.game_id", ondelete="CASCADE"), nullable=False, index=True
    )
    backup_id: Mapped[str] = mapped_column(String(32), nullable=False)
    relative_path: Mapped[str] = mapped_column(String(1024), unique=True, nullable=False)
    reason: Mapped[str] = mapped_column(String(64), nullable=False)
    clean_shutdown: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)
    retained: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False, index=True)
    size_bytes: Mapped[int] = mapped_column(Integer, nullable=False)
    sha256: Mapped[str] = mapped_column(String(64), nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)

    game: Mapped[GameRecord] = relationship(back_populates="backups")


class RunRecord(Base):
    __tablename__ = "runs"

    run_id: Mapped[str] = mapped_column(String(36), primary_key=True)
    game_id: Mapped[int] = mapped_column(
        ForeignKey("games.game_id", ondelete="CASCADE"), nullable=False, index=True
    )
    port: Mapped[int] = mapped_column(Integer, nullable=False, index=True)
    desired_state: Mapped[DesiredState] = mapped_column(
        enum_type(DesiredState, "desired_state"), nullable=False
    )
    observed_state: Mapped[ObservedState] = mapped_column(
        enum_type(ObservedState, "observed_state"), nullable=False
    )
    container_name: Mapped[str] = mapped_column(String(128), unique=True, nullable=False)
    container_id: Mapped[str | None] = mapped_column(String(128))
    generation: Mapped[int] = mapped_column(Integer, default=1, nullable=False)
    row_version: Mapped[int] = mapped_column(Integer, default=1, nullable=False)
    last_error: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utcnow, onupdate=utcnow
    )
    ready_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    stopped_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))

    game: Mapped[GameRecord] = relationship(lazy="joined")


Index(
    "uq_one_live_run_per_game",
    RunRecord.game_id,
    unique=True,
    sqlite_where=text(
        "observed_state IN ('preparing','starting','ready','stopping','backing_up','unknown')"
    ),
)


class PortLease(Base):
    __tablename__ = "port_leases"

    port: Mapped[int] = mapped_column(Integer, primary_key=True)
    state: Mapped[PortState] = mapped_column(
        enum_type(PortState, "port_state"), default=PortState.FREE, nullable=False
    )
    run_id: Mapped[str | None] = mapped_column(
        ForeignKey("runs.run_id", ondelete="SET NULL"), unique=True
    )
    generation: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    reserved_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utcnow, onupdate=utcnow
    )


class TaskRecord(Base):
    __tablename__ = "tasks"

    task_id: Mapped[str] = mapped_column(String(36), primary_key=True)
    type: Mapped[TaskType] = mapped_column(
        enum_type(TaskType, "task_type"), nullable=False
    )
    status: Mapped[TaskStatus] = mapped_column(
        enum_type(TaskStatus, "task_status"), nullable=False, index=True
    )
    step: Mapped[str] = mapped_column(String(64), default="queued", nullable=False)
    idempotency_key: Mapped[str | None] = mapped_column(String(255), unique=True)
    request_hash: Mapped[str | None] = mapped_column(String(64))
    map_id: Mapped[int | None] = mapped_column(
        ForeignKey("maps.map_id", ondelete="SET NULL"), index=True
    )
    game_id: Mapped[int | None] = mapped_column(
        ForeignKey("games.game_id", ondelete="SET NULL"), index=True
    )
    backup_id: Mapped[str | None] = mapped_column(String(32))
    requested_port: Mapped[int | None] = mapped_column(Integer)
    backup_requested: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)
    auto_start: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    run_id: Mapped[str | None] = mapped_column(
        ForeignKey("runs.run_id", ondelete="SET NULL"), index=True
    )
    claimed_by: Mapped[str | None] = mapped_column(String(128))
    lease_expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    attempt_count: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    next_attempt_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    error_code: Mapped[str | None] = mapped_column(String(128))
    error_message: Mapped[str | None] = mapped_column(Text)
    result: Mapped[dict[str, Any] | None] = mapped_column(JSON)
    progress: Mapped[float] = mapped_column(Float, default=0.0, nullable=False)
    row_version: Mapped[int] = mapped_column(Integer, default=1, nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utcnow, onupdate=utcnow
    )
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


Index(
    "uq_one_pending_stop_per_run",
    TaskRecord.run_id,
    unique=True,
    sqlite_where=text("type = 'stop' AND status IN ('pending','running')"),
)


class AddonRecord(Base):
    __tablename__ = "addons"
    __table_args__ = (
        UniqueConstraint("modrinth_project_id", name="uq_addons_modrinth_project"),
    )

    addon_id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    name: Mapped[str] = mapped_column(String(255), nullable=False)
    slug: Mapped[str] = mapped_column(String(128), nullable=False, index=True)
    source_type: Mapped[AddonSourceType] = mapped_column(
        enum_type(AddonSourceType, "addon_source_type"), nullable=False
    )
    supported_cores: Mapped[list[str]] = mapped_column(JSON, default=list, nullable=False)
    modrinth_project_id: Mapped[str | None] = mapped_column(String(32), nullable=True)
    version: Mapped[str | None] = mapped_column(String(128), nullable=True)
    mc_versions: Mapped[list[str]] = mapped_column(JSON, default=list, nullable=False)
    sha256: Mapped[str | None] = mapped_column(String(64), nullable=True, index=True)
    filename: Mapped[str | None] = mapped_column(String(255), nullable=True)
    size_bytes: Mapped[int | None] = mapped_column(Integer, nullable=True)
    requires_client_mod: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    default_enabled: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    extra_metadata: Mapped[dict[str, Any]] = mapped_column(JSON, default=dict, nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utcnow, onupdate=utcnow
    )


class RecordingRecord(Base):
    __tablename__ = "recordings"

    recording_id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    game_id: Mapped[int] = mapped_column(
        ForeignKey("games.game_id", ondelete="CASCADE"), nullable=False, index=True
    )
    run_id: Mapped[str | None] = mapped_column(
        ForeignKey("runs.run_id", ondelete="SET NULL"), nullable=True, index=True
    )
    kind: Mapped[RecordingKind] = mapped_column(
        enum_type(RecordingKind, "recording_kind"), nullable=False
    )
    format: Mapped[RecordingFormat] = mapped_column(
        enum_type(RecordingFormat, "recording_format"), nullable=False
    )
    target_name: Mapped[str] = mapped_column(String(128), nullable=False)
    player_uuid: Mapped[str | None] = mapped_column(String(36), nullable=True)
    mc_version: Mapped[str] = mapped_column(String(32), nullable=False)
    voice_recorded: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    duration_ms: Mapped[int | None] = mapped_column(Integer, nullable=True)
    size_bytes: Mapped[int] = mapped_column(Integer, nullable=False)
    sha256: Mapped[str] = mapped_column(String(64), nullable=False)
    filename: Mapped[str] = mapped_column(String(255), nullable=False)
    relative_path: Mapped[str] = mapped_column(String(1024), unique=True, nullable=False)
    clean_shutdown: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)
    retained: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False, index=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)

    game: Mapped[GameRecord] = relationship(back_populates="recordings")


class RuntimeKV(Base):
    __tablename__ = "runtime_kv"

    key: Mapped[str] = mapped_column(String(255), primary_key=True)
    value: Mapped[dict[str, Any]] = mapped_column(JSON, default=dict, nullable=False)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utcnow, onupdate=utcnow
    )
