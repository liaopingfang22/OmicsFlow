"""Offline terminal-write tests: temporary DB and synthetic Python children only."""
import asyncio
import sqlite3
import sys
from types import SimpleNamespace

import pytest
import pytest_asyncio
from sqlalchemy import select, update
from sqlalchemy.exc import OperationalError
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from omicsflow.models.database import Base, Task
from omicsflow.services import task_queue as queue
from omicsflow.services.websocket import ws_manager


@pytest_asyncio.fixture
async def setup(tmp_path, monkeypatch):
    path = tmp_path / "tasks.sqlite"
    engine = create_async_engine(f"sqlite+aiosqlite:///{path}", connect_args={"timeout": 0})
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    maker = async_sessionmaker(engine, expire_on_commit=False)
    async with maker() as session:
        session.add(Task(id="task", name="synthetic", status="queued", progress=0))
        await session.commit()
    workflow = tmp_path / "child.py"
    workflow.write_text("from pathlib import Path\np = Path('launches')\np.write_text(p.read_text() + '1' if p.exists() else '1')\n")
    monkeypatch.setattr(queue, "settings", SimpleNamespace(resolved_output_dir=lambda: tmp_path / "output", hpc_enabled=False))
    monkeypatch.setattr(queue, "resolve_pipeline", lambda _: {"workflow": "fake", "resolved_path": str(workflow)})
    monkeypatch.setattr(queue.nextflow_service, "build_command", lambda *a, **k: [sys.executable, "-u", str(workflow)])
    from omicsflow.services.report_generator import report_generator
    monkeypatch.setattr(report_generator, "generate_report", lambda *a: None)
    monkeypatch.setattr(queue, "TERMINAL_COMMIT_RETRY_DELAY_SECONDS", 0.001)
    queue._tasks["task"] = {"id": "task", "status": "queued", "progress": 0, "log_lines": []}
    sessions = []
    def factory():
        session = maker()
        sessions.append(session)
        return session
    notifications = []
    async def task_notice(task_id, payload):
        async with maker() as session:
            status = (await session.execute(select(Task.status).where(Task.id == task_id))).scalar_one()
        assert status == payload["status"]
        notifications.append(("task", payload))
    async def global_notice(kind, payload):
        async with maker() as session:
            status = (await session.execute(select(Task.status).where(Task.id == payload["task_id"]))).scalar_one()
        assert status == payload["status"]
        notifications.append((kind, payload))
    monkeypatch.setattr(ws_manager, "send_task_update", task_notice)
    monkeypatch.setattr(ws_manager, "send_global_update", global_notice)
    yield SimpleNamespace(path=path, maker=maker, factory=factory, sessions=sessions,
                          notifications=notifications, output=tmp_path / "output")
    queue._tasks.clear()
    queue._processes.clear()
    await engine.dispose()


async def lock_database(path):
    code = ("import sqlite3,sys; c=sqlite3.connect(sys.argv[1]); "
            "c.execute('BEGIN EXCLUSIVE'); print('locked', flush=True); "
            "sys.stdin.read(1); c.rollback(); c.close()")
    child = await asyncio.create_subprocess_exec(sys.executable, "-u", "-c", code, str(path),
                                                  stdin=asyncio.subprocess.PIPE,
                                                  stdout=asyncio.subprocess.PIPE,
                                                  stderr=asyncio.subprocess.PIPE)
    assert await asyncio.wait_for(child.stdout.readline(), 5) == b"locked\n"
    return child


async def release(child):
    if child.returncode is None:
        child.stdin.write(b"x")
        await child.stdin.drain()
        await asyncio.wait_for(child.wait(), 5)


async def status(setup):
    async with setup.maker() as session:
        return (await session.execute(select(Task.status).where(Task.id == "task"))).scalar_one()


