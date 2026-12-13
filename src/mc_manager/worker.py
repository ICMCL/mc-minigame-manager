import fcntl
import json
import logging
import os
import shutil
import socket
import time
import uuid
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, cast

from sqlalchemy import and_, or_, select, update
from sqlalchemy.engine import CursorResult
from sqlalchemy.orm import Session

from mc_manager.config import Settings, get_settings
from mc_manager.db import Database
from mc_manager.enums import (
    AddonSourceType,
    DesiredState,
    ObservedState,
    ResourceState,
    ServerCore,
    TaskStatus,
    TaskType,
)
from mc_manager.errors import ManagerError
from mc_manager.models import (
    AddonRecord,
    GameRecord,
    MapRecord,
    PortLease,
    RunRecord,
    RuntimeKV,
    TaskRecord,
)
from mc_manager.reconcile import Reconciler
from mc_manager.runtime import RuntimeBackend, build_runtime
from mc_manager.runtime.base import RuntimeSpec
from mc_manager.schemas import GameAddonConfig, GameServerSettings
from mc_manager.services.addons import (
    MANAGED_ADDON_BY_KEY,
    AddonSyncService,
    ResolvedAddonJar,
    resolve_effective_memory,
)
from mc_manager.services.artifacts import ArtifactManager, latest_stable_paper_build
from mc_manager.services.backups import BackupService
from mc_manager.services.hooks import run_game_started_hook
from mc_manager.services.modrinth import ModrinthClient
from mc_manager.services.ports import PortService
from mc_manager.services.recordings import (
    RecordingService,
    configure_server_replay,
    disable_server_replay,
)
from mc_manager.services.server_properties import (
    PAPER_PERMISSION_PROPERTIES,
    update_server_operators,
)
from mc_manager.services.server_settings import (
    apply_server_settings,
    configure_voicechat,
    set_connection_throttle,
)
from mc_manager.services.storage import Storage, atomic_write_text

logger = logging.getLogger(__name__)
WORKER_RUNTIME_KV_KEY = "worker_runtime_status"
SETTINGS_MANIFEST_NAME = ".mc-manager-settings.json"


