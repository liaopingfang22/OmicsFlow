"""Behavioral safety tests for web task submission and execution."""
import asyncio
import json
import sys
from types import SimpleNamespace

import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
from sqlalchemy.ext.asyncio import async_sessionmaker

from omicsflow.api import tasks as api
from omicsflow.api.deps import get_current_active_user
from omicsflow.models.database import Pipeline, Task, User
from omicsflow.services import database, nextflow, pipeline_catalog, task_queue
from omicsflow.services.database import get_db


@pytest.fixture(autouse=True)
def clear_tasks():
    task_queue._tasks.clear()
    yield
    task_queue._tasks.clear()


@pytest.fixture
async def setup(db_engine, tmp_path, monkeypatch):
    workflows = tmp_path / "workflows"
    workflows.mkdir()
    (workflows / "wes_workflow.nf").write_text("// test\n")
    (workflows / "main.nf").write_text("// wrong fallback\n")
    monkeypatch.setattr(pipeline_catalog, "_workflow_dir", lambda: workflows)
    monkeypatch.setattr(nextflow.NextflowService, "workflow_dir", property(lambda self: workflows))
    cfg = SimpleNamespace(nextflow_path="nextflow", singularity_enabled=False,
                          resolved_output_dir=lambda: tmp_path / "runs")
    monkeypatch.setattr(task_queue, "settings", cfg)
    monkeypatch.setattr(nextflow, "get_settings", lambda: cfg)
    sheet = tmp_path / "samples.csv"
    sheet.write_text("sample\ns1\n")
    params = {"sample_sheet": str(sheet)}
    for key in ("reference", "bt2_index", "target_bed", "dbsnp"):
        path = tmp_path / key
        path.write_text("fixture")
        params[key] = str(path)
    factory = async_sessionmaker(db_engine, expire_on_commit=False)
    async with factory() as db:
        db.add(User(id="u", username="user", email="u@example.org", hashed_password="x"))
        db.add(Pipeline(id="p", name="P", pipeline_type="wes", owner_id="u"))
        db.add(Task(id="t", name="T", owner_id="u", pipeline_id="p", status="pending",
                    input_params=params))
        await db.commit()
    app = FastAPI()
    app.include_router(api.router)
    async def db_override():
        async with factory() as db:
            yield db
    app.dependency_overrides[get_db] = db_override
    app.dependency_overrides[get_current_active_user] = lambda: SimpleNamespace(id="u")
    monkeypatch.setattr(database, "_session_maker", factory)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        yield SimpleNamespace(client=client, factory=factory, cfg=cfg, workflows=workflows, tmp=tmp_path)


async def configure_rnaseq(setup, monkeypatch):
    (setup.workflows / "rnaseq_workflow.nf").write_text("// fixture\n")
    monkeypatch.chdir(setup.tmp)
    for name in ("r1.fq", "r2.fq", "genome.fa", "genes.gtf", "tx.fa"):
        (setup.tmp / name).write_text("fixture")
    sheet = setup.tmp / "samples.tsv"
    sheet.write_text(f"sample_id\tread1\tread2\ns1\t{setup.tmp / 'r1.fq'}\t{setup.tmp / 'r2.fq'}\n")
    params = {"sample_sheet": "samples.tsv", "fastq_dir": ".", "reference": "genome.fa",
              "gtf": "genes.gtf", "transcriptome": "tx.fa"}
    async with setup.factory() as db:
        (await db.get(Pipeline, "p")).pipeline_type = "rnaseq"
        (await db.get(Task, "t")).input_params = params
        await db.commit()
    return sheet, params


@pytest.mark.parametrize("defect,expected", [
    ("bad_columns", "missing columns"),
    ("duplicate", "duplicate sample_id"),
    ("missing_sheet", "cannot read"),
    ("missing_read", "read file does not exist"),
    ("missing_reference", "params.reference"),
    ("invalid_method", "params.method"),
    ("invalid_threads", "params.threads"),
])
async def test_rnaseq_invalid_submission_does_not_claim_or_spawn(setup, monkeypatch, defect, expected):
    sheet, params = await configure_rnaseq(setup, monkeypatch)
    if defect == "bad_columns":
        sheet.write_text("sample\tread1\tread2\ns1\ta\tb\n")
    elif defect == "duplicate":
        with sheet.open("a") as handle:
            handle.write(f"s1\t{setup.tmp / 'r1.fq'}\t{setup.tmp / 'r2.fq'}\n")
    elif defect == "missing_sheet":
        sheet.unlink()
    elif defect == "missing_read":
        (setup.tmp / "r1.fq").unlink()
    elif defect == "missing_reference":
        (setup.tmp / "genome.fa").unlink()
    elif defect == "invalid_method":
        params["method"] = "unknown"
    elif defect == "invalid_threads":
        params["threads"] = 0
    async with setup.factory() as db:
        (await db.get(Task, "t")).input_params = params
        await db.commit()
    async def forbidden(*args, **kwargs):
        pytest.fail("invalid input must not enqueue or spawn")
    monkeypatch.setattr(api, "enqueue_pipeline_task", forbidden)
    monkeypatch.setattr(asyncio, "create_subprocess_exec", forbidden)
    response = await setup.client.post("/tasks/t/run")
    assert response.status_code == 400
    assert expected in response.json()["detail"]
    async with setup.factory() as db:
        task = await db.get(Task, "t")
        assert task.status == "pending" and task.started_at is None
        assert task.completed_at is None and task.input_params == params
    assert not (setup.tmp / "runs").exists()


