"""Offline lifecycle tests; all databases and task records are synthetic."""
import asyncio
from contextlib import contextmanager
import os
import selectors
import subprocess
import sys
from types import SimpleNamespace

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import create_async_engine

from omicsflow.models.database import Task
from omicsflow.services import database, task_queue
from omicsflow.services.lifecycle_lock import LifecycleLock


def url(path):
    return f"sqlite+aiosqlite:///{path}"


# A process remains alive even after an unsuccessful acquisition, allowing the
# tests to detect leaked descriptors rather than relying on process teardown.
_PROCESS_CODE = """
import sys
from omicsflow.services.lifecycle_lock import LifecycleLock
lock = LifecycleLock(sys.argv[1], 'local', sys.argv[2])
try:
    lock.acquire()
except RuntimeError as exc:
    print('conflict: ' + str(exc), flush=True)
else:
    print('acquired', flush=True)
try:
    sys.stdin.read()
finally:
    lock.release()
"""


@contextmanager
def lock_process(db_url, output_dir):
    child = subprocess.Popen(
        [sys.executable, "-u", "-c", _PROCESS_CODE, db_url, str(output_dir)],
        stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        text=True,
    )
    try:
        with selectors.DefaultSelector() as selector:
            selector.register(child.stdout, selectors.EVENT_READ)
            if not selector.select(timeout=10):
                raise AssertionError("lock process did not report readiness within 10 seconds")
            line = child.stdout.readline().strip()
        if not line:
            raise AssertionError(f"lock process exited before reporting readiness (exit={child.poll()})")
        yield child, line
    finally:
        if child.poll() is None:
            child.kill()
        try:
            child.communicate(timeout=5)
        except subprocess.TimeoutExpired:
            child.kill()
            child.communicate(timeout=5)


def test_lock_excludes_alias_and_releases(tmp_path):
    path = tmp_path / "db.sqlite"
    output = tmp_path / "output"
    first = LifecycleLock(url(path), "local", output)
    first.acquire()
    try:
        alias = tmp_path / "alias.sqlite"
        os.symlink(path, alias)
        second = LifecycleLock(url(alias), "local", tmp_path / "other-output")
        with pytest.raises(RuntimeError, match="Another OmicsFlow.*SQLite database"):
            second.acquire()
    finally:
        first.release()
    second.acquire()
    second.release()


@pytest.mark.parametrize("database_url,mode", [
    ("sqlite+aiosqlite:///:memory:", "local"),
    ("sqlite+aiosqlite:///file:abc?mode=memory&uri=true", "local"),
    ("sqlite+aiosqlite:///database.db?timeout=1", "local"),
    ("postgresql+asyncpg://localhost/db", "local"),
    ("sqlite+aiosqlite:///database.db", "server"),
])
def test_unsupported_config_fails_closed(tmp_path, database_url, mode):
    with pytest.raises(RuntimeError, match="requires local mode"):
        LifecycleLock(database_url, mode, tmp_path / "output")


@pytest.mark.parametrize("shared_resource", ["database", "output", "output_symlink"])
def test_cross_process_shared_resource_conflicts(tmp_path, shared_resource):
    db1 = tmp_path / "first.sqlite"
    db2 = tmp_path / "second.sqlite"
    out1 = tmp_path / "first-output"
    out2 = tmp_path / "second-output"
    if shared_resource == "database":
        db2 = db1
        expected = "SQLite database"
    else:
        expected = "output directory"
        if shared_resource == "output":
            out2 = out1
        else:
            out1.mkdir()
            out2.symlink_to(out1, target_is_directory=True)

    with lock_process(url(db1), out1) as (_, first):
        assert first == "acquired"
        with lock_process(url(db2), out2) as (second_process, second):
            assert second.startswith("conflict: Another OmicsFlow"), second
            assert expected in second
            assert second_process.poll() is None


def test_cross_process_distinct_resources_can_coexist(tmp_path):
    with lock_process(url(tmp_path / "first.sqlite"), tmp_path / "first-output") as (first_process, first):
        assert first == "acquired"
        with lock_process(url(tmp_path / "second.sqlite"), tmp_path / "second-output") as (second_process, second):
            assert second == "acquired"
            assert first_process.poll() is None
            assert second_process.poll() is None


