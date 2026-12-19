"""
Task queue service using Redis as broker.
Provides async task execution for Nextflow pipelines.
"""
import asyncio
import logging
import os
import sqlite3
import stat
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional
from sqlalchemy import select, update
from sqlalchemy.exc import OperationalError
from omicsflow.models.database import Task
from omicsflow.config import get_settings
from omicsflow.services.nextflow import nextflow_service
from omicsflow.services.pipeline_catalog import resolve

logger = logging.getLogger("omicsflow.task_queue")
settings = get_settings()

# In-memory task registry (replace with Redis/Celery in production)
_tasks: dict = {}
# Process objects are deliberately separate from the JSON-visible task status.
# These registries only describe children started by this Python process.
_processes: dict = {}
_starting: dict = {}
_cancellations: dict = {}
_executions: dict = {}
_claiming: set = set()
CANCEL_TIMEOUT_SECONDS = 5
# At most three attempts, including the first; each opens a fresh session.
TERMINAL_COMMIT_ATTEMPTS = 3
TERMINAL_COMMIT_RETRY_DELAY_SECONDS = 0.05


class TaskStatus:
    PENDING = "pending"
    QUEUED = "queued"
    RUNNING = "running"
    COMPLETED = "completed"
    FAILED = "failed"
    CANCELLED = "cancelled"


def resolve_pipeline(pipeline_type: str) -> dict:
    """Resolve a declared, installed workflow; never fall back to main.nf."""
    entry = resolve(pipeline_type) if pipeline_type else None
    if not entry:
        raise ValueError(f"Unknown pipeline: {pipeline_type!r}")
    if not entry["available"] or not Path(entry["resolved_path"]).is_file():
        raise ValueError(f"Workflow not available for pipeline: {pipeline_type}")
    return entry


async def enqueue_pipeline_task(
    task_id: str,
    pipeline_type: str,
    params: dict,
    db_session_factory=None,
):
    """Enqueue a Nextflow pipeline task for async execution."""
    if is_task_in_progress(task_id) or task_id in _tasks or task_id in _processes:
        raise ValueError("Task is already in progress or has no new attempt record")
    if not isinstance(task_id, str) or not task_id or task_id in (".", "..") or Path(task_id).name != task_id or "\x00" in task_id:
        raise ValueError("Invalid task id")
    resolve_pipeline(pipeline_type)
    _tasks[task_id] = {
        "id": task_id,
        "status": TaskStatus.QUEUED,
        "progress": 0,
        "started_at": None,
        "log_lines": [],
    }
    
    execution = asyncio.create_task(_execute_pipeline(task_id, pipeline_type, params, db_session_factory))
    _executions[task_id] = execution
    def forget_execution(finished):
        if _executions.get(task_id) is finished:
            _executions.pop(task_id, None)
    execution.add_done_callback(forget_execution)
    return task_id


def _log_path(task_id: str) -> Path:
    root = Path(settings.resolved_output_dir()).resolve()
    if not isinstance(task_id, str) or not task_id or task_id in (".", "..") or Path(task_id).name != task_id or "\x00" in task_id:
        raise ValueError("Invalid task id")
    directory = (root / task_id).resolve()
    if directory.parent != root:
        raise ValueError("Task run directory escapes output directory")
    path = directory / "task.log"
    if path.is_symlink():
        raise ValueError("Task log must not be a symlink")
    return path


def read_persisted_logs(task_id: str, log_path: str | None, since: int = 0) -> list:
    if not log_path:
        return []
    try:
        expected = _log_path(task_id)
        if Path(log_path) != expected:
            return []
        fd = os.open(expected, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0))
        with os.fdopen(fd, "r", encoding="utf-8", errors="replace") as stream:
            if not stat.S_ISREG(os.fstat(stream.fileno()).st_mode):
                return []
            return [line.rstrip("\n") for i, line in enumerate(stream) if i >= since]
    except (OSError, ValueError):
        logger.warning("Could not safely read task log for %s", task_id)
        return []


async def _transition(db_session_factory, task_id: str, expected: str, **values) -> bool:
    async with db_session_factory() as db:
        result = await db.execute(update(Task).where(Task.id == task_id, Task.status == expected).values(**values))
        await db.commit()
        return result.rowcount == 1