async def test_rnaseq_valid_passes_exact_effective_params(setup, monkeypatch):
    sheet, params = await configure_rnaseq(setup, monkeypatch)
    calls = []
    async def enqueue(**kwargs):
        calls.append(kwargs)
    monkeypatch.setattr(api, "enqueue_pipeline_task", enqueue)
    response = await setup.client.post("/tasks/t/run")
    assert response.status_code == 200
    assert len(calls) == 1
    effective = calls[0]["params"]
    assert effective == {"sample_sheet": str(sheet), "fastq_dir": str(setup.tmp),
                         "reference": str(setup.tmp / "genome.fa"),
                         "gtf": str(setup.tmp / "genes.gtf"),
                         "transcriptome": str(setup.tmp / "tx.fa"),
                         "threads": 8, "method": "star_salmon"}
    async with setup.factory() as db:
        task = await db.get(Task, "t")
        assert task.status == "queued" and task.input_params == params


async def test_submission_uses_current_session_factory_after_switch(setup, monkeypatch):
    calls = []

    async def enqueue(**kwargs):
        calls.append(kwargs)

    monkeypatch.setattr(api, "enqueue_pipeline_task", enqueue)
    async with setup.factory() as db:
        original = await db.get(Task, "t")
        db.add(Task(id="t2", name="T2", owner_id="u", pipeline_id="p", status="pending",
                    input_params=dict(original.input_params)))
        await db.commit()

    first_factory = database.get_session_maker()
    assert first_factory is setup.factory
    assert (await setup.client.post("/tasks/t/run")).status_code == 200

    second_factory = async_sessionmaker(setup.factory.kw["bind"], expire_on_commit=False)
    assert second_factory is not first_factory
    monkeypatch.setattr(database, "_session_maker", second_factory)
    assert (await setup.client.post("/tasks/t2/run")).status_code == 200

    assert len(calls) == 2
    assert [call["task_id"] for call in calls] == ["t", "t2"]
    assert calls[0]["db_session_factory"] is first_factory
    assert calls[1]["db_session_factory"] is second_factory


async def test_non_rnaseq_effective_sheet_is_checked(setup, monkeypatch):
    (setup.tmp / "samples.csv").write_text("wrong_column\ns1\n")
    async def forbidden(**kwargs):
        pytest.fail("bad sample sheet must not enqueue")
    monkeypatch.setattr(api, "enqueue_pipeline_task", forbidden)
    response = await setup.client.post("/tasks/t/run")
    assert response.status_code == 400
    assert "rows[0].sample" in response.json()["detail"]
    async with setup.factory() as db:
        assert (await db.get(Task, "t")).status == "pending"


async def test_missing_contract_refuses_without_force(setup, monkeypatch):
    (setup.workflows / "atac_workflow.nf").write_text("// fixture\n")
    async with setup.factory() as db:
        (await db.get(Pipeline, "p")).pipeline_type = "atac"
        (await db.get(Task, "t")).input_params = {}
        await db.commit()
    async def forbidden(**kwargs):
        pytest.fail("unvalidated input must not enqueue")
    monkeypatch.setattr(api, "enqueue_pipeline_task", forbidden)
    response = await setup.client.post("/tasks/t/run")
    assert response.status_code == 400
    assert "without a contract" in response.json()["detail"]
    async with setup.factory() as db:
        assert (await db.get(Task, "t")).status == "pending"


async def test_contract_error_rejects_before_claim(setup, monkeypatch):
    from omicsflow.contracts import ContractError
    def fail(*args, **kwargs):
        raise ContractError("conflicting sample_sheet values")
    async def forbidden(**kwargs):
        pytest.fail("contract error must not enqueue")
    monkeypatch.setattr(api, "validate_effective_inputs", fail)
    monkeypatch.setattr(api, "enqueue_pipeline_task", forbidden)
    response = await setup.client.post("/tasks/t/run")
    assert response.status_code == 400 and "conflicting sample_sheet" in response.json()["detail"]
    async with setup.factory() as db:
        assert (await db.get(Task, "t")).status == "pending"


@pytest.mark.parametrize("kind", [None, "", "not-a-pipeline", "cnv"])
async def test_reject_unknown_or_missing_workflows(setup, kind, monkeypatch):
    async with setup.factory() as db:
        pipeline = await db.get(Pipeline, "p")
        pipeline.pipeline_type = kind
        await db.commit()
    called = []
    async def enqueue(**kwargs):
        called.append(kwargs)
    monkeypatch.setattr(api, "enqueue_pipeline_task", enqueue)
    response = await setup.client.post("/tasks/t/run")
    assert response.status_code == 400
    assert called == []
    async with setup.factory() as db:
        assert (await db.get(Task, "t")).status == "pending"