class Worker:
    def __init__(
        self,
        settings: Settings,
        database: Database,
        runtime: RuntimeBackend,
        *,
        worker_id: str | None = None,
    ) -> None:
        self.settings = settings
        self.database = database
        self.runtime = runtime
        self.worker_id = worker_id or f"{socket.gethostname()}-{id(self):x}"
        for path in (
            settings.game_root,
            settings.backup_root,
            settings.artifact_root,
            settings.recording_root,
            settings.worker_staging_root,
        ):
            path.mkdir(parents=True, exist_ok=True)
        self.storage = Storage(settings.storage_root, settings.worker_staging_root)
        self.backups = BackupService(settings, self.storage)
        self.recordings = RecordingService(settings, self.storage)
        self.ports = PortService(settings.port_min, settings.port_max)
        self.artifacts = ArtifactManager(
            settings.artifact_root,
            user_agent=settings.papermc_user_agent,
            allow_unstable=settings.allow_unstable_paper,
            allowed_hosts=settings.allowed_paper_hosts,
            allowed_fabric_hosts=settings.allowed_fabric_hosts,
            max_artifact_bytes=settings.max_artifact_bytes,
        )
        self.modrinth = ModrinthClient(
            settings.artifact_root / "modrinth",
            user_agent=settings.papermc_user_agent,
            allowed_hosts=settings.allowed_modrinth_hosts,
            max_addon_bytes=settings.max_addon_bytes,
        )
        self.addon_sync = AddonSyncService()

    def claim_one(self) -> str | None:
        now = datetime.now(UTC)
        with self.database.session_factory() as session:
            claimable = or_(
                TaskRecord.status == TaskStatus.PENDING,
                and_(TaskRecord.status == TaskStatus.RUNNING, TaskRecord.lease_expires_at < now),
            )
            candidates = session.scalars(
                select(TaskRecord.task_id)
                .where(TaskRecord.next_attempt_at <= now, claimable)
                .order_by(TaskRecord.created_at)
                .limit(10)
            ).all()
            for task_id in candidates:
                result = cast(
                    CursorResult[Any],
                    session.execute(
                        update(TaskRecord)
                        .where(TaskRecord.task_id == task_id, claimable)
                        .values(
                            status=TaskStatus.RUNNING,
                            claimed_by=self.worker_id,
                            lease_expires_at=now
                            + timedelta(seconds=self.settings.task_lease_seconds),
                            attempt_count=TaskRecord.attempt_count + 1,
                        )
                    ),
                )
                if result.rowcount == 1:
                    session.commit()
                    return task_id
                session.rollback()
        return None

    def run_once(self) -> bool:
        task_id = self.claim_one()
        if task_id is None:
            return False
        try:
            with self.database.session_factory() as session:
                task_type = self._get_task(session, task_id).type
            if task_type == TaskType.CREATE_GAME:
                self._process_create_game(task_id)
            elif task_type == TaskType.DELETE_GAME:
                self._process_delete_game(task_id)
            elif task_type == TaskType.START:
                self._process_start(task_id)
            elif task_type == TaskType.STOP:
                self._process_stop(task_id)
            elif task_type == TaskType.LOAD_BACKUP:
                self._process_load(task_id)
            elif task_type == TaskType.PREPARE_RUNTIME:
                self._process_prepare_runtime(task_id)
            else:
                raise RuntimeError(f"Unsupported task type: {task_type}")
        except Exception as error:
            logger.exception("Task %s failed", task_id)
            self._fail(task_id, error)
        return True

    @staticmethod
    def _read_level_name(game_path: Path) -> str:
        props_path = game_path / "server.properties"
        if props_path.is_file():
            for line in props_path.read_text(encoding="utf-8", errors="replace").splitlines():
                if line.lstrip().startswith("#") or "=" not in line:
                    continue
                key, value = line.split("=", 1)
                if key.strip() == "level-name" and value.strip():
                    candidate = value.strip()
                    if (
                        "/" not in candidate
                        and "\\" not in candidate
                        and candidate not in {".", ".."}
                    ):
                        return candidate
        return "world"

    @classmethod
    def _merge_paper_dimensions_for_fabric(cls, game_path: Path) -> None:
        level_name = cls._read_level_name(game_path)
        world_dir = game_path / level_name
        if not world_dir.is_dir():
            return
        for suffix, dim_name in (("_nether", "DIM-1"), ("_the_end", "DIM1")):
            split_root = game_path / f"{level_name}{suffix}"
            source_dim = split_root / dim_name
            target_dim = world_dir / dim_name
            if source_dim.is_dir() and not target_dim.exists():
                shutil.move(str(source_dim), str(target_dim))
                shutil.rmtree(split_root, ignore_errors=True)

    @staticmethod
    def _sync_game_server_settings(
        game_path: Path,
        game: GameRecord,
        *,
        inherited_fallback: dict[str, Any] | None = None,
        force: bool = False,
    ) -> None:
        manifest_path = game_path / SETTINGS_MANIFEST_NAME
        previous_settings: dict[str, Any] | None = None
        if manifest_path.is_file():
            try:
                loaded = json.loads(manifest_path.read_text(encoding="utf-8"))
                if isinstance(loaded, dict) and isinstance(loaded.get("settings"), dict):
                    previous_settings = cast(dict[str, Any], loaded["settings"])
            except (OSError, json.JSONDecodeError):
                previous_settings = None

        current_settings = dict(game.server_settings)
        if not force and previous_settings == current_settings:
            return

        server_settings = GameServerSettings.model_validate(current_settings)
        if game.server_core == ServerCore.PAPER:
            set_connection_throttle(
                game_path / "bukkit.yml", server_settings.connection_throttle or 0
            )
        inherited = previous_settings if previous_settings is not None else inherited_fallback
        apply_server_settings(
            game_path / "server.properties",
            server_settings,
            inherited=inherited,
            forced={
                **PAPER_PERMISSION_PROPERTIES,
                "server-port": "25565",
            },
        )
        atomic_write_text(
            manifest_path,
            json.dumps({"settings": current_settings}, indent=2) + "\n",
            mode=0o640,
        )

    def _process_create_game(self, task_id: str) -> None:
        with self.database.session_factory() as session:
            task = self._get_task(session, task_id)
            game = self._get_game(session, task)
            source = game.map
            task.step = "copying_map"
            task.progress = 0.2
            session.commit()
            source_path = self.storage.resolve(source.relative_path)
            game_path = self.storage.resolve(game.relative_path)
            if not game_path.exists():
                self.storage.copy_tree_atomic(
                    source_path,
                    game_path,
                    prefix=f"create-game-{game.game_id}",
                )
            if game.server_core == ServerCore.FABRIC:
                self._merge_paper_dimensions_for_fabric(game_path)
            self._sync_game_server_settings(
                game_path, game, inherited_fallback=source.server_settings, force=True
            )
            game.content_sha256, _ = self.storage.tree_digest(game_path)
            game.state = ResourceState.READY

            result_payload: dict[str, object] = {
                "game_id": game.game_id,
                "map_id": game.map_id,
            }
            if task.auto_start:
                start_task_id = str(uuid.uuid4())
                run_id = str(uuid.uuid4())
                run = RunRecord(
                    run_id=run_id,
                    game_id=game.game_id,
                    port=0,
                    desired_state=DesiredState.RUNNING,
                    observed_state=ObservedState.PREPARING,
                    container_name=f"mc-{run_id}",
                    generation=1,
                )
                session.add(run)
                session.flush()
                allocated_port = self.ports.reserve(session, run_id, task.requested_port)
                run.port = allocated_port
                lease = session.get(PortLease, allocated_port)
                if lease is None:
                    raise RuntimeError("端口租约未创建")
                run.generation = lease.generation
                game.task_lock_id = start_task_id
                start_task = TaskRecord(
                    task_id=start_task_id,
                    type=TaskType.START,
                    status=TaskStatus.PENDING,
                    map_id=game.map_id,
                    game_id=game.game_id,
                    requested_port=task.requested_port,
                    run_id=run_id,
                )
                session.add(start_task)
                result_payload["start_task_id"] = start_task_id
                result_payload["port"] = allocated_port
            else:
                self._unlock(game, task_id)
            self._succeed(task, result_payload)
            session.commit()

    def _process_delete_game(self, task_id: str) -> None:
        with self.database.session_factory() as session:
            task = self._get_task(session, task_id)
            game = self._get_game(session, task)
            game_id = game.game_id
            task.step = "deleting_game"
            task.progress = 0.3
            session.commit()

            moved: list[tuple[Path, Path]] = []
            for source in (
                self.storage.resolve(game.relative_path),
                self.settings.backup_root / str(game_id),
                self.settings.recording_root / str(game_id),
            ):
                if source.exists():
                    trash = self.storage.temporary_sibling(
                        source, f"delete-game-{game_id}"
                    )
                    os.replace(source, trash)
                    moved.append((source, trash))
            try:
                self._succeed(task, {"game_id": game_id, "deleted": True})
                session.delete(game)
                session.commit()
            except Exception:
                session.rollback()
                for source, trash in reversed(moved):
                    if trash.exists() and not source.exists():
                        os.replace(trash, source)
                raise
            for _, trash in moved:
                shutil.rmtree(trash, ignore_errors=True)

    def _resolve_and_sync_game_addons(
        self,
        session: Session,
        game: GameRecord,
        game_path: Path,
        addon_config: GameAddonConfig,
    ) -> list[str]:
        mc_version = game.map.mc_version
        core = game.server_core
        remote_enabled = self.settings.runtime_backend in {"docker", "podman"}
        desired: list[ResolvedAddonJar] = []

        if remote_enabled:
            managed_keys = list(addon_config.managed_addons)
            if addon_config.recording_enabled and "server-replay" not in managed_keys:
                managed_keys.append("server-replay")
            if addon_config.voice_enabled and "simple-voice-chat" not in managed_keys:
                managed_keys.append("simple-voice-chat")
            for key in managed_keys:
                spec = MANAGED_ADDON_BY_KEY.get(key)
                if spec is None or core not in spec.supported_cores:
                    continue
                extras = spec.extra_fabric if core == ServerCore.FABRIC else spec.extra_paper
                desired.extend(
                    self.modrinth.resolve_project_jars(
                        spec.modrinth_project_id,
                        slug_hint=spec.key,
                        core=core,
                        mc_version=mc_version,
                        extra_project_ids=extras,
                    )
                )

        if addon_config.custom_addon_ids:
            custom_records = list(
                session.scalars(
                    select(AddonRecord).where(
                        AddonRecord.addon_id.in_(addon_config.custom_addon_ids)
                    )
                ).all()
            )
            by_id = {record.addon_id: record for record in custom_records}
            for addon_id in addon_config.custom_addon_ids:
                record = by_id.get(addon_id)
                if record is None or core.value not in record.supported_cores:
                    continue
                if record.source_type == AddonSourceType.UPLOADED and record.sha256:
                    jar_path = self.settings.addon_root / f"{record.sha256}.jar"
                    if not jar_path.is_file():
                        raise RuntimeError(f"Custom addon JAR missing: {record.name}")
                    ids_raw = record.extra_metadata.get("identifiers", [])
                    identifiers = (
                        tuple(str(item) for item in ids_raw)
                        if isinstance(ids_raw, list)
                        else ()
                    )
                    desired.append(
                        ResolvedAddonJar(
                            slug=record.slug,
                            path=jar_path,
                            sha256=record.sha256,
                            identifiers=identifiers,
                            is_dependency=False,
                        )
                    )
                elif (
                    record.source_type == AddonSourceType.MODRINTH
                    and record.modrinth_project_id
                    and remote_enabled
                ):
                    desired.extend(
                        self.modrinth.resolve_project_jars(
                            record.modrinth_project_id,
                            slug_hint=record.slug,
                            core=core,
                            mc_version=mc_version,
                        )
                    )

        return self.addon_sync.sync_game_addons(game_path, core, desired)

    def _process_start(self, task_id: str) -> None:
        with self.database.session_factory() as session:
            task = self._get_task(session, task_id)
            run = self._get_run(session, task)
            game = self._get_game(session, task)
            if run.desired_state == DesiredState.STOPPED:
                self.ports.release(session, run.run_id, run.generation)
                run.observed_state = ObservedState.STOPPED
                run.stopped_at = datetime.now(UTC)
                task.status = TaskStatus.CANCELED
                task.step = "canceled_before_runtime_start"
                task.finished_at = datetime.now(UTC)
                task.progress = 1.0
                self._unlock(game, task_id)
                session.commit()
                return

            task.step = "preparing_runtime"
            task.progress = 0.25
            run.observed_state = ObservedState.STARTING
            session.commit()
            game_path = self.storage.resolve(game.relative_path)
            self.storage.assert_safe_tree(game_path)
            self._sync_game_server_settings(game_path, game)
            self.artifacts.accept_eula(game_path)
            update_server_operators(
                game_path / "ops.json",
                self.settings.default_operators,
            )
            addon_config = GameAddonConfig.model_validate(game.addon_config)
            source = game.map

            task.step = "syncing_addons"
            task.progress = 0.4
            session.commit()
            self._resolve_and_sync_game_addons(session, game, game_path, addon_config)

            if addon_config.voice_enabled:
                configure_voicechat(
                    game_path,
                    game.server_core,
                    local_port=run.port,
                    public_address=self.settings.public_game_address(run.port),
                    broadcast_range=addon_config.voice_broadcast_range,
                )

            recordings_dir: Path | None = None
            if game.server_core == ServerCore.FABRIC:
                if addon_config.recording_enabled:
                    recordings_dir = self.recordings.prepare_run_directory(
                        game.game_id, run.run_id
                    )
                    configure_server_replay(
                        game_path,
                        game_name=game.name,
                        voice_enabled=addon_config.voice_enabled,
                        recording_chunks=addon_config.recording_chunks,
                    )
                else:
                    disable_server_replay(game_path)

            server_artifact: Path | None = None
            if self.settings.runtime_backend in {"docker", "podman"}:
                if game.server_core == ServerCore.FABRIC:
                    server_artifact = self.artifacts.ensure_fabric(source.mc_version)
                elif source.paper_url and source.paper_sha256:
                    server_artifact = self.artifacts.ensure_paper(
                        source.paper_url, source.paper_sha256
                    )
                else:
                    build = source.paper_build
                    if not build or build == "auto":
                        build = latest_stable_paper_build(
                            source.mc_version,
                            user_agent=self.settings.papermc_user_agent,
                            allow_unstable=self.settings.allow_unstable_paper,
                        )
                    resolved = self.artifacts.resolve_paper(source.mc_version, build)
                    server_artifact = self.artifacts.ensure_paper(
                        resolved.url, resolved.sha256
                    )

            image = self.settings.java_images.get(source.java_major)
            if image is None:
                raise RuntimeError(f"No Java image configured for Java {source.java_major}")
            container_memory, jvm_heap = resolve_effective_memory(
                addon_config,
                default_memory=self.settings.container_memory,
                recording_memory=self.settings.recording_container_memory,
                max_container_memory=self.settings.max_container_memory,
            )
            runtime_spec = RuntimeSpec(
                run_id=run.run_id,
                container_name=run.container_name,
                game_path=game_path,
                port=run.port,
                image=image,
                java_memory=container_memory,
                paper_jar=server_artifact if game.server_core == ServerCore.PAPER else None,
                server_jar=server_artifact,
                server_core=game.server_core,
                jvm_heap=jvm_heap,
                enable_voice_udp=addon_config.voice_enabled,
                recordings_path=recordings_dir,
            )

        container_id = self.runtime.start(runtime_spec)
        with self.database.session_factory.begin() as session:
            task = self._get_task(session, task_id)
            run = self._get_run(session, task)
            task.step = (
                "waiting_for_fabric"
                if runtime_spec.server_core == ServerCore.FABRIC
                else "waiting_for_paper"
            )
            task.progress = 0.65
            run.container_id = container_id

        if not self.runtime.wait_ready(
            runtime_spec.run_id,
            runtime_spec.port,
            self.settings.start_timeout_seconds,
        ):
            raise RuntimeError("Minecraft server did not become ready before timeout")

        with self.database.session_factory.begin() as session:
            task = self._get_task(session, task_id)
            run = self._get_run(session, task)
            game = self._get_game(session, task)
            self.ports.activate(session, run.run_id, run.generation)
            run.observed_state = ObservedState.READY
            run.ready_at = datetime.now(UTC)
            game.last_played_at = datetime.now(UTC)
            self._unlock(game, task_id)
            self._succeed(
                task,
                {"game_id": game.game_id, "port": run.port},
            )
            game_name = game.name
            port = run.port
            mc_version = game.map.mc_version

        run_game_started_hook(
            self.settings, game_name=game_name, port=port, mc_version=mc_version
        )

    def _process_stop(self, task_id: str) -> None:
        with self.database.session_factory.begin() as session:
            task = self._get_task(session, task_id)
            run = self._get_run(session, task)
            run.desired_state = DesiredState.STOPPED
            run.observed_state = ObservedState.STOPPING
            task.step = "stopping_server"
            task.progress = 0.2

        clean = self.runtime.stop(run.run_id, timeout_seconds=120)
        with self.database.session_factory() as session:
            task = self._get_task(session, task_id)
            run = self._get_run(session, task)
            game = self._get_game(session, task)
            addon_config = GameAddonConfig.model_validate(game.addon_config)

            task.step = "indexing_recordings"
            task.progress = 0.45
            session.commit()
            indexed = self.recordings.finalize_run(
                session,
                game,
                run,
                clean_shutdown=clean,
                voice_recorded=addon_config.voice_enabled,
            )

            backup = None
            if task.backup_requested:
                run.observed_state = ObservedState.BACKING_UP
                task.step = "backing_up"
                task.progress = 0.7
                session.commit()
                backup = self.backups.create(
                    session,
                    game,
                    reason="normal_stop" if clean else "crash_snapshot",
                    clean_shutdown=clean,
                )
            self.ports.release(session, run.run_id, run.generation)
            run.observed_state = ObservedState.STOPPED
            run.stopped_at = datetime.now(UTC)
            self._unlock(game, task_id)
            stop_result: dict[str, object] = {
                "game_id": game.game_id,
                "backup_id": backup.backup_id if backup is not None else None,
                "clean_shutdown": clean,
            }
            if indexed or addon_config.recording_enabled:
                stop_result["recording_count"] = len(indexed)
            self._succeed(task, stop_result)
            session.commit()
        if backup is not None:
            self.collect_backup_garbage()

    def _process_prepare_runtime(self, task_id: str) -> None:
        with self.database.session_factory() as session:
            task = self._get_task(session, task_id)
            raw_majors = (task.result or {}).get("java_majors", [])
            majors = [int(item) for item in raw_majors] if isinstance(raw_majors, list) else []
            if not majors:
                majors = sorted(self.settings.java_images)
            task.step = "pulling_images"
            task.progress = 0.1
            session.commit()

        pulled: list[str] = []
        total = max(1, len(majors))
        for index, major in enumerate(majors, start=1):
            image = self.settings.java_images.get(major)
            if image is None:
                continue
            if not self.runtime.image_exists(image):
                self.runtime.pull_image(image)
                pulled.append(image)
            with self.database.session_factory.begin() as session:
                task = self._get_task(session, task_id)
                task.progress = min(0.95, index / total)

        self.publish_runtime_snapshot()
        with self.database.session_factory.begin() as session:
            task = self._get_task(session, task_id)
            self._succeed(task, {"java_majors": majors, "pulled": pulled})

    def publish_runtime_snapshot(self) -> None:
        images = []
        for major, image in sorted(self.settings.java_images.items()):
            try:
                present = self.runtime.image_exists(image)
            except Exception:
                present = False
            images.append({"java_major": major, "image": image, "present": present})
        with self.database.session_factory() as session:
            paper_rows = session.execute(
                select(MapRecord.paper_sha256, MapRecord.mc_version, MapRecord.paper_build).where(
                    MapRecord.paper_sha256.is_not(None)
                )
            ).all()
        paper_by_sha = {
            str(sha).lower(): (str(mc_ver), str(build))
            for sha, mc_ver, build in paper_rows
            if sha
        }
        raw_artifacts = self.artifacts.list_cached_artifacts(paper_info_by_sha=paper_by_sha)
        artifacts = [
            {
                "kind": kind,
                "filename": filename,
                "size_bytes": size,
                "label": label,
                "version": version,
            }
            for kind, filename, size, label, version in raw_artifacts
        ]
        now = datetime.now(UTC)
        payload: dict[str, Any] = {
            "backend": self.settings.runtime_backend,
            "updated_at": now.isoformat(),
            "images": images,
            "cached_artifacts": artifacts,
            "cached_total_bytes": sum(size for _, _, size, _, _ in raw_artifacts),
        }
        with self.database.session_factory.begin() as session:
            entry = session.get(RuntimeKV, WORKER_RUNTIME_KV_KEY)
            if entry is None:
                session.add(RuntimeKV(key=WORKER_RUNTIME_KV_KEY, value=payload, updated_at=now))
            else:
                entry.value = payload
                entry.updated_at = now

    def _process_load(self, task_id: str) -> None:
        with self.database.session_factory() as session:
            task = self._get_task(session, task_id)
            game = self._get_game(session, task)
            run = session.get(RunRecord, task.run_id) if task.run_id else None
            if run is not None and run.observed_state in {
                ObservedState.PREPARING,
                ObservedState.STARTING,
                ObservedState.READY,
                ObservedState.STOPPING,
                ObservedState.BACKING_UP,
                ObservedState.UNKNOWN,
            }:
                task.step = "stopping_for_restore"
                task.progress = 0.15
                run.observed_state = ObservedState.STOPPING
                session.commit()
                clean = self.runtime.stop(run.run_id, timeout_seconds=120)
                addon_config = GameAddonConfig.model_validate(game.addon_config)
                self.recordings.finalize_run(
                    session,
                    game,
                    run,
                    clean_shutdown=clean,
                    voice_recorded=addon_config.voice_enabled,
                )
                run.observed_state = ObservedState.STOPPED
                run.stopped_at = datetime.now(UTC)
                self.ports.release(session, run.run_id, run.generation)
                session.commit()
            else:
                clean = True

            task.step = "protecting_current_state"
            task.progress = 0.4
            session.commit()
            protection = self.backups.create(
                session,
                game,
                reason="before_restore",
                clean_shutdown=clean,
                pinned_backup_id=task.backup_id,
                rotate_after=False,
            )
            session.commit()
            task.step = "restoring_backup"
            task.progress = 0.7
            session.commit()
            if task.backup_id is None:
                raise RuntimeError("Load task has no backup ID")
            restored = self.backups.restore(session, game, task.backup_id)
            self.backups.rotate(session, game.game_id)
            self._unlock(game, task_id)
            self._succeed(
                task,
                {
                    "game_id": game.game_id,
                    "restored_backup_id": restored.backup_id,
                    "protection_backup_id": protection.backup_id,
                },
            )
            session.commit()
        self.collect_backup_garbage()

    def _fail(self, task_id: str, error: Exception) -> None:
        public_code, public_message = self._public_error(error)
        with self.database.session_factory() as session:
            task = session.get(TaskRecord, task_id)
            if task is None or task.status in {TaskStatus.SUCCEEDED, TaskStatus.CANCELED}:
                return
            if task.run_id:
                run = session.get(RunRecord, task.run_id)
                if run is not None:
                    runtime_exists = True
                    if task.type == TaskType.START:
                        try:
                            self.runtime.stop(run.run_id, timeout_seconds=10)
                            runtime_exists = self.runtime.exists(run.run_id)
                        except Exception:
                            logger.exception("Failed to clean runtime after start failure")
                    else:
                        try:
                            runtime_exists = self.runtime.exists(run.run_id)
                        except Exception:
                            logger.exception("Failed to inspect runtime after task failure")
                    if runtime_exists:
                        run.observed_state = ObservedState.UNKNOWN
                    else:
                        self.ports.release(session, run.run_id, run.generation)
                        run.observed_state = (
                            ObservedState.FAILED
                            if task.type == TaskType.START
                            else ObservedState.STOPPED
                        )
                        run.stopped_at = datetime.now(UTC)
                    run.last_error = public_message
            if task.game_id:
                game = session.get(GameRecord, task.game_id)
                if game is not None:
                    if task.type == TaskType.CREATE_GAME:
                        game.state = ResourceState.FAILED
                    self._unlock(game, task_id)
            task.status = TaskStatus.FAILED
            task.error_code = public_code
            task.error_message = public_message
            task.step = "failed"
            task.progress = 1.0
            task.finished_at = datetime.now(UTC)
            session.commit()

    @staticmethod
    def _public_error(error: Exception) -> tuple[str, str]:
        if isinstance(error, ManagerError):
            return error.code, error.message
        if isinstance(error, OSError):
            return "storage_error", "存储操作失败, 请查看服务日志"
        return "task_failed", "任务执行失败, 请查看服务日志"

    def collect_backup_garbage(self) -> None:
        with self.database.session_factory.begin() as session:
            self.backups.collect_garbage(session)

    def collect_recording_garbage(self) -> None:
        with self.database.session_factory.begin() as session:
            self.recordings.collect_garbage(session)

    @staticmethod
    def _get_task(session: Session, task_id: str) -> TaskRecord:
        task = session.get(TaskRecord, task_id)
        if task is None:
            raise RuntimeError(f"Task {task_id} does not exist")
        return task

    @staticmethod
    def _get_run(session: Session, task: TaskRecord) -> RunRecord:
        if task.run_id is None:
            raise RuntimeError("Task has no run")
        run = session.get(RunRecord, task.run_id)
        if run is None:
            raise RuntimeError("Run does not exist")
        return run

    @staticmethod
    def _get_game(session: Session, task: TaskRecord) -> GameRecord:
        if task.game_id is None:
            raise RuntimeError("Task has no game")
        game = session.get(GameRecord, task.game_id)
        if game is None:
            raise RuntimeError("Game does not exist")
        if game.task_lock_id != task.task_id:
            raise RuntimeError("Task no longer owns the game lock")
        return game

    @staticmethod
    def _unlock(game: GameRecord, task_id: str) -> None:
        if game.task_lock_id == task_id:
            game.task_lock_id = None

    @staticmethod
    def _succeed(task: TaskRecord, result: dict[str, object]) -> None:
        task.status = TaskStatus.SUCCEEDED
        task.step = "completed"
        task.progress = 1.0
        task.result = result
        task.finished_at = datetime.now(UTC)
        task.claimed_by = None
        task.lease_expires_at = None


