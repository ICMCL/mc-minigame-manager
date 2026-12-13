from abc import ABC, abstractmethod
from dataclasses import dataclass
from pathlib import Path

from mc_manager.enums import ServerCore


@dataclass(frozen=True, slots=True)
class RuntimeSpec:
    run_id: str
    container_name: str
    game_path: Path
    port: int
    image: str
    java_memory: str
    paper_jar: Path | None = None
    server_jar: Path | None = None
    server_core: ServerCore = ServerCore.PAPER
    jvm_heap: str | None = None
    enable_voice_udp: bool = False
    recordings_path: Path | None = None

    @property
    def resolved_server_jar(self) -> Path | None:
        return self.server_jar or self.paper_jar


def build_java_command(spec: RuntimeSpec, *, default_heap_mb: int) -> tuple[str, list[str]]:
    xmx = spec.jvm_heap or f"{default_heap_mb}m"
    xms_mb = min(1024, default_heap_mb)
    jar_target = (
        "/opt/server/fabric-server-launch.jar"
        if spec.server_core == ServerCore.FABRIC
        else "/opt/paper/paper.jar"
    )
    args = [
        "java",
        "-Duser.timezone=Asia/Shanghai",
        "-Duser.home=/tmp",
        f"-Xms{xms_mb}m",
        f"-Xmx{xmx}",
        "-XX:+UseG1GC",
        "-jar",
        jar_target,
    ]
    args.extend(
        ["nogui"] if spec.server_core == ServerCore.FABRIC else ["--port", "25565", "--nogui"]
    )
    return jar_target, args


class RuntimeBackend(ABC):
    @abstractmethod
    def start(self, spec: RuntimeSpec) -> str:
        """Start an instance idempotently and return its runtime/container ID."""

    @abstractmethod
    def wait_ready(self, run_id: str, port: int, timeout_seconds: int) -> bool:
        """Wait until the Minecraft server is ready to accept players."""

    @abstractmethod
    def stop(self, run_id: str, timeout_seconds: int = 120) -> bool:
        """Stop and remove an instance. Return whether shutdown was graceful."""

    @abstractmethod
    def exists(self, run_id: str) -> bool:
        """Return whether the managed runtime exists."""

    @abstractmethod
    def managed_run_ids(self) -> set[str]:
        """List run IDs owned by this manager."""

    def image_exists(self, image: str) -> bool:
        del image
        return False

    def pull_image(self, image: str) -> None:
        del image