@pytest.mark.parametrize("persistent", [False, True])
async def test_real_sqlite_lock_retry_and_notification(setup, monkeypatch, persistent):
    holder = None
    original_terminal = queue._terminal_transition
    original_transition = queue._transition
    terminal_calls = 0
    async def wrapped_transition(factory, task_id, expected, **values):
        nonlocal terminal_calls
        if values.get("status") in ("completed", "failed"):
            terminal_calls += 1
            try:
                return await original_transition(factory, task_id, expected, **values)
            except OperationalError as exc:
                assert queue._is_sqlite_transient_lock(exc)
                if not persistent and terminal_calls == 1:
                    await release(holder)
                raise
        return await original_transition(factory, task_id, expected, **values)
    async def wrapped_terminal(*args, **kwargs):
        nonlocal holder
        holder = await lock_database(setup.path)
        try:
            return await original_terminal(*args, **kwargs)
        finally:
            await release(holder)
    monkeypatch.setattr(queue, "_transition", wrapped_transition)
    monkeypatch.setattr(queue, "_terminal_transition", wrapped_terminal)
    await queue._execute_pipeline("task", "fake", {}, setup.factory)
    assert (setup.output / "task" / "launches").read_text() == "1"
    assert len({id(x) for x in setup.sessions}) == len(setup.sessions)
    assert len(setup.sessions) == 2 + terminal_calls + int(persistent)
    if persistent:
        assert terminal_calls == queue.TERMINAL_COMMIT_ATTEMPTS
        assert await status(setup) == "running"
        assert not setup.notifications
        assert queue.get_task_outcome_unconfirmed("task") is True
        info = queue.get_task_status("task")
        assert info["status"] == "running"
        assert not any(k in info for k in ("error", "output_path", "report_path", "completed_at"))
    else:
        assert terminal_calls == 2
        assert await status(setup) == "completed"
        assert [x[0] for x in setup.notifications] == ["task", "task_completed"]
        assert not queue.get_task_outcome_unconfirmed("task")


async def test_failed_child_terminal_retry(setup, monkeypatch):
    (setup.path.parent / "child.py").write_text("import sys\nsys.exit(7)\n")
    holder = None
    original_terminal = queue._terminal_transition
    original_transition = queue._transition
    attempts = 0
    async def transition(factory, task_id, expected, **values):
        nonlocal attempts
        if values.get("status") == "failed":
            attempts += 1
            try:
                return await original_transition(factory, task_id, expected, **values)
            except OperationalError:
                await release(holder)
                raise
        return await original_transition(factory, task_id, expected, **values)
    async def terminal(*args, **kwargs):
        nonlocal holder
        holder = await lock_database(setup.path)
        try:
            return await original_terminal(*args, **kwargs)
        finally:
            await release(holder)
    monkeypatch.setattr(queue, "_transition", transition)
    monkeypatch.setattr(queue, "_terminal_transition", terminal)
    await queue._execute_pipeline("task", "fake", {}, setup.factory)
    assert attempts == 2
    assert len(setup.sessions) == 4
    assert await status(setup) == "failed"
    assert [item[1]["status"] for item in setup.notifications] == ["failed", "failed"]
    assert not queue.get_task_outcome_unconfirmed("task")


@pytest.mark.parametrize("competing_status", ["cancelled", "interrupted", "completed", "failed", "queued"])
async def test_condition_mismatch_never_retries(setup, monkeypatch, competing_status):
    original = queue._terminal_transition
    attempts = 0
    async def conflict(*args, **kwargs):
        nonlocal attempts
        attempts += 1
        async with setup.maker() as session:
            await session.execute(update(Task).where(Task.id == "task").values(status=competing_status, progress=37,
                                                                              error_message="other writer"))
            await session.commit()
        return await original(*args, **kwargs)
    monkeypatch.setattr(queue, "_terminal_transition", conflict)
    await queue._execute_pipeline("task", "fake", {}, setup.factory)
    assert attempts == 1
    assert len(setup.sessions) == 4
    assert setup.sessions[-1] is not setup.sessions[-2]
    async with setup.maker() as session:
        task = (await session.execute(select(Task).where(Task.id == "task"))).scalar_one()
        assert (task.status, task.progress, task.error_message) == (competing_status, 37, "other writer")
    assert queue.get_task_status("task") is None
    assert not queue.is_task_in_progress("task")
    assert not queue.get_task_outcome_unconfirmed("task")
    assert not setup.notifications