def main() -> None:
    settings = get_settings()
    logging.basicConfig(
        level=settings.log_level.upper(),
        format="%(asctime)s %(levelname)s %(name)s %(message)s",
    )
    database = Database(settings)
    database.initialize()
    runtime_directory = Path(os.environ.get("XDG_RUNTIME_DIR", "/tmp"))
    runtime_directory.mkdir(parents=True, exist_ok=True)
    lock_file = (runtime_directory / "mc-manager-worker.lock").open("w", encoding="utf-8")
    try:
        fcntl.flock(lock_file, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        logger.error("Another mc-manager Worker is already running")
        return
    runtime = build_runtime(settings)
    Reconciler(settings, database, runtime).run()
    worker = Worker(settings, database, runtime)
    worker.publish_runtime_snapshot()
    logger.info("Worker %s started", worker.worker_id)
    last_gc = 0.0
    try:
        while True:
            if not worker.run_once():
                now = time.monotonic()
                if now - last_gc >= 60:
                    worker.collect_backup_garbage()
                    worker.collect_recording_garbage()
                    worker.publish_runtime_snapshot()
                    last_gc = now
                time.sleep(settings.worker_poll_seconds)
    except KeyboardInterrupt:
        logger.info("Worker stopped")


if __name__ == "__main__":
    main()
