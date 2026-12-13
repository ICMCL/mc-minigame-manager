from datetime import UTC, datetime
from typing import Any, Literal, Self

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from mc_manager.enums import (
    AddonSourceType,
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


class ApiModel(BaseModel):
    @field_validator("*", mode="after", check_fields=False)
    @classmethod
    def attach_utc_timezone(cls, value: Any) -> Any:
        if isinstance(value, datetime):
            return value.replace(tzinfo=UTC) if value.tzinfo is None else value.astimezone(UTC)
        return value


STRUCTURED_SERVER_PROPERTIES = {
    "allow-flight",
    "difficulty",
    "gamemode",
    "generate-structures",
    "hardcore",
    "level-seed",
    "level-type",
    "max-players",
    "pvp",
    "simulation-distance",
    "spawn-protection",
    "view-distance",
    "white-list",
}
RESERVED_SERVER_PROPERTIES = {
    "enable-command-block",
    "enable-query",
    "function-permission-level",
    "level-name",
    "op-permission-level",
    "require-resource-pack",
    "server-port",
}


class ServerSettings(ApiModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    spawn_protection: int | None = Field(default=None, ge=0, le=10_000)
    gamemode: Literal["survival", "creative", "adventure", "spectator"] | None = None
    difficulty: Literal["peaceful", "easy", "normal", "hard"] | None = None
    hardcore: bool | None = None
    pvp: bool | None = None
    allow_flight: bool | None = None
    max_players: int | None = Field(default=None, ge=1, le=10_000)
    white_list: bool | None = None
    view_distance: int | None = Field(default=None, ge=3, le=32)
    simulation_distance: int | None = Field(default=None, ge=3, le=32)
    level_seed: str | None = Field(default=None, max_length=128)
    level_type: str | None = Field(default=None, min_length=1, max_length=128)
    generate_structures: bool | None = None
    custom: dict[str, str] = Field(default_factory=dict)

    @field_validator("level_seed", "level_type", mode="before")
    @classmethod
    def empty_world_setting_is_unset(cls, value: Any) -> Any:
        return None if isinstance(value, str) and not value.strip() else value

    @model_validator(mode="after")
    def validate_custom_properties(self) -> Self:
        for key, value in self.custom.items():
            normalized_key = key.strip().lower()
            if not normalized_key or len(key) > 128:
                raise ValueError("自定义属性名不能为空且不能超过 128 个字符")
            if any(
                character
                not in "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789_.-"
                for character in key
            ):
                raise ValueError(f"自定义属性名无效: {key}")
            if normalized_key in STRUCTURED_SERVER_PROPERTIES:
                raise ValueError(f"自定义属性与结构化字段重复: {key}")
            if normalized_key in RESERVED_SERVER_PROPERTIES or normalized_key.startswith(
                "resource-pack"
            ):
                raise ValueError(f"不能覆盖系统托管属性: {key}")
            if len(value) > 1024 or any(character in value for character in "\r\n\0"):
                raise ValueError(f"自定义属性值无效: {key}")
        for field_name in ("level_seed", "level_type"):
            value = getattr(self, field_name)
            if value is not None and any(character in value for character in "\r\n\0"):
                raise ValueError(f"{field_name} 不能包含控制字符")
        return self


class BackupView(ApiModel):
    model_config = ConfigDict(from_attributes=True)

    backup_id: str
    reason: str
    clean_shutdown: bool
    size_bytes: int
    sha256: str
    created_at: datetime


class ResourcePackView(ApiModel):
    filename: str
    sha1: str
    sha256: str
    size_bytes: int
    pack_format: int
    required: bool
    prompt: str | None
    url: str


class MapView(ApiModel):
    model_config = ConfigDict(from_attributes=True)

    map_id: int
    state: ResourceState
    name: str
    source_type: MapSourceType
    mc_version: str
    data_version: int | None
    paper_build: str
    java_major: int
    created_at: datetime
    resource_pack: ResourcePackView | None
    server_settings: ServerSettings
    description: str | None = None
    has_icon: bool = False


class UpdateMapRequest(ApiModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    name: str | None = Field(default=None, min_length=1, max_length=255)
    description: str | None = Field(default=None, max_length=2000)
    server_settings: ServerSettings | None = None
    resource_pack_required: bool | None = None
    resource_pack_prompt: str | None = Field(default=None, max_length=256)

    @field_validator("description", mode="after")
    @classmethod
    def empty_description_is_none(cls, value: str | None) -> str | None:
        return value or None

    @model_validator(mode="after")
    def reject_null_settings(self) -> Self:
        for field_name in ("name", "server_settings", "resource_pack_required"):
            if field_name in self.model_fields_set and getattr(self, field_name) is None:
                raise ValueError(f"{field_name} 不能为 null")
        return self


class RecordingChunkArea(ApiModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    name: str = Field(min_length=1, max_length=64, pattern=r"^[A-Za-z0-9_-]{1,64}$")
    dimension: str = Field(
        default="minecraft:overworld",
        min_length=3,
        max_length=128,
        pattern=r"^[a-z0-9_.-]+:[a-z0-9_./-]+$",
    )
    from_x: int = Field(ge=-1_875_000, le=1_875_000)
    from_z: int = Field(ge=-1_875_000, le=1_875_000)
    to_x: int = Field(ge=-1_875_000, le=1_875_000)
    to_z: int = Field(ge=-1_875_000, le=1_875_000)


class GameAddonConfig(ApiModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    managed_addons: list[str] = Field(default_factory=list)
    custom_addon_ids: list[int] = Field(default_factory=list)
    voice_enabled: bool = False
    voice_broadcast_range: float = Field(default=128.0, ge=16.0, le=2048.0)
    recording_enabled: bool = False
    recording_chunks: list[RecordingChunkArea] = Field(default_factory=list, max_length=16)
    memory_override: str | None = Field(default=None, pattern=r"^\d+[mMgG]$")

    @field_validator("managed_addons", mode="after")
    @classmethod
    def deduplicate_managed_addons(cls, value: list[str]) -> list[str]:
        return list(dict.fromkeys(item.strip().lower() for item in value if item.strip()))

    @field_validator("custom_addon_ids", mode="after")
    @classmethod
    def deduplicate_custom_addons(cls, value: list[int]) -> list[int]:
        if any(item <= 0 for item in value):
            raise ValueError("扩展 ID 必须为正整数")
        return list(dict.fromkeys(value))

    @field_validator("memory_override", mode="before")
    @classmethod
    def empty_memory_is_none(cls, value: Any) -> Any:
        return None if isinstance(value, str) and not value.strip() else value


class GameServerSettings(ServerSettings):
    connection_throttle: int | None = Field(default=None, ge=0, le=2_147_483_647, strict=True)


class GameView(ApiModel):
    model_config = ConfigDict(from_attributes=True)

    game_id: int
    map_id: int
    map_name: str
    mc_version: str
    paper_build: str
    java_major: int
    server_core: ServerCore = ServerCore.PAPER
    state: ResourceState
    name: str
    created_at: datetime
    last_played_at: datetime | None
    runtime_state: ObservedState | None = None
    port: int | None = None
    public_address: str | None = None
    backups: list[BackupView] = Field(default_factory=list[BackupView])
    recording_count: int = 0
    server_settings: GameServerSettings
    addon_config: GameAddonConfig = Field(default_factory=GameAddonConfig)


class UpdateGameRequest(ApiModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    name: str | None = Field(default=None, min_length=1, max_length=255)
    server_settings: GameServerSettings | None = None
    addon_config: GameAddonConfig | None = None

    @model_validator(mode="after")
    def reject_null_fields(self) -> Self:
        for field_name in ("name", "server_settings", "addon_config"):
            if field_name in self.model_fields_set and getattr(self, field_name) is None:
                raise ValueError(f"{field_name} 不能为 null")
        return self


class GameLogsView(ApiModel):
    game_id: int
    lines: list[str]
    available: bool
    truncated: bool


class CreateGameRequest(ApiModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    map_id: int = Field(gt=0)
    name: str | None = Field(default=None, min_length=1, max_length=255)
    server_core: ServerCore = ServerCore.PAPER
    server_settings: GameServerSettings | None = None
    addon_config: GameAddonConfig | None = None
    auto_start: bool = False
    port: int | None = Field(default=None, ge=1024, le=65535)


class GenerateMapRequest(ApiModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    name: str = Field(min_length=1, max_length=255)
    description: str | None = Field(default=None, max_length=2000)
    mc_version: str = Field(min_length=1, max_length=32)
    paper_build: str | None = Field(default=None, min_length=1, max_length=64)
    paper_url: str | None = Field(default=None, max_length=2048)
    paper_sha256: str | None = Field(default=None, min_length=64, max_length=64)
    server_settings: ServerSettings = Field(default_factory=ServerSettings)

    @field_validator("description", mode="after")
    @classmethod
    def empty_description_is_none(cls, value: str | None) -> str | None:
        return value or None


class StartRequest(ApiModel):
    model_config = ConfigDict(extra="forbid")

    game_id: int = Field(gt=0)
    port: int | None = Field(default=None, ge=1024, le=65535)


class StopRequest(ApiModel):
    model_config = ConfigDict(extra="forbid")

    game_id: int = Field(gt=0)
    backup: bool = True


class LoadRequest(ApiModel):
    model_config = ConfigDict(extra="forbid")

    game_id: int = Field(gt=0)
    backup_id: str = Field(min_length=10, max_length=32)


class TaskView(ApiModel):
    model_config = ConfigDict(from_attributes=True)

    task_id: str
    type: TaskType
    status: TaskStatus
    step: str
    map_id: int | None
    game_id: int | None
    backup_id: str | None
    requested_port: int | None
    progress: float
    result: dict[str, Any] | None
    error_code: str | None
    error_message: str | None
    created_at: datetime
    updated_at: datetime
    finished_at: datetime | None


class CreateGameAccepted(ApiModel):
    task_id: str
    game_id: int
    map_id: int
    status: TaskStatus = TaskStatus.PENDING


class StartAccepted(ApiModel):
    task_id: str
    game_id: int
    port: int
    status: TaskStatus = TaskStatus.PENDING


class StopAccepted(ApiModel):
    task_id: str
    game_id: int
    status: TaskStatus = TaskStatus.PENDING


class DeleteGameAccepted(ApiModel):
    task_id: str
    game_id: int
    status: TaskStatus = TaskStatus.PENDING


class LoadAccepted(ApiModel):
    task_id: str
    game_id: int
    backup_id: str
    status: TaskStatus = TaskStatus.PENDING


class RunningGameView(ApiModel):
    game_id: int
    game_name: str
    mc_version: str
    server_core: ServerCore = ServerCore.PAPER
    voice_enabled: bool = False
    recording_enabled: bool = False
    last_played_at: datetime | None
    observed_state: ObservedState
    port: int
    public_address: str | None
    last_error: str | None


class PortView(ApiModel):
    port: int
    state: PortState
    game_id: int | None


class StatusView(ApiModel):
    running_games: list[RunningGameView]
    tasks: list[TaskView]
    ports: list[PortView]


class UploadResult(ApiModel):
    map_id: int
    name: str
    mc_version: str


class PaperVersionView(ApiModel):
    version: str
    java_major: int


class CoreVersionView(ApiModel):
    version: str
    java_major: int
    paper_supported: bool = True
    fabric_supported: bool = False


class ManagedAddonCatalogItem(ApiModel):
    key: str
    name: str
    description: str
    category: Literal["optimization", "recording", "voice", "utility"]
    supported_cores: list[ServerCore]
    default_enabled: bool = False
    recommended: bool = False
    requires_client_mod: bool = False
    available: bool = True
    bundled_by_core: bool = False
    reason: str | None = None
    modrinth_project_id: str | None = None


class AddonView(ApiModel):
    model_config = ConfigDict(from_attributes=True)

    addon_id: int
    name: str
    slug: str
    source_type: AddonSourceType
    supported_cores: list[ServerCore]
    modrinth_project_id: str | None
    version: str | None
    mc_versions: list[str]
    sha256: str | None
    filename: str | None
    size_bytes: int | None
    requires_client_mod: bool
    default_enabled: bool
    extra_metadata: dict[str, Any] = Field(default_factory=dict)
    created_at: datetime


class ImportModrinthAddonRequest(ApiModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    project_id: str = Field(min_length=2, max_length=64, pattern=r"^[A-Za-z0-9_-]+$")
    default_enabled: bool = False


class UpdateAddonRequest(ApiModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    name: str | None = Field(default=None, min_length=1, max_length=255)
    default_enabled: bool | None = None
    requires_client_mod: bool | None = None


class ModrinthSearchHitView(ApiModel):
    project_id: str
    slug: str
    title: str
    description: str
    author: str
    icon_url: str | None = None
    downloads: int = 0
    supported_cores: list[ServerCore] = Field(default_factory=list)
    requires_client_mod: bool = False
    already_managed: bool = False
    already_imported_id: int | None = None


class RecordingView(ApiModel):
    model_config = ConfigDict(from_attributes=True)

    recording_id: int
    game_id: int
    run_id: str | None
    kind: RecordingKind
    format: RecordingFormat
    target_name: str
    player_uuid: str | None
    mc_version: str
    voice_recorded: bool
    duration_ms: int | None
    size_bytes: int
    sha256: str
    filename: str
    clean_shutdown: bool
    created_at: datetime


class RecordingRunGroupView(ApiModel):
    run_id: str
    bundle_available: bool = True
    created_at: datetime
    clean_shutdown: bool
    voice_recorded: bool
    total_size_bytes: int
    recordings: list[RecordingView]


class DownloadTicketRequest(ApiModel):
    model_config = ConfigDict(extra="forbid")

    resource_type: Literal["recording", "recording_bundle"]
    game_id: int = Field(gt=0)
    recording_id: int | None = Field(default=None, gt=0)
    run_id: str | None = Field(default=None, min_length=1, max_length=64)


class DownloadTicketView(ApiModel):
    url: str
    expires_at: datetime


class RuntimeImageStatusView(ApiModel):
    java_major: int
    image: str
    present: bool


class CachedArtifactView(ApiModel):
    kind: Literal["paper", "fabric", "modrinth"]
    filename: str
    size_bytes: int
    label: str = ""
    version: str | None = None


class RuntimeOverviewView(ApiModel):
    backend: str
    worker_updated_at: datetime | None = None
    container_memory: str
    recording_container_memory: str
    max_container_memory: str
    images: list[RuntimeImageStatusView] = Field(default_factory=list)
    cached_artifacts: list[CachedArtifactView] = Field(default_factory=list)
    cached_total_bytes: int = 0


class PrepareRuntimeRequest(ApiModel):
    model_config = ConfigDict(extra="forbid")

    java_majors: list[int] = Field(default_factory=list)


class PrepareRuntimeAccepted(ApiModel):
    task_id: str
    status: TaskStatus = TaskStatus.PENDING


class ErrorBody(ApiModel):
    error: dict[str, Any]