@pytest.mark.parametrize("lock_error", [False, True])
async def test_real_commit_then_error_does_not_claim_or_notify(setup, monkeypatch, lock_error):
    original = queue._terminal_transition
    sessions = []
    commits = 0

    class CommitProxy:
        def __init__(self, inner):
            self.inner = inner
        async def __aenter__(self):
            await self.inner.__aenter__()
            return self
        async def __aexit__(self, *args):
            return await self.inner.__aexit__(*args)
        async def execute(self, statement):
            return await self.inner.execute(statement)
        async def commit(self):
            nonlocal commits
            await self.inner.commit()  # The real database commit succeeded.
            commits += 1
            if commits == 1:
                exc = sqlite3.OperationalError("database is locked" if lock_error else "disk I/O error")
                if lock_error:
                    exc.sqlite_errorcode = sqlite3.SQLITE_BUSY
                raise OperationalError("commit", {}, exc)

    def terminal_factory():
        inner = setup.factory()
        sessions.append(inner)
        return CommitProxy(inner)

    async def terminal(_factory, *args, **kwargs):
        return await original(terminal_factory, *args, **kwargs)

    monkeypatch.setattr(queue, "_terminal_transition", terminal)
    await queue._execute_pipeline("task", "fake", {}, setup.factory)
    assert await status(setup) == "completed"
    assert commits == (2 if lock_error else 1)
    assert len({id(session) for session in sessions}) == len(sessions)
    assert setup.sessions[-1] not in sessions  # independent read-only reconciliation
    assert queue.get_task_status("task") is None
    assert not queue.is_task_in_progress("task")
    assert not queue.get_task_outcome_unconfirmed("task")
    assert not setup.notifications  # same status does not prove our write won
    assert (setup.output / "task" / "launches").read_text() == "1"


async def test_mismatch_read_failure_keeps_unconfirmed(setup, monkeypatch):
    original = queue._terminal_transition
    mismatch = False
    async def conflict(*args, **kwargs):
        nonlocal mismatch
        async with setup.maker() as session:
            await session.execute(update(Task).where(Task.id == "task").values(status="cancelled"))
            await session.commit()
        result = await original(*args, **kwargs)
        assert result is False
        mismatch = True
        return result
    class ReadFailure:
        def __init__(self, inner):
            self.inner = inner
        async def __aenter__(self):
            await self.inner.__aenter__()
            return self
        async def __aexit__(self, *args):
            return await self.inner.__aexit__(*args)
        async def execute(self, statement):
            raise OperationalError("select", {}, sqlite3.OperationalError("synthetic read failure"))
    def factory():
        session = setup.factory()
        return ReadFailure(session) if mismatch else session
    monkeypatch.setattr(queue, "_terminal_transition", conflict)
    await queue._execute_pipeline("task", "fake", {}, factory)
    assert await status(setup) == "cancelled"
    assert queue.get_task_outcome_unconfirmed("task")
    assert queue.get_task_status("task")["status"] == "running"
    assert not setup.notifications


async def test_mismatch_then_running_at_read_is_unconfirmed(setup, monkeypatch):
    original = queue._terminal_transition
    async def conflict(*args, **kwargs):
        async with setup.maker() as session:
            await session.execute(update(Task).where(Task.id == "task").values(status="cancelled"))
            await session.commit()
        result = await original(*args, **kwargs)
        assert result is False
        async with setup.maker() as session:
            await session.execute(update(Task).where(Task.id == "task").values(status="running"))
            await session.commit()
        return result
    monkeypatch.setattr(queue, "_terminal_transition", conflict)
    await queue._execute_pipeline("task", "fake", {}, setup.factory)
    assert await status(setup) == "running"
    assert queue.get_task_outcome_unconfirmed("task")
    assert queue.is_task_in_progress("task")
    assert not setup.notifications