async def test_missing_pipeline_record_is_404(setup):
    async with setup.factory() as db:
        task = await db.get(Task, "t")
        task.pipeline_id = "missing"
        await db.commit()
    response = await setup.client.post("/tasks/t/run")
    assert response.status_code == 404


@pytest.mark.parametrize("existing", ["queued", "running"])
async def test_reject_in_progress_status(setup, existing, monkeypatch):
    async with setup.factory() as db:
        (await db.get(Task, "t")).status = existing
        await db.commit()
    async def forbidden(**kwargs):
        pytest.fail("duplicate enqueue")
    monkeypatch.setattr(api, "enqueue_pipeline_task", forbidden)
    response = await setup.client.post("/tasks/t/run")
    assert response.status_code == 409


async def test_concurrent_claim_only_one_enqueue(setup, monkeypatch):
    calls = []
    async def enqueue(**kwargs):
        calls.append(kwargs)
        await asyncio.sleep(0.03)
    monkeypatch.setattr(api, "enqueue_pipeline_task", enqueue)
    results = await asyncio.gather(*(setup.client.post("/tasks/t/run") for _ in range(2)))
    assert sorted(r.status_code for r in results) == [200, 409]
    assert len(calls) == 1
    assert calls[0]["pipeline_type"] == "wes"


async def test_enqueue_exception_preserves_ambiguous_claim(setup, monkeypatch):
    async def fail(**kwargs):
        raise RuntimeError("enqueue error")
    monkeypatch.setattr(api, "enqueue_pipeline_task", fail)
    response = await setup.client.post("/tasks/t/run")
    assert response.status_code == 500
    async with setup.factory() as db:
        task = await db.get(Task, "t")
        assert task.status == "queued" and task.completed_at is None
        assert task.error_message is None


@pytest.mark.parametrize("singularity", [False, True])
async def test_actual_subprocess_command_and_cwd(setup, monkeypatch, singularity):
    exe = setup.tmp / "fake-nextflow"
    exe.write_text(f"#!{sys.executable}\nimport json,os,sys\n"
                   "open('captured.json','w').write(json.dumps({'args':sys.argv[1:], 'cwd':os.getcwd()}))\n")
    exe.chmod(0o755)
    setup.cfg.nextflow_path = str(exe)
    setup.cfg.singularity_enabled = singularity
    monkeypatch.setattr(nextflow.NextflowService, "singularity_cache",
                        property(lambda self: str(setup.tmp / "cache")))
    # Report generation is irrelevant to command behavior.
    fake_report = SimpleNamespace(generate_report=lambda *args: None)
    monkeypatch.setitem(sys.modules, "omicsflow.services.report_generator", SimpleNamespace(report_generator=fake_report))
    params = {"sample_sheet": "a b;$(echo bad)", "enabled": True,
              "disabled": False, "empty": None, "count": 2}
    await set_db_status(setup, "queued")
    task_queue._tasks["t"] = {"status": "queued", "progress": 0, "log_lines": []}
    await task_queue._execute_pipeline("t", "wes", params, setup.factory)
    run_dir = setup.tmp / "runs" / "t"
    captured = json.loads((run_dir / "captured.json").read_text())
    args = captured["args"]
    assert captured["cwd"] == str(run_dir)
    assert args[0:2] == ["run", str(setup.workflows / "wes_workflow.nf")]
    assert args[args.index("-w") + 1] == str(run_dir / "work")
    assert args[args.index("--sample_sheet") + 1] == "a b;$(echo bad)"
    assert "--enabled" in args and "--disabled" not in args and "--empty" not in args
    assert args[args.index("--count") + 1] == "2"
    assert ("-with-singularity" in args) == singularity
    assert ("-singularity-cache" in args) == singularity
    async with setup.factory() as db:
        task = await db.get(Task, "t")
        assert task.status == "completed" and task.completed_at is not None


@pytest.mark.parametrize("failure", ["missing", "mkdir", "build", "spawn", "fallback", "hpc"])
async def test_startup_failure_persisted(setup, monkeypatch, failure):
    if failure == "missing":
        (setup.workflows / "wes_workflow.nf").unlink()
    elif failure == "mkdir":
        path = setup.tmp / "blocked"
        path.write_text("not a directory")
        setup.cfg.resolved_output_dir = lambda: path
    elif failure == "build":
        def fail(*a, **kw):
            raise RuntimeError("build failed")
        monkeypatch.setattr(task_queue.nextflow_service, "build_command", fail)
    elif failure == "spawn":
        setup.cfg.nextflow_path = str(setup.tmp / "not-installed")
    elif failure == "fallback":
        monkeypatch.setattr(task_queue.nextflow_service, "build_command",
                            lambda *a, **kw: ["nextflow", "run", str(setup.workflows / "main.nf")])
    elif failure == "hpc":
        setup.cfg.hpc_enabled = True
    await set_db_status(setup, "queued")
    task_queue._tasks["t"] = {"status": "queued", "progress": 0, "log_lines": []}
    await task_queue._execute_pipeline("t", "wes", {}, setup.factory)
    assert task_queue._tasks["t"]["status"] == "failed"
    async with setup.factory() as db:
        task = await db.get(Task, "t")
        assert task.status == "failed" and task.error_message and task.completed_at is not None


