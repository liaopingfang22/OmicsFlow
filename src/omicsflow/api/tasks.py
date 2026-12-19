from fastapi import APIRouter, Depends, HTTPException, status, WebSocket, WebSocketDisconnect, Query
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy import select, update
from typing import List
from datetime import datetime, timezone
import uuid
from pathlib import Path

from omicsflow.services.database import get_db, get_session_maker
from omicsflow.services.nextflow import nextflow_service
from omicsflow.services.task_queue import enqueue_pipeline_task, read_persisted_logs, cancel_task as queue_cancel_task, resolve_pipeline, is_task_in_progress, get_task_outcome_unconfirmed
from omicsflow.services.websocket import ws_manager
from omicsflow.models.database import Task, Pipeline, User
from omicsflow.models.schemas import TaskCreate, TaskResponse, TaskUpdate
from omicsflow.api.deps import get_current_active_user
from omicsflow.contracts import ContractError, validate_effective_inputs

router = APIRouter(prefix="/tasks", tags=["Tasks"])


def _outcome_unconfirmed(task: Task) -> bool:
    # This hint is local to this worker and never overrides the database status.
    return task.status == "running" and get_task_outcome_unconfirmed(task.id)


def _task_response(task: Task) -> TaskResponse:
    response = TaskResponse.model_validate(task)
    response.outcome_unconfirmed = _outcome_unconfirmed(task)
    return response


@router.post("/", response_model=TaskResponse, status_code=status.HTTP_201_CREATED)
async def create_task(
    task_data: TaskCreate,
    current_user: User = Depends(get_current_active_user),
    db: AsyncSession = Depends(get_db),
):
    result = await db.execute(
        select(Pipeline).where(Pipeline.id == task_data.pipeline_id)
    )
    pipeline = result.scalar_one_or_none()
    
    if not pipeline:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Pipeline not found")
    
    task = Task(
        name=task_data.name,
        pipeline_id=task_data.pipeline_id,
        dataset_id=task_data.dataset_id,
        input_params=task_data.input_params,
        owner_id=current_user.id,
        status="pending",
    )
    
    db.add(task)
    await db.commit()
    await db.refresh(task)
    
    return task


@router.get("/", response_model=List[TaskResponse])
async def list_tasks(
    current_user: User = Depends(get_current_active_user),
    db: AsyncSession = Depends(get_db),
    limit: int = Query(100, ge=1, le=500, description="page size"),
    offset: int = Query(0, ge=0, description="rows to skip"),
):
    # Unbounded: a lab that has run a few thousand tasks would fetch every row
    # on each dashboard poll. Paged, with a hard ceiling the caller cannot raise.
    result = await db.execute(
        select(Task)
        .where(Task.owner_id == current_user.id)
        .order_by(Task.created_at.desc())
        .limit(limit)
        .offset(offset)
    )
    tasks = result.scalars().all()
    return [_task_response(task) for task in tasks]


@router.get("/{task_id}", response_model=TaskResponse)
async def get_task(
    task_id: str,
    current_user: User = Depends(get_current_active_user),
    db: AsyncSession = Depends(get_db),
):
    result = await db.execute(
        select(Task).where(
            Task.id == task_id,
            Task.owner_id == current_user.id,
        )
    )
    task = result.scalar_one_or_none()
    
    if not task:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Task not found")
    
    return _task_response(task)


@router.post("/{task_id}/run", response_model=TaskResponse)
async def run_task(
    task_id: str,
    current_user: User = Depends(get_current_active_user),
    db: AsyncSession = Depends(get_db),
):
    result = await db.execute(
        select(Task).where(
            Task.id == task_id,
            Task.owner_id == current_user.id,
        )
    )
    task = result.scalar_one_or_none()
    
    if not task:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Task not found")
    
    pipeline_result = await db.execute(
        select(Pipeline).where(Pipeline.id == task.pipeline_id)
    )
    pipeline = pipeline_result.scalar_one_or_none()
    
    if not pipeline:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Pipeline not found")
    try:
        resolve_pipeline(pipeline.pipeline_type)
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc

    if is_task_in_progress(task_id):
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="Task is already in progress")
    if task.status != "pending":
        raise HTTPException(status_code=status.HTTP_409_CONFLICT,
                            detail="Task cannot be started without a new attempt record")

    params = task.input_params if task.input_params is not None else {}
    if not isinstance(params, dict):
        raise HTTPException(status_code=400, detail="Input parameters must be an object")
    params = dict(params)
    sheet = params.get("sample_sheet")
    # The generic validator only reads a separately supplied sheet. Use the
    # effective parameter, and resolve it for the separate Nextflow cwd.
    if pipeline.pipeline_type != "rnaseq" and isinstance(sheet, str) and sheet:
        sheet = str(Path(sheet).expanduser().resolve())
        params["sample_sheet"] = sheet
    try:
        effective_params, _, verdict = validate_effective_inputs(
            pipeline.pipeline_type, params,
            sheet if isinstance(sheet, str) and sheet else None,
        )
    except ContractError as exc:
        raise HTTPException(status_code=400, detail=f"Input error: {exc}") from exc
    if verdict["status"] == "invalid":
        problems = "; ".join(f"{p['location']}: {p['message']}" for p in verdict["problems"])
        raise HTTPException(status_code=400, detail=f"Refusing to start: {problems}")
    if verdict["status"] != "valid":
        raise HTTPException(status_code=400, detail="Refusing to start without a contract; inputs were not validated")

    # A conditional UPDATE, rather than a read-then-write, prevents two requests
    # (including requests handled by different workers) from claiming one task.
    claimed = await db.execute(
        update(Task)
        .where(Task.id == task_id, Task.owner_id == current_user.id,
               Task.status == "pending")
        .values(status="queued", started_at=None,
                completed_at=None, error_message=None, progress=0, output_path=None, log_path=None)
    )
    if claimed.rowcount != 1:
        await db.rollback()
        raise HTTPException(status_code=status.HTTP_409_CONFLICT,
                            detail="Task cannot be started without a new attempt record")
    await db.commit()
    await db.refresh(task)

    try:
        await enqueue_pipeline_task(
            task_id=task.id,
            pipeline_type=pipeline.pipeline_type,
            params=effective_params,
            db_session_factory=get_session_maker(),
        )
    except Exception as exc:
        # An enqueue error does not prove that no execution was scheduled.
        # Retain the claim so another worker cannot launch a duplicate.
        raise HTTPException(status_code=500, detail="Failed to confirm enqueue; task remains queued") from exc
    
    await ws_manager.send_global_update("task_queued", {"task_id": task.id, "name": task.name})
    
    return task


