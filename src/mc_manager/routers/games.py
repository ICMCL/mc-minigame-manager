from __future__ import annotations

from typing import Annotated

from fastapi import APIRouter, Body, Query, Response, status
from sqlalchemy import func, select
from sqlalchemy.orm import Session, selectinload

from mc_manager.config import Settings
from mc_manager.enums import ResourceState
from mc_manager.errors import ConflictError, NotFoundError
from mc_manager.models import (
    BackupRecord,
    GameRecord,
    PortLease,
    RecordingRecord,
    RunRecord,
    TaskRecord,
)
from mc_manager.routers.deps import CtxDependency, IdempotencyKey, SessionDependency
from mc_manager.schemas import (
    BackupView,
    CreateGameAccepted,
    CreateGameRequest,
    DeleteGameAccepted,
    GameAddonConfig,
    GameLogsView,
    GameServerSettings,
    GameView,
    LoadAccepted,
    LoadRequest,
    PortView,
    RunningGameView,
    StartAccepted,
    StartRequest,
    StatusView,
    StopAccepted,
    StopRequest,
    TaskView,
    UpdateGameRequest,
)
from mc_manager.services.addons import validate_game_addon_config
from mc_manager.services.game_logs import read_game_logs
from mc_manager.services.tasks import LIVE_STATES

router = APIRouter()


def _game_view(
    game: GameRecord,
    run: RunRecord | None,
    settings: Settings,
    *,
    recording_count: int = 0,
) -> GameView:
    runtime_state = run.observed_state if run is not None else None
    port = run.port if run is not None and run.observed_state in LIVE_STATES else None
    public_address = settings.public_game_address(port) if port is not None else None
    return GameView(
        game_id=game.game_id,
        map_id=game.map_id,
        map_name=game.map.name,
        mc_version=game.map.mc_version,
        paper_build=game.map.paper_build,
        java_major=game.map.java_major,
        server_core=game.server_core,
        state=game.state,
        name=game.name,
        created_at=game.created_at,
        last_played_at=game.last_played_at,
        runtime_state=runtime_state,
        port=port,
        public_address=public_address,
        backups=[BackupView.model_validate(backup) for backup in game.retained_backups],
        recording_count=recording_count,
        server_settings=GameServerSettings.model_validate(game.server_settings),
        addon_config=GameAddonConfig.model_validate(game.addon_config),
    )


def _load_game_view(session: Session, game: GameRecord, settings: Settings) -> GameView:
    run = session.scalar(
        select(RunRecord)
        .where(RunRecord.game_id == game.game_id)
        .order_by(RunRecord.created_at.desc(), RunRecord.run_id.desc())
    )
    rec_count = int(
        session.scalar(
            select(func.count(RecordingRecord.recording_id)).where(
                RecordingRecord.game_id == game.game_id,
                RecordingRecord.retained.is_(True),
            )
        )
        or 0
    )
    return _game_view(game, run, settings, recording_count=rec_count)


@router.get("/api/games", response_model=list[GameView])
def list_games(ctx: CtxDependency, session: SessionDependency) -> list[GameView]:
    latest_run_id = (
        select(RunRecord.run_id)
        .where(RunRecord.game_id == GameRecord.game_id)
        .order_by(RunRecord.created_at.desc(), RunRecord.run_id.desc())
        .limit(1)
        .correlate(GameRecord)
        .scalar_subquery()
    )
    recording_count_sq = (
        select(func.count(RecordingRecord.recording_id))
        .where(
            RecordingRecord.game_id == GameRecord.game_id,
            RecordingRecord.retained.is_(True),
        )
        .correlate(GameRecord)
        .scalar_subquery()
    )
    rows = (
        session.execute(
            select(GameRecord, RunRecord, recording_count_sq)
            .outerjoin(RunRecord, RunRecord.run_id == latest_run_id)
            .options(selectinload(GameRecord.backups))
            .order_by(GameRecord.game_id)
        )
        .unique()
        .all()
    )
    return [
        _game_view(game, run, ctx.settings, recording_count=int(rec_count or 0))
        for game, run, rec_count in rows
    ]


