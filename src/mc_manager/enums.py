from enum import StrEnum


class ResourceState(StrEnum):
    PREPARING = "preparing"
    READY = "ready"
    FAILED = "failed"


class MapSourceType(StrEnum):
    UPLOADED = "uploaded"
    GENERATED = "generated"


class ServerCore(StrEnum):
    PAPER = "paper"
    FABRIC = "fabric"


class AddonSourceType(StrEnum):
    UPLOADED = "uploaded"
    MODRINTH = "modrinth"


class RecordingKind(StrEnum):
    PLAYER = "player"
    CHUNK = "chunk"


class RecordingFormat(StrEnum):
    FLASHBACK = "flashback"
    REPLAY_MOD = "replay_mod"


class TaskType(StrEnum):
    CREATE_GAME = "create_game"
    DELETE_GAME = "delete_game"
    START = "start"
    STOP = "stop"
    LOAD_BACKUP = "load_backup"
    PREPARE_RUNTIME = "prepare_runtime"


class TaskStatus(StrEnum):
    PENDING = "pending"
    RUNNING = "running"
    SUCCEEDED = "succeeded"
    FAILED = "failed"
    CANCELED = "canceled"


class DesiredState(StrEnum):
    RUNNING = "running"
    STOPPED = "stopped"


class ObservedState(StrEnum):
    PREPARING = "preparing"
    STARTING = "starting"
    READY = "ready"
    STOPPING = "stopping"
    BACKING_UP = "backing_up"
    STOPPED = "stopped"
    FAILED = "failed"
    UNKNOWN = "unknown"


class PortState(StrEnum):
    FREE = "free"
    RESERVED = "reserved"
    ACTIVE = "active"
    RELEASING = "releasing"