@pytest.mark.parametrize("task_id", ["../escape", "..", "/tmp/escape", ""])
async def test_queue_rejects_unsafe_task_ids(task_id):
    with pytest.raises(ValueError, match="Invalid task id"):
        await task_queue.enqueue_pipeline_task(task_id, "wes", {})


async def test_queue_rejects_unknown_pipeline(setup):
    with pytest.raises(ValueError, match="Unknown pipeline"):
        await task_queue.enqueue_pipeline_task("t", "bogus", {})
    assert "t" not in task_queue._tasks


async def test_queue_rejects_duplicate_in_memory(monkeypatch):
    task_queue._tasks["t"] = {"status": "running"}
    with pytest.raises(ValueError, match="already in progress"):
        await task_queue.enqueue_pipeline_task("t", "wes", {})
    assert task_queue._tasks["t"]["status"] == "running"


async def set_db_status(setup, status):
    async with setup.factory() as db:
        (await db.get(Task, "t")).status = status
        await db.commit()


async def test_cancel_pending_and_queued_without_launch(setup):
    response = await setup.client.delete("/tasks/t")
    assert response.status_code == 204
    async with setup.factory() as db:
        assert (await db.get(Task, "t")).status == "cancelled"

    await set_db_status(setup, "queued")
    task_queue._tasks["t"] = {"status": "queued", "progress": 0, "log_lines": []}
    response = await setup.client.delete("/tasks/t")
    assert response.status_code == 204
    await task_queue._execute_pipeline("t", "wes", {}, setup.factory)
    assert task_queue._tasks["t"]["status"] == "cancelled"
    assert not (setup.tmp / "runs" / "t").exists()
    async with setup.factory() as db:
        assert (await db.get(Task, "t")).status == "cancelled"


@pytest.mark.parametrize("status,local", [("running", None), ("queued", None),
                                         ("running", {"status": "running"})])
async def test_cancel_unowned_or_missing_handle_conflicts(setup, status, local):
    await set_db_status(setup, status)
    if local:
        task_queue._tasks["t"] = local
    # A malicious or stale PID file must not be inspected or signalled.
    directory = setup.tmp / "runs" / "t"
    directory.mkdir(parents=True)
    (directory / ".nextflow.pid").write_text("1")
    response = await setup.client.delete("/tasks/t")
    assert response.status_code == 409
    assert "could not be confirmed" in response.json()["detail"]
    async with setup.factory() as db:
        assert (await db.get(Task, "t")).status == status


@pytest.mark.parametrize("status", ["completed", "failed"])
async def test_cancel_finished_task_conflicts(setup, status):
    await set_db_status(setup, status)
    response = await setup.client.delete("/tasks/t")
    assert response.status_code == 409
    async with setup.factory() as db:
        assert (await db.get(Task, "t")).status == status


async def wait_for_path(path):
    async def poll():
        while not path.exists():
            await asyncio.sleep(0.01)
    await asyncio.wait_for(poll(), 5)


async def test_cancel_real_child_waits_and_preserves_cancelled(setup, monkeypatch):
    exe = setup.tmp / "fake-nextflow"
    exe.write_text(f"#!{sys.executable}\n"
                   "import pathlib,signal,sys,time\n"
                   "signal.signal(signal.SIGTERM, lambda *args: sys.exit(0))\n"
                   "pathlib.Path('ready').touch()\n"
                   "while True: time.sleep(.01)\n")
    exe.chmod(0o755)
    setup.cfg.nextflow_path = str(exe)
    await set_db_status(setup, "queued")
    task_queue._tasks["t"] = {"status": "queued", "progress": 0, "log_lines": []}
    execution = asyncio.create_task(task_queue._execute_pipeline("t", "wes", {}, setup.factory))
    try:
        await wait_for_path(setup.tmp / "runs" / "t" / "ready")
        process = task_queue._processes["t"]
        response = await setup.client.delete("/tasks/t")
        assert response.status_code == 204
        assert process.returncode == 0
        await asyncio.wait_for(execution, 5)
        assert task_queue._tasks["t"]["status"] == "cancelled"
        assert "t" not in task_queue._processes
        async with setup.factory() as db:
            task = await db.get(Task, "t")
            assert task.status == "cancelled" and task.completed_at is not None
    finally:
        process = task_queue._processes.get("t")
        if process and process.returncode is None:
            process.kill()
            await process.wait()
        await asyncio.wait_for(execution, 5)