def test_cross_process_second_lock_conflict_releases_first(tmp_path):
    shared_output = tmp_path / "shared-output"
    second_db = url(tmp_path / "second.sqlite")
    with lock_process(url(tmp_path / "first.sqlite"), shared_output) as (holder, first):
        assert first == "acquired"
        with lock_process(second_db, shared_output) as (failed, second):
            assert second.startswith("conflict: Another OmicsFlow"), second
            assert "output directory" in second
            # The failed process is still alive; a third process must be able to
            # acquire its database with a different, unheld output directory.
            with lock_process(second_db, tmp_path / "independent-output") as (probe, third):
                assert third == "acquired"
                assert holder.poll() is None
                assert failed.poll() is None
                assert probe.poll() is None


def test_cross_process_lock_released_after_crash(tmp_path):
    db_url = url(tmp_path / "db.sqlite")
    output = tmp_path / "output"
    with lock_process(db_url, output) as (child, result):
        assert result == "acquired"
        # Each resource must be independently held before the crash.
        with lock_process(db_url, tmp_path / "other-output") as (_, second):
            assert second.startswith("conflict: Another OmicsFlow")
            assert "SQLite database" in second
        with lock_process(url(tmp_path / "other.sqlite"), output) as (_, second):
            assert second.startswith("conflict: Another OmicsFlow")
            assert "output directory" in second
        child.kill()
        child.wait(timeout=5)
        # Probe the two resources independently after SIGKILL.
        with lock_process(db_url, tmp_path / "other-output") as (_, probe):
            assert probe == "acquired"
        with lock_process(url(tmp_path / "other.sqlite"), output) as (_, probe):
            assert probe == "acquired"


@pytest.mark.asyncio
async def test_lifespan_recovers_and_stops_bookkeeping(tmp_path, monkeypatch):
    from omicsflow.api import main

    db_url = url(tmp_path / "database.sqlite")
    output = tmp_path / "output"
    engine = create_async_engine(db_url)
    monkeypatch.setattr(database, "_engine", engine)
    monkeypatch.setattr(database, "_session_maker", None)
    monkeypatch.setattr(main, "settings", SimpleNamespace(mode="local"))
    monkeypatch.setattr(task_queue, "settings", SimpleNamespace(resolved_output_dir=lambda: output))
    await database.init_db()
    async with database.get_session_maker()() as session:
        session.add_all([Task(id=s, name=s, status=s, error_message="prior" if s == "running" else None)
                         for s in ("queued", "running", "pending", "completed", "failed", "cancelled")])
        await session.commit()

    async with main.lifespan(main.app):
        other = LifecycleLock(db_url, "local", output)
        with pytest.raises(RuntimeError, match="Another OmicsFlow"):
            other.acquire()
        async with database.get_session_maker()() as session:
            rows = {t.id: t for t in (await session.execute(select(Task))).scalars()}
            for name in ("queued", "running"):
                assert rows[name].status == "interrupted"
                assert "external process status is unknown" in rows[name].error_message
                assert rows[name].completed_at is None
            assert rows["running"].error_message.startswith("prior\n")
            for name in ("pending", "completed", "failed", "cancelled"):
                assert rows[name].status == name
            rows["pending"].status = "queued"
            await session.commit()

        started = asyncio.Event()
        async def worker():
            started.set()
            await asyncio.Event().wait()
        worker_task = asyncio.create_task(worker())
        task_queue._executions["pending"] = worker_task
        task_queue._tasks["pending"] = {"status": "queued"}
        await started.wait()
    assert worker_task.cancelled()
    assert not task_queue._tasks
    other.acquire()
    other.release()
    check_engine = create_async_engine(db_url)
    async with check_engine.connect() as conn:
        result = await conn.execute(select(Task.__table__.c.status, Task.__table__.c.error_message).where(Task.id == "pending"))
        status, message = result.one()
        assert status == "interrupted"
        assert "external process status is unknown" in message
    await check_engine.dispose()
    task_queue._executions.pop("pending", None)


@pytest.mark.asyncio
async def test_startup_failure_releases_lock(tmp_path, monkeypatch):
    from omicsflow.api import main

    db_url = url(tmp_path / "db.sqlite")
    output = tmp_path / "output"
    monkeypatch.setattr(database, "_engine", create_async_engine(db_url))
    monkeypatch.setattr(database, "_session_maker", None)
    monkeypatch.setattr(main, "settings", SimpleNamespace(mode="local"))
    monkeypatch.setattr(task_queue, "settings", SimpleNamespace(resolved_output_dir=lambda: output))
    async def fail():
        raise RuntimeError("synthetic startup failure")
    monkeypatch.setattr(main, "init_db", fail)
    with pytest.raises(RuntimeError, match="synthetic startup failure"):
        async with main.lifespan(main.app):
            pytest.fail("startup must not succeed")
    lock = LifecycleLock(db_url, "local", output)
    lock.acquire()
    lock.release()
