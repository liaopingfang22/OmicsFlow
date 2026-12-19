"""Isolated regression tests for the process-local outcome hint on task APIs."""
import multiprocessing

import pytest
import pytest_asyncio
from httpx import ASGITransport, AsyncClient
from sqlalchemy import inspect, select

from omicsflow.api import tasks as task_api
from omicsflow.api.deps import get_current_active_user
from omicsflow.api.main import app
from omicsflow.models.database import Task, User
from omicsflow.models.schemas import TaskResponse
from omicsflow.services import task_queue
from omicsflow.services.database import get_db


@pytest_asyncio.fixture
async def task_context(db_session, monkeypatch):
    owner = User(id="owner", username="owner", email="owner@example.com", hashed_password="x")
    other = User(id="other", username="other", email="other@example.com", hashed_password="x")
    task = Task(id="visible", name="visible", owner_id=owner.id, status="running", progress=37,
                error_message="saved error", output_path="saved output")
    hidden = Task(id="hidden", name="hidden", owner_id=other.id, status="running", progress=1)
    db_session.add_all([owner, other, task, hidden])
    await db_session.commit()
    await db_session.refresh(task)
    await db_session.refresh(hidden)
    monkeypatch.setattr(task_queue, "_tasks", {})

    async def override_db():
        yield db_session

    async def override_user():
        return owner

    monkeypatch.setitem(app.dependency_overrides, get_db, override_db)
    monkeypatch.setitem(app.dependency_overrides, get_current_active_user, override_user)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        yield client, db_session, task, hidden


async def responses(client, task_id):
    listing = await client.get("/api/v1/tasks/")
    detail = await client.get(f"/api/v1/tasks/{task_id}")
    status = await client.get(f"/api/v1/tasks/{task_id}/status")
    assert listing.status_code == detail.status_code == status.status_code == 200
    item = next(row for row in listing.json() if row["id"] == task_id)
    return item, detail.json(), status.json()


@pytest.mark.parametrize("database_status,marker,expected", [
    ("running", True, True),
    ("running", False, False),
    ("pending", True, False),
    ("queued", True, False),
    ("completed", True, False),
    ("failed", True, False),
    ("cancelled", True, False),
    ("interrupted", True, False),
    ("unknown", True, False),
])
async def test_three_endpoints_keep_database_status(task_context, database_status, marker, expected):
    client, session, task, _ = task_context
    task.status = database_status
    await session.commit()
    if marker:
        task_queue._tasks[task.id] = {"outcome_unconfirmed": True}
    for data in await responses(client, task.id):
        assert data["status"] == database_status
        assert data["outcome_unconfirmed"] is expected
        assert data["progress"] == 37
    status = (await client.get(f"/api/v1/tasks/{task.id}/status")).json()
    assert status["error"] == "saved error"
    assert status["output_path"] == "saved output"
    assert set(status) == {"id", "status", "progress", "started_at", "completed_at", "error",
                           "output_path", "outcome_unconfirmed"}


async def test_owner_filter_precedes_marker_lookup(task_context, monkeypatch):
    client, _, visible, hidden = task_context
    task_queue._tasks[hidden.id] = {"outcome_unconfirmed": True}
    calls = []
    real_lookup = task_api.get_task_outcome_unconfirmed
    def lookup(task_id):
        calls.append(task_id)
        return real_lookup(task_id)
    monkeypatch.setattr(task_api, "get_task_outcome_unconfirmed", lookup)
    listing = await client.get("/api/v1/tasks/")
    assert listing.status_code == 200
    assert [row["id"] for row in listing.json()] == [visible.id]
    assert (await client.get(f"/api/v1/tasks/{hidden.id}")).status_code == 404
    assert (await client.get(f"/api/v1/tasks/{hidden.id}/status")).status_code == 404
    assert (await client.get("/api/v1/tasks/missing")).status_code == 404
    assert (await client.get("/api/v1/tasks/missing/status")).status_code == 404
    assert hidden.id not in calls


async def test_response_models_do_not_mutate_orm(task_context):
    _, session, task, _ = task_context
    task_queue._tasks[task.id] = {"outcome_unconfirmed": True}
    before = {column.key: getattr(task, column.key) for column in inspect(Task).columns}
    assert "outcome_unconfirmed" not in task.__dict__
    owner = await session.get(User, task.owner_id)
    listed = await task_api.list_tasks(current_user=owner, db=session, limit=100, offset=0)
    detail = await task_api.get_task(task.id, current_user=owner, db=session)
    status = await task_api.get_task_live_status(task.id, current_user=owner, db=session)
    assert isinstance(listed[0], TaskResponse) and isinstance(detail, TaskResponse)
    assert listed[0] is not detail and listed[0] is not task
    assert listed[0].outcome_unconfirmed is detail.outcome_unconfirmed is True
    assert status["outcome_unconfirmed"] is True
    assert "outcome_unconfirmed" not in task.__dict__
    assert task not in session.dirty
    assert {column.key: getattr(task, column.key) for column in inspect(Task).columns} == before
    await session.refresh(task)
    assert {column.key: getattr(task, column.key) for column in inspect(Task).columns} == before
    assert "outcome_unconfirmed" not in inspect(Task).columns
    assert (await session.execute(select(Task.status).where(Task.id == task.id))).scalar_one() == "running"


async def test_marker_changes_are_visible_without_changing_database(task_context):
    client, session, task, _ = task_context
    for present in (False, True, False, True):
        if present:
            task_queue._tasks[task.id] = {"outcome_unconfirmed": True}
        else:
            task_queue._tasks.pop(task.id, None)
        for data in await responses(client, task.id):
            assert data["outcome_unconfirmed"] is present
            assert data["status"] == "running"
    # Simulates this worker's registry being lost at restart or cleanup.
    task_queue._tasks.clear()
    for data in await responses(client, task.id):
        assert data["outcome_unconfirmed"] is False
        assert data["status"] == "running"
    assert (await session.execute(select(Task.status).where(Task.id == task.id))).scalar_one() == "running"


def _lookup_in_fresh_process(connection, task_id):
    from omicsflow.services.task_queue import get_task_outcome_unconfirmed
    try:
        connection.send(get_task_outcome_unconfirmed(task_id))
    finally:
        connection.close()


def test_marker_is_not_shared_with_fresh_process(monkeypatch):
    monkeypatch.setattr(task_queue, "_tasks", {"visible": {"outcome_unconfirmed": True}})
    assert task_queue.get_task_outcome_unconfirmed("visible") is True
    context = multiprocessing.get_context("spawn")
    receiver, sender = context.Pipe(duplex=False)
    child = context.Process(target=_lookup_in_fresh_process, args=(sender, "visible"))
    child.start()
    sender.close()
    try:
        assert receiver.poll(15), "fresh process did not respond"
        assert receiver.recv() is False
        child.join(15)
        assert child.exitcode == 0
    finally:
        receiver.close()
        if child.is_alive():
            child.terminate()
            child.join(5)