def _is_sqlite_transient_lock(exc: Exception) -> bool:
    """Use SQLite's numeric error code, not generic or misleading messages."""
    original = exc.orig if isinstance(exc, OperationalError) else exc
    if not isinstance(original, sqlite3.OperationalError):
        return False
    code = getattr(original, "sqlite_errorcode", None)
    return isinstance(code, int) and (code & 0xff) in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED)


async def _terminal_transition(db_session_factory, task_id: str, **values) -> bool:
    """Retry only SQLite lock errors, never a conditional-update mismatch."""
    for attempt in range(TERMINAL_COMMIT_ATTEMPTS):
        try:
            return await _transition(db_session_factory, task_id, TaskStatus.RUNNING, **values)
        except Exception as exc:
            if not _is_sqlite_transient_lock(exc) or attempt + 1 == TERMINAL_COMMIT_ATTEMPTS:
                raise
            await asyncio.sleep(TERMINAL_COMMIT_RETRY_DELAY_SECONDS * (attempt + 1))


def _mark_outcome_unconfirmed(task_info: dict, process) -> None:
    # A failed launch or an unobserved/possibly live child is not an observed exit.
    if process is None or process.returncode is None:
        return
    task_info["outcome_unconfirmed"] = True
    # The DB remains authoritative; the marker must not disclose the result.
    task_info["status"] = TaskStatus.RUNNING
    task_info.pop("output_path", None)
    task_info.pop("report_path", None)
    task_info.pop("error", None)
    task_info.pop("completed_at", None)
    task_info["progress"] = 0


async def _reconcile_unpublished_outcome(db_session_factory, task_id: str, task_info: dict, process) -> None:
    """Read authoritative state without claiming who performed a terminal write.

    A missing row, like any non-running state, must not leave a stale local
    running marker. On read failure the observed child exit remains unconfirmed.
    This is a point-in-time observation, not a lock against future changes.
    """
    try:
        async with db_session_factory() as db:
            row = (await db.execute(select(Task.status).where(Task.id == task_id))).one_or_none()
    except Exception:
        _mark_outcome_unconfirmed(task_info, process)
        logger.exception("Could not reconcile task %s state; outcome unconfirmed", task_id)
        return
    if row is not None and row[0] == TaskStatus.RUNNING:
        _mark_outcome_unconfirmed(task_info, process)
    elif _tasks.get(task_id) is task_info:
        # Drop the process-local marker instead of copying unverified outcome
        # details or asserting that the database state was written by us.
        _tasks.pop(task_id, None)


def get_task_outcome_unconfirmed(task_id: str) -> bool:
    """Process-local hint only, not proof of success, failure, or DB status."""
    return bool(_tasks.get(task_id, {}).get("outcome_unconfirmed", False))