@router.post(
    "/api/games",
    response_model=CreateGameAccepted,
    status_code=status.HTTP_202_ACCEPTED,
)
def create_game(
    request: Annotated[CreateGameRequest, Body()],
    ctx: CtxDependency,
    session: SessionDependency,
    idempotency_key: IdempotencyKey = None,
) -> CreateGameAccepted:
    task, game = ctx.tasks.create_game(
        session,
        map_id=request.map_id,
        name=request.name,
        server_core=request.server_core,
        server_settings=(
            request.server_settings.model_dump(mode="json", exclude_none=True)
            if request.server_settings is not None
            else None
        ),
        addon_config=request.addon_config,
        auto_start=request.auto_start,
        port=request.port,
        idempotency_key=idempotency_key,
    )
    return CreateGameAccepted(
        task_id=task.task_id, game_id=game.game_id, map_id=game.map_id, status=task.status
    )


@router.get("/api/games/{game_id}", response_model=GameView)
def get_game(game_id: int, ctx: CtxDependency, session: SessionDependency) -> GameView:
    game = session.scalar(
        select(GameRecord)
        .options(selectinload(GameRecord.backups))
        .where(GameRecord.game_id == game_id)
    )
    if game is None:
        raise NotFoundError("game_not_found", "游戏不存在")
    return _load_game_view(session, game, ctx.settings)


@router.patch("/api/games/{game_id}", response_model=GameView)
def update_game(
    game_id: int,
    request: Annotated[UpdateGameRequest, Body()],
    ctx: CtxDependency,
    session: SessionDependency,
) -> GameView:
    game = session.scalar(
        select(GameRecord)
        .options(selectinload(GameRecord.backups))
        .where(GameRecord.game_id == game_id)
    )
    if game is None:
        raise NotFoundError("game_not_found", "游戏不存在")
    if game.state != ResourceState.READY:
        raise ConflictError("game_not_ready", "只有可用游戏可以编辑配置")
    if game.task_lock_id is not None:
        raise ConflictError("game_busy", "游戏正在执行其他任务, 请稍后再编辑")
    live = session.scalar(
        select(RunRecord.run_id).where(
            RunRecord.game_id == game_id,
            RunRecord.observed_state.in_(LIVE_STATES),
        )
    )
    if live is not None:
        raise ConflictError("game_running", "运行中的游戏不能修改配置, 请先停止游戏")

    if request.name is not None:
        game.name = request.name.strip()
    if request.addon_config is not None:
        validate_game_addon_config(
            game.server_core,
            game.map.mc_version,
            request.addon_config,
            max_container_memory=ctx.settings.max_container_memory,
        )
        ctx.tasks.validate_custom_addons(
            session, game.server_core, request.addon_config.custom_addon_ids
        )
        game.addon_config = request.addon_config.model_dump(mode="json")
    if request.server_settings is not None:
        game.server_settings = request.server_settings.model_dump(mode="json", exclude_none=True)
    session.commit()
    return _load_game_view(session, game, ctx.settings)


@router.get("/api/games/{game_id}/logs", response_model=GameLogsView)
def get_game_logs(
    game_id: int,
    ctx: CtxDependency,
    session: SessionDependency,
    response: Response,
    tail: Annotated[int, Query(ge=1, le=1000)] = 500,
) -> GameLogsView:
    game = session.get(GameRecord, game_id)
    if game is None:
        raise NotFoundError("game_not_found", "游戏不存在")
    snapshot = read_game_logs(ctx.storage.root, game.relative_path, tail)
    response.headers["Cache-Control"] = "no-store"
    return GameLogsView(
        game_id=game_id,
        lines=snapshot.lines,
        available=snapshot.available,
        truncated=snapshot.truncated,
    )


@router.delete(
    "/api/games/{game_id}",
    response_model=DeleteGameAccepted,
    status_code=status.HTTP_202_ACCEPTED,
)
def delete_game(
    game_id: int,
    ctx: CtxDependency,
    session: SessionDependency,
    idempotency_key: IdempotencyKey = None,
) -> DeleteGameAccepted:
    task = ctx.tasks.create_delete_game(session, game_id=game_id, idempotency_key=idempotency_key)
    return DeleteGameAccepted(task_id=task.task_id, game_id=game_id, status=task.status)


@router.post("/api/start", response_model=StartAccepted, status_code=status.HTTP_202_ACCEPTED)
def start_game(
    request: Annotated[StartRequest, Body()],
    ctx: CtxDependency,
    session: SessionDependency,
    idempotency_key: IdempotencyKey = None,
) -> StartAccepted:
    task, run = ctx.tasks.create_start(
        session, game_id=request.game_id, port=request.port, idempotency_key=idempotency_key
    )
    return StartAccepted(
        task_id=task.task_id, game_id=run.game_id, port=run.port, status=task.status
    )