async def test_cancel_timeout_does_not_claim_success(setup, monkeypatch):
    exe = setup.tmp / "fake-nextflow"
    exe.write_text(f"#!{sys.executable}\n"
                   "import pathlib,signal,time\n"
                   "signal.signal(signal.SIGTERM, signal.SIG_IGN)\n"
                   "pathlib.Path('ready').touch()\n"
                   "while True: time.sleep(.01)\n")
    exe.chmod(0o755)
    setup.cfg.nextflow_path = str(exe)
    monkeypatch.setattr(task_queue, "CANCEL_TIMEOUT_SECONDS", 0.05)
    await set_db_status(setup, "queued")
    task_queue._tasks["t"] = {"status": "queued", "progress": 0, "log_lines": []}
    execution = asyncio.create_task(task_queue._execute_pipeline("t", "wes", {}, setup.factory))
    try:
        await wait_for_path(setup.tmp / "runs" / "t" / "ready")
        process = task_queue._processes["t"]
        response = await setup.client.delete("/tasks/t")
        assert response.status_code == 409
        assert process.returncode is None
        assert task_queue._tasks["t"]["status"] == "running"
        async with setup.factory() as db:
            assert (await db.get(Task, "t")).status == "running"
    finally:
        process = task_queue._processes.get("t")
        if process and process.returncode is None:
            process.kill()
            await process.wait()
        await asyncio.wait_for(execution, 5)


async def test_cancel_signal_failure_and_already_exited(setup):
    class Process:
        returncode = None
        def terminate(self):
            raise PermissionError("denied")
    process = Process()
    task_queue._tasks["t"] = {"status": "running"}
    task_queue._processes["t"] = process
    await set_db_status(setup, "running")
    try:
        assert (await setup.client.delete("/tasks/t")).status_code == 409
        assert task_queue._tasks["t"]["status"] == "running"
        process.returncode = 0
        assert (await setup.client.delete("/tasks/t")).status_code == 409
        async with setup.factory() as db:
            assert (await db.get(Task, "t")).status == "running"
    finally:
        task_queue._processes.pop("t", None)


async def test_cancel_waits_for_subprocess_creation(setup, monkeypatch):
    original_spawn = asyncio.create_subprocess_exec
    entered, release = asyncio.Event(), asyncio.Event()
    async def delayed_spawn(*args, **kwargs):
        entered.set()
        await release.wait()
        return await original_spawn(*args, **kwargs)
    exe = setup.tmp / "fake-nextflow"
    exe.write_text(f"#!{sys.executable}\nimport time\ntime.sleep(30)\n")
    exe.chmod(0o755)
    setup.cfg.nextflow_path = str(exe)
    monkeypatch.setattr(task_queue.asyncio, "create_subprocess_exec", delayed_spawn)
    await set_db_status(setup, "queued")
    task_queue._tasks["t"] = {"status": "queued", "progress": 0, "log_lines": []}
    execution = asyncio.create_task(task_queue._execute_pipeline("t", "wes", {}, setup.factory))
    cancellation = None
    try:
        await asyncio.wait_for(entered.wait(), 5)
        cancellation = asyncio.create_task(setup.client.delete("/tasks/t"))
        await asyncio.sleep(0.01)
        assert not cancellation.done()
        release.set()
        assert (await asyncio.wait_for(cancellation, 5)).status_code == 204
        await asyncio.wait_for(execution, 5)
        assert task_queue._tasks["t"]["status"] == "cancelled"
    finally:
        release.set()
        process = task_queue._processes.get("t")
        if process and process.returncode is None:
            process.kill()
            await process.wait()
        if cancellation:
            await asyncio.gather(cancellation, return_exceptions=True)
        await asyncio.wait_for(execution, 5)


async def test_database_cancelled_not_overwritten_by_executor(setup):
    exe = setup.tmp / "fake-nextflow"
    exe.write_text(f"#!{sys.executable}\npass\n")
    exe.chmod(0o755)
    setup.cfg.nextflow_path = str(exe)
    await set_db_status(setup, "cancelled")
    task_queue._tasks["t"] = {"status": "queued", "progress": 0, "log_lines": []}
    await task_queue._execute_pipeline("t", "wes", {}, setup.factory)
    assert task_queue._tasks["t"]["status"] == "queued"
    assert not (setup.tmp / "runs" / "t").exists()
    async with setup.factory() as db:
        assert (await db.get(Task, "t")).status == "cancelled"


async def test_active_execution_blocks_restart_after_cancel(setup):
    event = asyncio.Event()
    execution = asyncio.create_task(event.wait())
    task_queue._executions["t"] = execution
    task_queue._tasks["t"] = {"status": "cancelled"}
    await set_db_status(setup, "cancelled")
    try:
        assert (await setup.client.post("/tasks/t/run")).status_code == 409
        with pytest.raises(ValueError, match="already in progress"):
            await task_queue.enqueue_pipeline_task("t", "wes", {})
    finally:
        event.set()
        await execution
        task_queue._executions.pop("t", None)