async def _execute_pipeline(task_id: str, pipeline_type: str, params: dict, db_session_factory):
    """Execute a Nextflow pipeline in background."""
    task_info = _tasks.get(task_id)
    if not task_info:
        return

    task_info.pop("outcome_unconfirmed", None)
    if task_info["status"] == TaskStatus.CANCELLED:
        return
    # A worker must own the queued row before it can launch a child.  A failed
    # or ambiguous database operation never authorizes process creation.
    if db_session_factory:
        _claiming.add(task_id)
        try:
            claimed = await _transition(db_session_factory, task_id, TaskStatus.QUEUED,
                                        status=TaskStatus.RUNNING, started_at=datetime.now(timezone.utc))
        except Exception:
            logger.exception("Could not confirm running state for task %s", task_id)
            return
        finally:
            _claiming.discard(task_id)
        if not claimed:
            logger.warning("Task %s no longer queued; refusing launch", task_id)
            return
    if task_info["status"] == TaskStatus.CANCELLED:
        return
    task_info["status"] = TaskStatus.RUNNING
    task_info["started_at"] = datetime.now(timezone.utc).isoformat()
    process = None
    log_file = None
    
    try:
        entry = resolve_pipeline(pipeline_type)
        output_root = Path(settings.resolved_output_dir()).resolve()
        output_dir = (output_root / task_id).resolve()
        if output_dir.parent != output_root:
            raise ValueError("Task run directory escapes output directory")
        output_dir.mkdir(parents=True, exist_ok=True)
        log_path = _log_path(task_id)
        # Never follow a pre-existing symlink; this file is created once per task.
        fd = os.open(log_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0), 0o600)
        log_file = os.fdopen(fd, "w", encoding="utf-8", buffering=1)
        if db_session_factory:
            if not await _transition(db_session_factory, task_id, TaskStatus.RUNNING, log_path=str(log_path)):
                raise RuntimeError("Task state changed before log registration")
        def append_log(line):
            task_info["log_lines"].append(line)
            log_file.write(line + "\n")
        # The legacy PBS generator has its own workflow map and shell template;
        # do not silently bypass this guarded path when it is explicitly enabled.
        if getattr(settings, "hpc_enabled", False):
            raise RuntimeError("Legacy HPC submission is not supported by the safe task queue")
        cmd = nextflow_service.build_command(
            entry["workflow"], {},
            {key: value for key, value in params.items() if value is not None},
            task_id, work_dir=str(output_dir / "work"),
        )
        # Guard against a workflow disappearing between resolution and command
        # construction in implementations that fall back to main.nf.
        if Path(cmd[2]).resolve() != Path(entry["resolved_path"]).resolve():
            raise RuntimeError("Nextflow command did not resolve to the catalog workflow")
        append_log(f"[{datetime.now(timezone.utc).isoformat()}] Starting workflow")
        started = asyncio.Event()
        _starting[task_id] = started
        try:
            process = await asyncio.create_subprocess_exec(
                *cmd,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.STDOUT,
                cwd=str(output_dir),
            )
            _processes[task_id] = process
        finally:
            _starting.pop(task_id, None)
            started.set()
        
        async for line in process.stdout:
            decoded = line.decode().strip()
            if decoded:
                append_log(decoded)
                
                # Parse progress from Nextflow output
                if "%" in decoded:
                    try:
                        pct = int(decoded.split("%")[0].split()[-1])
                        task_info["progress"] = pct
                    except (ValueError, IndexError):
                        pass
        
        await process.wait()
        
        # A cancellation that sent a signal decides the outcome only after it
        # has observed exit; do not race it with normal completion bookkeeping.
        cancellation = _cancellations.get(task_id)
        if cancellation is not None:
            await asyncio.shield(cancellation)
        if task_info["status"] == TaskStatus.CANCELLED:
            pass
        elif process.returncode == 0:
            task_info["status"] = TaskStatus.COMPLETED
            task_info["progress"] = 100
            task_info["output_path"] = str(output_dir)
            
            # Auto-generate report
            try:
                from omicsflow.services.report_generator import report_generator
                report_path = report_generator.generate_report(task_id, pipeline_type, str(output_dir))
                if report_path:
                    task_info["report_path"] = report_path
                    append_log(f"[auto] Report generated: {report_path}")
            except Exception as re:
                logger.warning(f"Report generation failed for {task_id}: {re}")
        else:
            task_info["status"] = TaskStatus.FAILED
            task_info["error"] = f"Exit code: {process.returncode}"
    
    except asyncio.CancelledError:
        # Cancellation of the Python coroutine is not proof the child stopped.
        if db_session_factory:
            try:
                await asyncio.shield(_transition(db_session_factory, task_id, TaskStatus.RUNNING,
                                                status="interrupted", error_message="Executor interrupted; child state unknown"))
            except Exception:
                logger.exception("Could not record interrupted task %s", task_id)
        task_info["status"] = "interrupted"
        raise
    except Exception as e:
        cancellation = _cancellations.get(task_id)
        if cancellation is not None:
            await asyncio.shield(cancellation)
        if task_info["status"] != TaskStatus.CANCELLED:
            # A local error after spawn does not establish the child's exit.
            task_info["status"] = "interrupted" if process is not None and process.returncode is None else TaskStatus.FAILED
            task_info["error"] = str(e)
            logger.error(f"Pipeline {task_id} failed: {e}")
    finally:
        if process is None or process.returncode is not None:
            _processes.pop(task_id, None)
        if log_file is not None:
            log_file.close()

    if task_info["status"] != "interrupted":
        task_info["completed_at"] = datetime.now(timezone.utc).isoformat()
    
    # Cancellation is persisted by the API, not by the executor. Publishing it
    # here can race ahead of that commit (or advertise a failed commit).
    if task_info["status"] == TaskStatus.CANCELLED:
        return

    # Stage terminal details privately until the authoritative commit succeeds.
    outcome = dict(task_info)
    if process is not None and process.returncode is not None:
        _mark_outcome_unconfirmed(task_info, process)
        task_info.pop("outcome_unconfirmed", None)

    if not db_session_factory:
        _mark_outcome_unconfirmed(task_info, process)
        logger.warning("No database session for task %s; outcome not published", task_id)
        return
    try:
        values = dict(
            status=outcome["status"],
            progress=outcome["progress"],
            output_path=outcome.get("output_path"),
            error_message=outcome.get("error"),
            completed_at=None if outcome["status"] == "interrupted" else datetime.now(timezone.utc),
        )
        if outcome["status"] in (TaskStatus.COMPLETED, TaskStatus.FAILED):
            persisted = await _terminal_transition(db_session_factory, task_id, **values)
        else:
            persisted = await _transition(db_session_factory, task_id, TaskStatus.RUNNING, **values)
    except Exception:
        logger.exception("Failed to persist task outcome for %s; notification suppressed", task_id)
        await _reconcile_unpublished_outcome(db_session_factory, task_id, task_info, process)
        return
    if not persisted:
        logger.warning("Task %s state changed before outcome commit; notification suppressed", task_id)
        await _reconcile_unpublished_outcome(db_session_factory, task_id, task_info, process)
        return

    task_info.update(outcome)
    task_info.pop("outcome_unconfirmed", None)
    try:
        from omicsflow.services.websocket import ws_manager
        await ws_manager.send_task_update(task_id, {
            "status": task_info["status"],
            "progress": task_info.get("progress", 0),
            "error": task_info.get("error"),
        })
        if task_info["status"] in (TaskStatus.COMPLETED, TaskStatus.FAILED):
            await ws_manager.send_global_update("task_completed", {
                "task_id": task_id,
                "status": task_info["status"],
            })
    except Exception as we:
        logger.warning("WebSocket notification failed for task %s: %s", task_id, we)