async def _owned_task(db: AsyncSession, task_id: str, owner_id: str) -> Task:
    result = await db.execute(select(Task).where(Task.id == task_id, Task.owner_id == owner_id))
    task = result.scalar_one_or_none()
    if not task:
        raise HTTPException(status_code=404, detail="Task not found")
    return task


@router.get("/{task_id}/status")
async def get_task_live_status(
    task_id: str,
    current_user: User = Depends(get_current_active_user),
    db: AsyncSession = Depends(get_db),
):
    """The persistent row is authoritative, even if this worker has stale state."""
    task = await _owned_task(db, task_id, current_user.id)
    return {"id": task.id, "status": task.status, "progress": task.progress,
            "started_at": task.started_at, "completed_at": task.completed_at,
            "error": task.error_message, "output_path": task.output_path,
            "outcome_unconfirmed": _outcome_unconfirmed(task)}


@router.get("/{task_id}/logs")
async def get_task_live_logs(
    task_id: str,
    since: int = Query(0, ge=0),
    current_user: User = Depends(get_current_active_user),
    db: AsyncSession = Depends(get_db),
):
    """Read only the owned task's persisted, confined queue log."""
    task = await _owned_task(db, task_id, current_user.id)
    logs = read_persisted_logs(task_id, task.log_path, since)
    return {"task_id": task_id, "logs": logs, "count": len(logs)}


@router.websocket("/ws/{task_id}")
async def websocket_task(websocket: WebSocket, task_id: str):
    """WebSocket endpoint for real-time task updates."""
    await ws_manager.connect(websocket, task_id)
    try:
        while True:
            data = await websocket.receive_text()
            if data == "ping":
                await websocket.send_text('{"type":"pong"}')
    except WebSocketDisconnect:
        ws_manager.disconnect(websocket, task_id)


@router.websocket("/ws/dashboard")
async def websocket_dashboard(websocket: WebSocket):
    """WebSocket endpoint for dashboard real-time updates."""
    await ws_manager.connect(websocket)
    try:
        while True:
            data = await websocket.receive_text()
            if data == "ping":
                await websocket.send_text('{"type":"pong"}')
    except WebSocketDisconnect:
        ws_manager.disconnect(websocket)


@router.delete("/{task_id}", status_code=status.HTTP_204_NO_CONTENT)
async def cancel_task(
    task_id: str,
    current_user: User = Depends(get_current_active_user),
    db: AsyncSession = Depends(get_db),
):
    result = await db.execute(
        select(Task).where(
            Task.id == task_id,
            Task.owner_id == current_user.id,
        )
    )
    task = result.scalar_one_or_none()
    
    if not task:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Task not found")
    
    if task.status == "cancelled":
        return
    initial_status = task.status
    if task.status in ("running", "queued"):
        if not await queue_cancel_task(task.id):
            raise HTTPException(status_code=status.HTTP_409_CONFLICT,
                                detail="Cancellation could not be confirmed by this worker")
    elif task.status != "pending":
        raise HTTPException(status_code=status.HTTP_409_CONFLICT,
                            detail="Task is already finished")

    # Do not overwrite a terminal outcome committed by another request.
    cancellable_statuses = ("pending",) if initial_status == "pending" else ("queued", "running")
    updated = await db.execute(
        update(Task).where(Task.id == task_id, Task.owner_id == current_user.id,
                           Task.status.in_(cancellable_statuses))
        .values(status="cancelled", completed_at=datetime.now(timezone.utc))
    )
    await db.commit()
    if updated.rowcount != 1:
        await db.refresh(task)
        if task.status != "cancelled":
            raise HTTPException(status_code=status.HTTP_409_CONFLICT,
                                detail="Task status changed before cancellation was recorded")
