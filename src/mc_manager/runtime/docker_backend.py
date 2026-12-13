import os
import socket
import time
from contextlib import suppress
from typing import Any

import docker
from docker.errors import ImageNotFound, NotFound

from mc_manager.runtime.base import RuntimeBackend, RuntimeSpec, build_java_command
from mc_manager.services.addons import compute_jvm_heap_mb


class DockerRuntime(RuntimeBackend):
    def __init__(self, base_url: str, *, cpus: float = 2.0) -> None:
        self.client = docker.DockerClient(base_url=base_url)
        self.cpus = cpus

    def _find(self, run_id: str) -> Any | None:
        containers = self.client.containers.list(
            all=True,
            filters={
                "label": [
                    "managed-by=mc-minigame-manager",
                    f"mc-manager.run-id={run_id}",
                ]
            },
        )
        return containers[0] if containers else None

    def start(self, spec: RuntimeSpec) -> str:
        server_jar = spec.resolved_server_jar
        if server_jar is None:
            raise ValueError("Docker runtime requires a server JAR")
        existing = self._find(spec.run_id)
        if existing is not None:
            existing.reload()
            if existing.status != "running":
                existing.start()
            return str(existing.id)

        if not self.image_exists(spec.image):
            self.pull_image(spec.image)

        memory_bytes = self._parse_memory(spec.java_memory)
        jar_target, java_args = build_java_command(
            spec, default_heap_mb=compute_jvm_heap_mb(spec.java_memory)
        )
        ports: dict[str, tuple[str, int]] = {"25565/tcp": ("127.0.0.1", spec.port)}
        if spec.enable_voice_udp:
            ports["25565/udp"] = ("127.0.0.1", spec.port)
        volumes: dict[str, dict[str, str]] = {
            str(spec.game_path): {"bind": "/data", "mode": "rw"},
            str(server_jar): {"bind": jar_target, "mode": "ro"},
        }
        if spec.recordings_path is not None:
            volumes[str(spec.recordings_path)] = {"bind": "/recordings", "mode": "rw"}

        cpu_period = 100_000
        cpu_quota = int(cpu_period * self.cpus)
        run_container: Any = self.client.containers.run
        container = run_container(
            spec.image,
            java_args,
            name=spec.container_name,
            detach=True,
            user=f"{os.getuid()}:{os.getgid()}",
            working_dir="/data",
            ports=ports,
            volumes=volumes,
            labels={
                "managed-by": "mc-minigame-manager",
                "mc-manager.run-id": spec.run_id,
            },
            network_disabled=False,
            read_only=True,
            tmpfs={"/tmp": "rw,exec,nosuid,nodev,size=256m"},
            cap_drop=["ALL"],
            security_opt=["no-new-privileges:true"],
            mem_limit=memory_bytes,
            memswap_limit=memory_bytes,
            pids_limit=512,
            cpu_period=cpu_period,
            cpu_quota=cpu_quota,
            restart_policy={"Name": "no"},
        )
        return str(container.id)

    def image_exists(self, image: str) -> bool:
        try:
            self.client.images.get(image)
            return True
        except ImageNotFound:
            return False

    def pull_image(self, image: str) -> None:
        self.client.images.pull(image)

    def wait_ready(self, run_id: str, port: int, timeout_seconds: int) -> bool:
        deadline = time.monotonic() + timeout_seconds
        while time.monotonic() < deadline:
            container = self._find(run_id)
            if container is None:
                return False
            container.reload()
            if container.status not in {"created", "running"}:
                return False
            try:
                logs = container.logs(tail=200).decode("utf-8", errors="replace")
                log_ready = "Done (" in logs
                with socket.create_connection(("127.0.0.1", port), timeout=1):
                    if log_ready:
                        return True
            except OSError:
                pass
            time.sleep(1)
        return False

    def stop(self, run_id: str, timeout_seconds: int = 120) -> bool:
        container = self._find(run_id)
        if container is None:
            return True
        container.reload()
        if container.status == "exited":
            state = container.attrs.get("State", {})
            graceful = int(state.get("ExitCode", 1)) in {0, 128 + 15} and not state.get(
                "OOMKilled", False
            )
            with suppress(NotFound):
                container.remove(force=True)
            return graceful

        try:
            container.kill(signal="SIGTERM")
        except NotFound:
            return True
        deadline = time.monotonic() + timeout_seconds
        while time.monotonic() < deadline:
            try:
                container.reload()
            except NotFound:
                return True
            if container.status == "exited":
                state = container.attrs.get("State", {})
                graceful = int(state.get("ExitCode", 1)) in {0, 128 + 15} and not state.get(
                    "OOMKilled", False
                )
                with suppress(NotFound):
                    container.remove()
                return graceful
            time.sleep(0.25)

        with suppress(NotFound):
            container.kill(signal="SIGKILL")
        with suppress(NotFound):
            container.wait(timeout=10)
        with suppress(NotFound):
            container.remove(force=True)
        return False

    def exists(self, run_id: str) -> bool:
        container = self._find(run_id)
        if container is None:
            return False
        container.reload()
        return container.status in {"created", "running", "restarting"}

    def managed_run_ids(self) -> set[str]:
        containers = self.client.containers.list(
            all=True, filters={"label": "managed-by=mc-minigame-manager"}
        )
        result: set[str] = set()
        for container in containers:
            labels = container.labels or {}
            run_id = labels.get("mc-manager.run-id") or labels.get("mc-manager.instance-id")
            if run_id:
                result.add(str(run_id))
        return result

    @staticmethod
    def _parse_memory(value: str) -> int:
        suffixes = {"k": 1024, "m": 1024**2, "g": 1024**3}
        normalized = value.strip().lower()
        if normalized[-1:] in suffixes:
            return int(float(normalized[:-1]) * suffixes[normalized[-1]])
        return int(normalized)