def is_task_in_progress(task_id: str) -> bool:
    execution = _executions.get(task_id)
    return ((execution is not None and not execution.done()) or
            _tasks.get(task_id, {}).get("status") in (TaskStatus.QUEUED, TaskStatus.RUNNING))


def get_task_status(task_id: str) -> Optional[dict]:
    """Get current task status."""
    return _tasks.get(task_id)


def get_task_logs(task_id: str, since_line: int = 0) -> list:
    """Get task logs since a given line number."""
    task = _tasks.get(task_id)
    if not task:
        return []
    return task["log_lines"][since_line:]


async def cancel_task(task_id: str) -> bool:
    """Cancel a local queued task or a child whose exit can be confirmed.

    False means this process cannot confirm cancellation; it must not be
    interpreted as evidence that a task in another worker has stopped.
    """
    task = _tasks.get(task_id)
    if not task:
        return False
    # A queued task can be transitioning to a DB-backed running claim.  Until
    # it finishes the await, cancellation cannot establish that it won't launch.
    if task["status"] == TaskStatus.QUEUED and task_id in _claiming:
        return False
    if task["status"] == TaskStatus.QUEUED:
        # No await between the state check and transition: the executor cannot
        # start this queued task on the same event loop in between.
        task["status"] = TaskStatus.CANCELLED
        task["completed_at"] = datetime.now(timezone.utc).isoformat()
        return True
    if task["status"] != TaskStatus.RUNNING or task_id in _cancellations:
        return False

    # A subprocess may be in the middle of creation; wait for the actual
    # handle instead of guessing a PID or declaring success prematurely.
    starting = _starting.get(task_id)
    if starting is not None:
        try:
            await asyncio.wait_for(starting.wait(), timeout=CANCEL_TIMEOUT_SECONDS)
        except asyncio.TimeoutError:
            logger.warning("Could not confirm subprocess startup for task %s", task_id)
            return False
    if task["status"] != TaskStatus.RUNNING or task_id in _cancellations:
        return False
    process = _processes.get(task_id)
    if process is None or process.returncode is not None:
        return False

    done = asyncio.get_running_loop().create_future()
    _cancellations[task_id] = done
    try:
        try:
            process.terminate()
            await asyncio.wait_for(process.wait(), timeout=CANCEL_TIMEOUT_SECONDS)
        except Exception as exc:
            logger.warning("Could not confirm cancellation of task %s: %s", task_id, exc)
            return False
        if process.returncode is None:
            return False
        task["status"] = TaskStatus.CANCELLED
        task["completed_at"] = datetime.now(timezone.utc).isoformat()
        return True
    finally:
        if not done.done():
            done.set_result(None)
        _cancellations.pop(task_id, None)