async def test_pending_cancel_does_not_cancel_concurrent_claim(setup, monkeypatch):
    # Simulate another request claiming the row after this request reads it.
    real_execute = None
    async def race(db, statement, *args, **kwargs):
        nonlocal real_execute
        if getattr(statement, "is_update", False):
            await set_db_status(setup, "queued")
        return await real_execute(db, statement, *args, **kwargs)
    from sqlalchemy.ext.asyncio import AsyncSession
    real_execute = AsyncSession.execute
    monkeypatch.setattr(AsyncSession, "execute", race)
    response = await setup.client.delete("/tasks/t")
    assert response.status_code == 409
    async with setup.factory() as db:
        assert (await db.get(Task, "t")).status == "queued"


@pytest.mark.parametrize("state", ["interrupted", "unknown", "failed", "completed", "cancelled", "unexpected"])
async def test_no_retry_without_attempt_record(setup, monkeypatch, state):
    await set_db_status(setup, state)
    async def forbidden(**kwargs):
        pytest.fail("must not re-enqueue an existing attempt")
    monkeypatch.setattr(api, "enqueue_pipeline_task", forbidden)
    assert (await setup.client.post("/tasks/t/run")).status_code == 409
    async with setup.factory() as db:
        assert (await db.get(Task, "t")).status == state


async def test_http_owner_and_restart_persistent_status_logs(setup):
    run_dir = setup.tmp / "runs" / "t"
    run_dir.mkdir(parents=True)
    log = run_dir / "task.log"
    log.write_text("first\nsecond\n", encoding="utf-8")
    async with setup.factory() as db:
        task = await db.get(Task, "t")
        task.status, task.progress, task.log_path = "interrupted", 31, str(log)
        await db.commit()
    task_queue._tasks.clear()  # simulate a new worker
    assert (await setup.client.get("/tasks/t/status")).json()["status"] == "interrupted"
    assert (await setup.client.get("/tasks/t/logs?since=1")).json()["logs"] == ["second"]
    assert (await setup.client.get("/tasks/t/logs?since=-1")).status_code == 422
    setup.client._transport.app.dependency_overrides[get_current_active_user] = lambda: SimpleNamespace(id="other")
    for endpoint in ("status", "logs"):
        assert (await setup.client.get(f"/tasks/t/{endpoint}")).status_code == 404
        assert (await setup.client.get(f"/tasks/missing/{endpoint}")).status_code == 404


async def test_untrusted_persisted_log_path_is_not_read(setup):
    outside = setup.tmp / "outside"
    outside.write_text("private")
    async with setup.factory() as db:
        (await db.get(Task, "t")).log_path = str(outside)
        await db.commit()
    assert (await setup.client.get("/tasks/t/logs")).json()["logs"] == []


@pytest.mark.parametrize("terminal", ["completed", "failed", "cancelled", "interrupted", "unknown"])
async def test_executor_terminal_update_does_not_overwrite_other_state(setup, monkeypatch, terminal):
    exe = setup.tmp / "fake-nextflow"
    exe.write_text(f"#!{sys.executable}\nimport pathlib,time\npathlib.Path('ready').touch()\ntime.sleep(.2)\n")
    exe.chmod(0o755)
    setup.cfg.nextflow_path = str(exe)
    await set_db_status(setup, "queued")
    task_queue._tasks["t"] = {"status": "queued", "progress": 0, "log_lines": []}
    execution = asyncio.create_task(task_queue._execute_pipeline("t", "wes", {}, setup.factory))
    await wait_for_path(setup.tmp / "runs" / "t" / "ready")
    async with setup.factory() as db:
        assert (await db.get(Task, "t")).status == "running"
    await set_db_status(setup, terminal)
    await asyncio.wait_for(execution, 5)
    async with setup.factory() as db:
        assert (await db.get(Task, "t")).status == terminal


async def test_cancel_during_running_db_claim_cannot_claim_stopped(setup, monkeypatch):
    await set_db_status(setup, "queued")
    task_queue._tasks["t"] = {"status": "queued", "progress": 0, "log_lines": []}
    entered, release = asyncio.Event(), asyncio.Event()
    original = task_queue._transition
    async def delayed(factory, task_id, expected, **values):
        if values.get("status") == "running":
            entered.set()
            await release.wait()
        return await original(factory, task_id, expected, **values)
    monkeypatch.setattr(task_queue, "_transition", delayed)
    execution = asyncio.create_task(task_queue._execute_pipeline("t", "wes", {}, setup.factory))
    try:
        await asyncio.wait_for(entered.wait(), 5)
        assert (await setup.client.delete("/tasks/t")).status_code == 409
        async with setup.factory() as db:
            assert (await db.get(Task, "t")).status == "queued"
    finally:
        release.set()
        await asyncio.wait_for(execution, 5)