async def test_busy_during_commit_uses_fresh_session(setup, monkeypatch):
    real_factory = setup.factory
    fail_once = True
    terminal_sessions = []
    class CommitProxy:
        def __init__(self, inner):
            self.inner = inner
        async def __aenter__(self):
            await self.inner.__aenter__()
            return self
        async def __aexit__(self, *args):
            return await self.inner.__aexit__(*args)
        async def execute(self, statement):
            return await self.inner.execute(statement)
        async def commit(self):
            nonlocal fail_once
            if fail_once:
                fail_once = False
                exc = sqlite3.OperationalError("database is locked")
                exc.sqlite_errorcode = sqlite3.SQLITE_BUSY
                raise OperationalError("commit", {}, exc)
            await self.inner.commit()
    def terminal_factory():
        proxy = CommitProxy(real_factory())
        terminal_sessions.append(proxy)
        return proxy
    original = queue._terminal_transition
    async def terminal(_factory, *args, **kwargs):
        return await original(terminal_factory, *args, **kwargs)
    monkeypatch.setattr(queue, "_terminal_transition", terminal)
    await queue._execute_pipeline("task", "fake", {}, setup.factory)
    assert len(terminal_sessions) == 2
    assert terminal_sessions[0].inner is not terminal_sessions[1].inner
    assert await status(setup) == "completed"
    assert len(setup.notifications) == 2
    assert not queue.get_task_outcome_unconfirmed("task")


async def test_non_lock_error_never_retries_and_sets_hint(setup, monkeypatch):
    original = queue._transition
    count = 0
    async def non_lock(factory, task_id, expected, **values):
        nonlocal count
        if values.get("status") == "completed":
            count += 1
            raise OperationalError("synthetic", {}, sqlite3.OperationalError("disk I/O error"))
        return await original(factory, task_id, expected, **values)
    monkeypatch.setattr(queue, "_transition", non_lock)
    await queue._execute_pipeline("task", "fake", {}, setup.factory)
    assert count == 1
    assert await status(setup) == "running"
    assert queue.get_task_outcome_unconfirmed("task")
    assert not setup.notifications


async def test_no_child_exit_no_hint(setup, monkeypatch):
    def fail(*args, **kwargs):
        raise RuntimeError("synthetic before launch")
    async def fail_commit(*args, **kwargs):
        raise RuntimeError("synthetic commit failure")
    monkeypatch.setattr(queue.nextflow_service, "build_command", fail)
    monkeypatch.setattr(queue, "_terminal_transition", fail_commit)
    await queue._execute_pipeline("task", "fake", {}, setup.factory)
    assert not queue.get_task_outcome_unconfirmed("task")
    assert not setup.notifications


async def test_hint_scoped_to_task_object_and_cleared_on_new_execution(setup):
    queue._tasks["task"]["outcome_unconfirmed"] = True
    queue._tasks["task"]["status"] = "cancelled"
    await queue._execute_pipeline("task", "fake", {}, setup.factory)
    assert not queue.get_task_outcome_unconfirmed("task")
    queue._tasks["task"]["outcome_unconfirmed"] = True
    queue._tasks.clear()
    assert not queue.get_task_outcome_unconfirmed("task")
    queue._tasks["task"] = {"status": "queued"}
    assert not queue.get_task_outcome_unconfirmed("task")


def test_lock_classification_rejects_misleading_messages_and_extended_codes():
    misleading = sqlite3.OperationalError("database is locked")
    assert not queue._is_sqlite_transient_lock(misleading)
    misleading.sqlite_errorcode = sqlite3.SQLITE_BUSY | (2 << 8)
    assert queue._is_sqlite_transient_lock(OperationalError("x", {}, misleading))
    misleading.sqlite_errorcode = sqlite3.SQLITE_LOCKED | (1 << 8)
    assert queue._is_sqlite_transient_lock(misleading)
    misleading.sqlite_errorcode = sqlite3.SQLITE_IOERR
    assert not queue._is_sqlite_transient_lock(misleading)
    assert not queue._is_sqlite_transient_lock(RuntimeError("database is locked"))