@router.post("/api/stop", response_model=StopAccepted, status_code=status.HTTP_202_ACCEPTED)
def stop_game(
    request: Annotated[StopRequest, Body()],
    ctx: CtxDependency,
    session: SessionDependency,
    idempotency_key: IdempotencyKey = None,
) -> StopAccepted:
    task, run = ctx.tasks.create_stop(
        session, game_id=request.game_id, backup=request.backup, idempotency_key=idempotency_key
    )
    return StopAccepted(task_id=task.task_id, game_id=run.game_id, status=task.status)


@router.get("/api/games/{game_id}/backups", response_model=list[BackupView])
def list_backups(game_id: int, session: SessionDependency) -> list[BackupRecord]:
    if session.get(GameRecord, game_id) is None:
        raise NotFoundError("game_not_found", "游戏不存在")
    return list(
        session.scalars(
            select(BackupRecord)
            .where(BackupRecord.game_id == game_id, BackupRecord.retained.is_(True))
            .order_by(BackupRecord.created_at.desc())
        ).all()
    )


@router.post("/api/load", response_model=LoadAccepted, status_code=status.HTTP_202_ACCEPTED)
def load_backup(
    request: Annotated[LoadRequest, Body()],
    ctx: CtxDependency,
    session: SessionDependency,
    idempotency_key: IdempotencyKey = None,
) -> LoadAccepted:
    task = ctx.tasks.create_load(
        session,
        game_id=request.game_id,
        backup_id=request.backup_id,
        idempotency_key=idempotency_key,
    )
    return LoadAccepted(
        task_id=task.task_id,
        game_id=request.game_id,
        backup_id=request.backup_id,
        status=task.status,
    )


@router.delete("/api/games/{game_id}/backups/{backup_id}", status_code=204)
def delete_backup(game_id: int, backup_id: str, session: SessionDependency) -> Response:
    game = session.get(GameRecord, game_id)
    if game is None:
        raise NotFoundError("game_not_found", "游戏不存在")
    if game.task_lock_id is not None:
        raise ConflictError("game_busy", "游戏正在执行其他任务")
    backup = session.scalar(
        select(BackupRecord).where(
            BackupRecord.game_id == game_id,
            BackupRecord.backup_id == backup_id,
            BackupRecord.retained.is_(True),
        )
    )
    if backup is None:
        raise NotFoundError("backup_not_found", "备份不存在")
    backup.retained = False
    session.commit()
    return Response(status_code=204)


@router.get("/api/tasks/{task_id}", response_model=TaskView)
def get_task(task_id: str, session: SessionDependency) -> TaskRecord:
    task = session.get(TaskRecord, task_id)
    if task is None:
        raise NotFoundError("task_not_found", "任务不存在")
    return task


@router.get("/api/status", response_model=StatusView)
def get_status(ctx: CtxDependency, session: SessionDependency) -> StatusView:
    runs = list(
        session.scalars(
            select(RunRecord)
            .where(RunRecord.observed_state.in_(LIVE_STATES))
            .order_by(RunRecord.created_at.desc())
        ).all()
    )
    recent_tasks = list(
        session.scalars(select(TaskRecord).order_by(TaskRecord.created_at.desc()).limit(100)).all()
    )
    lease_rows = session.execute(
        select(PortLease, RunRecord.game_id)
        .outerjoin(RunRecord, PortLease.run_id == RunRecord.run_id)
        .where(
            PortLease.port >= ctx.settings.port_min,
            PortLease.port <= ctx.settings.port_max,
        )
        .order_by(PortLease.port)
    ).all()
    running_views: list[RunningGameView] = []
    for run in runs:
        addon_cfg = GameAddonConfig.model_validate(run.game.addon_config)
        running_views.append(
            RunningGameView(
                game_id=run.game_id,
                game_name=run.game.name,
                mc_version=run.game.map.mc_version,
                server_core=run.game.server_core,
                voice_enabled=addon_cfg.voice_enabled,
                recording_enabled=addon_cfg.recording_enabled,
                last_played_at=run.game.last_played_at,
                observed_state=run.observed_state,
                port=run.port,
                public_address=ctx.settings.public_game_address(run.port),
                last_error=run.last_error,
            )
        )
    return StatusView(
        running_games=running_views,
        tasks=[TaskView.model_validate(task) for task in recent_tasks],
        ports=[
            PortView(port=lease.port, state=lease.state, game_id=game_id)
            for lease, game_id in lease_rows
        ],
    )