async def test_running_claim_failure_never_spawns(setup, monkeypatch):
    await set_db_status(setup, "queued")
    task_queue._tasks["t"] = {"status": "queued", "progress": 0, "log_lines": []}
    async def fail(*args, **kwargs):
        raise RuntimeError("database unavailable")
    async def no_spawn(*args, **kwargs):
        pytest.fail("unconfirmed claim must not launch")
    monkeypatch.setattr(task_queue, "_transition", fail)
    monkeypatch.setattr(task_queue.asyncio, "create_subprocess_exec", no_spawn)
    await task_queue._execute_pipeline("t", "wes", {}, setup.factory)
    async with setup.factory() as db:
        assert (await db.get(Task, "t")).status == "queued"


async def test_logs_written_by_executor_survive_registry_loss(setup):
    exe = setup.tmp / "fake-nextflow"
    exe.write_text(f"#!{sys.executable}\nprint('safe synthetic output')\n")
    exe.chmod(0o755)
    setup.cfg.nextflow_path = str(exe)
    await set_db_status(setup, "queued")
    task_queue._tasks["t"] = {"status": "queued", "progress": 0, "log_lines": []}
    await task_queue._execute_pipeline("t", "wes", {}, setup.factory)
    task_queue._tasks.clear()
    assert (await setup.client.get("/tasks/t/status")).json()["status"] == "completed"
    assert "safe synthetic output" in (await setup.client.get("/tasks/t/logs")).json()["logs"]


async def test_child_read_failure_does_not_claim_stopped(setup, monkeypatch):
    class BrokenStream:
        def __aiter__(self):
            raise OSError("stream error")
    class Child:
        stdout = BrokenStream()
        returncode = None
    child = Child()
    async def spawn(*args, **kwargs):
        return child
    monkeypatch.setattr(task_queue.asyncio, "create_subprocess_exec", spawn)
    await set_db_status(setup, "queued")
    task_queue._tasks["t"] = {"status": "queued", "progress": 0, "log_lines": []}
    try:
        await task_queue._execute_pipeline("t", "wes", {}, setup.factory)
        async with setup.factory() as db:
            task = await db.get(Task, "t")
            assert task.status == "interrupted" and task.completed_at is None
        assert task_queue._processes["t"] is child
        assert (await setup.client.post("/tasks/t/run")).status_code == 409
    finally:
        task_queue._processes.pop("t", None)


@pytest.fixture
def notification_observer(setup, monkeypatch):
    """Observe each notification from a fresh, independent database session."""
    from omicsflow.services import websocket

    events = []
    manager = websocket.get_ws_manager()

    async def observe_task(task_id, payload):
        async with setup.factory() as db:
            row = await db.get(Task, task_id)
            events.append(("task", task_id, dict(payload), row.status,
                           row.completed_at, row.error_message))

    async def observe_global(event_type, payload):
        async with setup.factory() as db:
            row = await db.get(Task, payload["task_id"])
            events.append(("global", event_type, dict(payload), row.status,
                           row.completed_at, row.error_message))

    monkeypatch.setattr(manager, "send_task_update", observe_task)
    monkeypatch.setattr(manager, "send_global_update", observe_global)
    return events


def synthetic_child(setup, body):
    executable = setup.tmp / "controlled-nextflow"
    executable.write_text(f"#!{sys.executable}\n" + body, encoding="utf-8")
    executable.chmod(0o755)
    setup.cfg.nextflow_path = str(executable)


async def start_synthetic_execution(setup):
    await set_db_status(setup, "queued")
    task_queue._tasks["t"] = {"status": "queued", "progress": 0, "log_lines": []}
    return asyncio.create_task(task_queue._execute_pipeline("t", "wes", {}, setup.factory))


async def cleanup_synthetic_execution(execution):
    process = task_queue._processes.get("t")
    if process and process.returncode is None:
        process.kill()
        await process.wait()
    await asyncio.wait_for(execution, 5)
    task_queue._processes.pop("t", None)


@pytest.mark.parametrize("returncode,terminal", [(0, "completed"), (7, "failed")])
async def test_notifications_observe_committed_terminal_state(
        setup, monkeypatch, notification_observer, returncode, terminal):
    synthetic_child(setup, f"import sys\nsys.exit({returncode})\n")
    fake_report = SimpleNamespace(generate_report=lambda *args: None)
    monkeypatch.setitem(sys.modules, "omicsflow.services.report_generator",
                        SimpleNamespace(report_generator=fake_report))
    execution = await start_synthetic_execution(setup)
    await asyncio.wait_for(execution, 5)

    assert [event[0] for event in notification_observer] == ["task", "global"]
    for kind, name, payload, db_status, completed_at, error in notification_observer:
        assert payload["status"] == terminal == db_status
        assert completed_at is not None
        if kind == "task":
            assert name == "t"
            assert payload.get("error") == error
        else:
            assert name == "task_completed" and payload["task_id"] == "t"
    async with setup.factory() as db:
        row = await db.get(Task, "t")
        assert row.status == terminal and row.completed_at is not None


@pytest.mark.parametrize("external_status", ["interrupted", "cancelled"])
@pytest.mark.parametrize("returncode", [0, 7])
async def test_stale_executor_never_notifies_or_overwrites_external_terminal(
        setup, notification_observer, external_status, returncode):
    synthetic_child(setup, "import pathlib,time,sys\n"
                    "pathlib.Path('ready').touch()\n"
                    "while not pathlib.Path('release').exists(): time.sleep(.01)\n"
                    f"sys.exit({returncode})\n")
    execution = await start_synthetic_execution(setup)
    run_dir = setup.tmp / "runs" / "t"
    try:
        await wait_for_path(run_dir / "ready")
        async with setup.factory() as db:
            assert (await db.get(Task, "t")).status == "running"
        await set_db_status(setup, external_status)
        (run_dir / "release").touch()
        await asyncio.wait_for(execution, 5)
        async with setup.factory() as db:
            assert (await db.get(Task, "t")).status == external_status
        assert notification_observer == []
    finally:
        await cleanup_synthetic_execution(execution)


@pytest.mark.parametrize("returncode,terminal", [(0, "completed"), (7, "failed")])
async def test_terminal_commit_exception_suppresses_notifications_and_success_claim(
        setup, monkeypatch, notification_observer, caplog, returncode, terminal):
    from sqlalchemy import select
    from sqlalchemy.ext.asyncio import AsyncSession

    synthetic_child(setup, f"import sys\nsys.exit({returncode})\n")
    real_commit = AsyncSession.commit
    failures = []

    async def fail_terminal_commit(session):
        status = (await session.execute(select(Task.status).where(Task.id == "t"))).scalar_one_or_none()
        if status == terminal:
            failures.append(status)
            raise RuntimeError("synthetic terminal commit failure")
        await real_commit(session)

    await set_db_status(setup, "queued")
    task_queue._tasks["t"] = {"status": "queued", "progress": 0, "log_lines": []}
    monkeypatch.setattr(AsyncSession, "commit", fail_terminal_commit)
    await asyncio.wait_for(task_queue._execute_pipeline("t", "wes", {}, setup.factory), 5)
    assert failures == [terminal]
    async with setup.factory() as db:
        row = await db.get(Task, "t")
        assert row.status == "running" and row.completed_at is None
    assert notification_observer == []
    assert "Failed to persist task outcome" in caplog.text
    response = await setup.client.get("/tasks/t/status")
    assert response.status_code == 200
    assert response.json()["status"] == "running"
    assert response.json()["completed_at"] is None


async def test_interrupted_real_child_never_emits_global_completion(setup, notification_observer):
    synthetic_child(setup, "import os,time\nos.write(1, b'\\xff\\n')\ntime.sleep(30)\n")
    execution = await start_synthetic_execution(setup)
    try:
        await asyncio.wait_for(execution, 5)
        async with setup.factory() as db:
            row = await db.get(Task, "t")
            assert row.status == "interrupted" and row.completed_at is None
        assert not any(event[0] == "global" and event[1] == "task_completed"
                       for event in notification_observer)
        for kind, name, payload, db_status, completed_at, error in notification_observer:
            assert payload["status"] == db_status == "interrupted"
            assert completed_at is None
    finally:
        await cleanup_synthetic_execution(execution)


async def test_cancelled_execution_cannot_notify_before_cancel_commit(
        setup, monkeypatch, notification_observer):
    from sqlalchemy import select
    from sqlalchemy.ext.asyncio import AsyncSession

    synthetic_child(setup, "import pathlib,signal,sys,time\n"
                    "signal.signal(signal.SIGTERM, lambda *args: sys.exit(0))\n"
                    "pathlib.Path('ready').touch()\n"
                    "while True: time.sleep(.01)\n")
    execution = await start_synthetic_execution(setup)
    commit_entered, release_commit = asyncio.Event(), asyncio.Event()
    real_commit = AsyncSession.commit
    cancellation = None

    async def delayed_cancel_commit(session):
        status = (await session.execute(select(Task.status).where(Task.id == "t"))).scalar_one_or_none()
        if status == "cancelled":
            commit_entered.set()
            await release_commit.wait()
        await real_commit(session)

    try:
        await wait_for_path(setup.tmp / "runs" / "t" / "ready")
        monkeypatch.setattr(AsyncSession, "commit", delayed_cancel_commit)
        cancellation = asyncio.create_task(setup.client.delete("/tasks/t"))
        await asyncio.wait_for(commit_entered.wait(), 5)
        await asyncio.wait_for(asyncio.shield(execution), 5)
        async with setup.factory() as db:
            assert (await db.get(Task, "t")).status == "running"
        assert notification_observer == []
        release_commit.set()
        assert (await asyncio.wait_for(cancellation, 5)).status_code == 204
        async with setup.factory() as db:
            assert (await db.get(Task, "t")).status == "cancelled"
        for kind, name, payload, db_status, completed_at, error in notification_observer:
            assert payload["status"] == db_status == "cancelled"
            assert completed_at is not None
    finally:
        release_commit.set()
        if cancellation is not None:
            await asyncio.gather(cancellation, return_exceptions=True)
        await cleanup_synthetic_execution(execution)
