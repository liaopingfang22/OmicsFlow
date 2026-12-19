"""Regression tests for the low-level correctness fixes.

Each test here corresponds to a defect that was live in the codebase, and each
one is written so that reverting the fix makes it fail. Where a test guards a
security property (command injection, auth gate) the negative case is asserted
explicitly rather than implied.
"""
from __future__ import annotations

import ast
import inspect
from pathlib import Path

import pytest

SRC = Path(__file__).resolve().parents[1] / "src" / "omicsflow"


# ---------------------------------------------------------------------------
# Blocking calls inside async functions
#
# ``process.wait()`` / ``subprocess.run`` inside an ``async def`` stops the
# whole event loop: health checks, task polling and the UI all freeze for the
# duration of a genomics run. These are the specific call sites that matter.
# ---------------------------------------------------------------------------

BLOCKING = {
    "wait",
    "communicate",
    "check_output",
    "check_call",
    "run",
    "Popen",
}


def _async_functions(path: Path):
    tree = ast.parse(path.read_text(encoding="utf-8"))
    for node in ast.walk(tree):
        if isinstance(node, ast.AsyncFunctionDef):
            yield node


def _blocking_calls_in(node):
    for sub in ast.walk(node):
        if not isinstance(sub, ast.Call):
            continue
        fn = sub.func
        if isinstance(fn, ast.Attribute):
            # asyncio.subprocess helpers are fine; plain subprocess/os are not.
            if isinstance(fn.value, ast.Name) and fn.value.id == "asyncio":
                continue
            name = fn.attr
        elif isinstance(fn, ast.Name):
            name = fn.id
        else:
            continue
        if name in BLOCKING:
            # ``asyncio.to_thread(...)`` wraps the blocking part deliberately.
            yield sub.lineno, name


def test_nextflow_run_does_not_block_the_event_loop():
    """The main pipeline launch must not call a blocking wait directly."""
    path = SRC / "services" / "nextflow.py"
    offenders = []
    for fn in _async_functions(path):
        for lineno, name in _blocking_calls_in(fn):
            offenders.append(f"{path.name}:{lineno} {fn.name}() -> {name}()")
    assert not offenders, (
        "blocking call inside an async function (freezes the event loop):\n  "
        + "\n  ".join(offenders)
    )


def test_nextflow_delegates_the_wait_to_a_thread():
    """The fix has to be *present*, not merely the offending call removed."""
    path = SRC / "services" / "nextflow.py"
    source = path.read_text(encoding="utf-8")
    assert "asyncio.to_thread" in source, (
        "run_workflow must offload the blocking child wait via asyncio.to_thread"
    )
    assert "_spawn_and_wait" in source


# ---------------------------------------------------------------------------
# Command injection
# ---------------------------------------------------------------------------


def test_no_shell_string_interpolation_in_source():
    """``os.system(f"...{var}")`` is a command-injection sink.

    Scanned across the whole package rather than one file: the defect was a
    single call site, but the rule should hold everywhere.
    """
    offenders = []
    for path in SRC.rglob("*.py"):
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if not isinstance(node, ast.Call):
                continue
            fn = node.func
            if isinstance(fn, ast.Attribute) and fn.attr in ("system", "popen"):
                if isinstance(fn.value, ast.Name) and fn.value.id == "os":
                    offenders.append(f"{path.relative_to(SRC)}:{node.lineno}")
            # shell=True with an f-string argv is equally unsafe
            for kw in node.keywords:
                if kw.arg == "shell" and isinstance(kw.value, ast.Constant) and kw.value.value is True:
                    offenders.append(f"{path.relative_to(SRC)}:{node.lineno} (shell=True)")
    assert not offenders, f"shell-injection sinks: {offenders}"


@pytest.mark.parametrize("registered,stale_pid", [(False, False), (True, False), (True, True)])
def test_cancel_untracked_task_neither_signals_nor_claims_success(
    tmp_path, monkeypatch, registered, stale_pid
):
    """Unknown processes cannot be cancelled via PID files or CLI fallbacks."""
    import asyncio
    import os
    import subprocess
    from types import SimpleNamespace
    from unittest.mock import Mock

    from omicsflow.services import task_queue

    # Keep shell metacharacters in the caller-supplied ID: no fallback may
    # execute them, or even invoke a supposedly safe external stop command.
    task_id = "x; touch should-not-run"
    task = {"status": task_queue.TaskStatus.RUNNING}
    monkeypatch.setattr(task_queue, "_tasks", {task_id: task} if registered else {})
    monkeypatch.setattr(task_queue, "_processes", {})
    monkeypatch.setattr(task_queue, "_starting", {})
    monkeypatch.setattr(task_queue, "_cancellations", {})
    monkeypatch.setattr(
        task_queue, "settings", SimpleNamespace(resolved_output_dir=lambda: str(tmp_path))
    )
    task_dir = tmp_path / task_id
    task_dir.mkdir()
    if stale_pid:
        (task_dir / ".nextflow.pid").write_text("12345")

    with monkeypatch.context() as patch:
        kill = Mock()
        killpg = Mock()
        run = Mock()
        popen = Mock()
        system = Mock()
        patch.setattr(os, "kill", kill)
        patch.setattr(os, "killpg", killpg)
        patch.setattr(os, "system", system)
        patch.setattr(subprocess, "run", run)
        patch.setattr(subprocess, "Popen", popen)
        assert asyncio.run(task_queue.cancel_task(task_id)) is False
        for call in (kill, killpg, run, popen, system):
            call.assert_not_called()
    if registered:
        assert task == {"status": task_queue.TaskStatus.RUNNING}
    else:
        assert task_queue._tasks == {}


# ---------------------------------------------------------------------------
# Mode-aware authentication
# ---------------------------------------------------------------------------


@pytest.fixture
def build_mode_app(monkeypatch):
    """Isolate mode settings and build the actual routers without app lifespan."""
    from fastapi import FastAPI
    from omicsflow.api import api_router
    from omicsflow.config import get_settings

    def build(mode):
        monkeypatch.setenv("OMICSFLOW_MODE", mode)
        get_settings.cache_clear()
        app = FastAPI()
        app.include_router(api_router, prefix="/api/v1")
        return app

    yield build
    get_settings.cache_clear()


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["server", "hpc"])
async def test_agent_endpoints_reject_anonymous_when_shared(build_mode_app, monkeypatch, mode):
    """Anonymous requests must be rejected without even creating a DB session."""
    from httpx import ASGITransport, AsyncClient
    from omicsflow.services import database

    def unexpected_db():
        pytest.fail("anonymous shared-mode request resolved the database")

    monkeypatch.setattr(database, "get_session_maker", unexpected_db)
    app = build_mode_app(mode)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as client:
        for path, payload in (
            ("/api/v1/agents/intake", {"fastq_files": []}),
            ("/api/v1/agents/advise", {"assay": "rnaseq"}),
            ("/api/v1/ecosystem/rebuild", None),
        ):
            resp = await client.post(path, json=payload) if payload is not None else await client.post(path)
            assert resp.status_code == 401, f"{path} returned {resp.status_code} without credentials"
            assert resp.headers["www-authenticate"] == "Bearer"


@pytest.mark.asyncio
async def test_agent_endpoints_allow_anonymous_in_local_mode(build_mode_app):
    """A single-user workstation install must not require a token."""
    from httpx import ASGITransport, AsyncClient
    from omicsflow.services.database import get_db

    app = build_mode_app("local")

    async def fake_db():
        yield None

    app.dependency_overrides[get_db] = fake_db
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as client:
        resp = await client.post("/api/v1/ecosystem/rebuild")
        assert resp.status_code == 200, f"local mode rejected an anonymous local call: {resp.status_code}"


@pytest.mark.asyncio
@pytest.mark.parametrize("identity,active,expected", [
    (None, None, 401),
    ("missing", None, 401),
    ("user", False, 401),
    ("user", True, 200),
])
async def test_shared_auth_still_checks_token_and_user(build_mode_app, monkeypatch, identity, active, expected):
    """Credentials still require a valid token and an active database user."""
    from types import SimpleNamespace
    from fastapi import Depends
    from httpx import ASGITransport, AsyncClient
    from omicsflow.api import deps
    from omicsflow.services.database import get_db

    app = build_mode_app("server")
    calls = []

    class FakeDB:
        async def execute(self, query):
            calls.append(query)
            user = None if active is None else SimpleNamespace(username="user", is_active=active)
            return SimpleNamespace(scalar_one_or_none=lambda: user)

    async def fake_db():
        yield FakeDB()

    app.dependency_overrides[get_db] = fake_db
    monkeypatch.setattr(deps, "decode_access_token", lambda token: identity)

    @app.get("/test-auth")
    async def protected(user=Depends(deps.require_user_when_shared)):
        return {"user": user.username}

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as client:
        resp = await client.get("/test-auth", headers={"Authorization": "Bearer test-token"})
    assert resp.status_code == expected
    assert len(calls) == (0 if identity is None else 1)
    if expected == 200:
        assert resp.json() == {"user": "user"}


# ---------------------------------------------------------------------------
# bcrypt must not run on the event loop
#
# bcrypt is intentionally slow (~350 ms measured). Called directly from an
# ``async def`` it freezes the loop for that whole time, so concurrent logins
# serialise and every other request waits behind them.
# ---------------------------------------------------------------------------


def test_auth_endpoints_use_the_async_password_helpers():
    """The login/register endpoints must call the threaded wrappers."""
    path = SRC / "api" / "auth.py"
    src = path.read_text(encoding="utf-8")

    # every call site inside an async endpoint should be the _async variant
    tree = ast.parse(src)
    offenders = []
    for fn in ast.walk(tree):
        if not isinstance(fn, ast.AsyncFunctionDef):
            continue
        for sub in ast.walk(fn):
            if isinstance(sub, ast.Call) and isinstance(sub.func, ast.Name):
                if sub.func.id in ("verify_password", "get_password_hash"):
                    offenders.append(f"auth.py:{sub.lineno} {fn.name}() -> {sub.func.id}()")
    assert not offenders, (
        "blocking bcrypt call inside an async endpoint (freezes the loop):\n  "
        + "\n  ".join(offenders)
    )


@pytest.mark.asyncio
async def test_password_verification_does_not_stall_the_event_loop():
    """Measured directly: the loop must stay responsive during a verify."""
    import asyncio
    import time

    from omicsflow.services.auth import get_password_hash, verify_password_async

    hashed = get_password_hash("pw123456")

    gaps: list[float] = []
    stop = asyncio.Event()

    async def heartbeat():
        last = time.perf_counter()
        while not stop.is_set():
            await asyncio.sleep(0.02)
            now = time.perf_counter()
            gaps.append((now - last) * 1000)
            last = now

    hb = asyncio.create_task(heartbeat())
    await asyncio.sleep(0)
    await asyncio.gather(*[verify_password_async("pw123456", hashed) for _ in range(3)])
    stop.set()
    await hb

    # A single bcrypt verify costs ~350 ms. If it ran on the loop, the worst
    # heartbeat gap would be at least that long.
    assert max(gaps) < 200, (
        f"event loop stalled for {max(gaps):.0f} ms during password verification; "
        "bcrypt is still running on the loop"
    )


# ---------------------------------------------------------------------------
# Nextflow CLI semantics, verified against a real Nextflow 26.10.8 install.
#
# These encode behaviour that only shows up when the binary actually runs:
# a plausible-looking command line that Nextflow rejects, or accepts while
# doing nothing, is worse than a missing feature.
# ---------------------------------------------------------------------------


def test_resume_gets_a_fresh_run_name(monkeypatch):
    """A resumed run must not reuse the original run name.

    The narrow, verified constraint: Nextflow rejects reused run names with
    "Run name has already been used", independent of ``-resume``. So a resume
    attempt keeps ``-name`` (it is fine to combine) but changes it.
    """
    from omicsflow.services.nextflow import NextflowService

    monkeypatch.setattr(NextflowService, "_original_session", staticmethod(lambda cwd, prefix, workflow: "12345678-1234-1234-1234-123456789abc"))
    cmd = NextflowService().build_command(
        "rnaseq_workflow", {}, {}, "run1", resume=True, work_dir="/tmp/wd"
    )
    assert "-resume" in cmd
    names = [cmd[i + 1] for i, a in enumerate(cmd) if a == "-name"]
    assert names, "resume should still pass -name (combining them is allowed)"
    assert "run1" not in names, "reusing the original run name would be rejected"


def test_resume_keeps_the_work_dir(monkeypatch):
    """``-resume`` is useless without ``-w``: the cache lives in the work dir."""
    from omicsflow.services.nextflow import NextflowService

    monkeypatch.setattr(NextflowService, "_original_session", staticmethod(lambda cwd, prefix, workflow: "12345678-1234-1234-1234-123456789abc"))
    cmd = NextflowService().build_command(
        "rnaseq_workflow", {}, {}, "run1", resume=True, work_dir="/tmp/wd"
    )
    assert "-w" in cmd and cmd[cmd.index("-w") + 1] == "/tmp/wd"


def test_spawn_injects_jdk17_module_opens():
    """Without ``--add-opens`` the task cache is never persisted.

    JDK 17 blocks the reflective access Nextflow's Kryo serializer needs, so
    every task record fails to persist and ``-resume`` silently re-runs
    everything while looking like it worked. Verified on Nextflow 26.x: with
    the flags the second run reports "cached: 1".
    """
    import inspect

    from omicsflow.services import nextflow as mod

    source = inspect.getsource(mod.NextflowService._spawn_and_wait)
    assert "--add-opens=java.base/java.util=ALL-UNNAMED" in source
    assert "NXF_OPTS" in source


def test_work_dir_is_pinned_so_resume_can_find_the_cache():
    """``-resume`` looks for task caches under ``-w``.

    Without an explicit work dir Nextflow uses its default location, so a
    resumed run finds nothing to reuse and re-executes everything: the flag
    looks enabled while doing nothing.
    """
    from omicsflow.services.nextflow import NextflowService

    svc = NextflowService()
    with_wd = svc.build_command("rnaseq_workflow", {}, {}, "r1", work_dir="/tmp/wd")
    assert "-w" in with_wd
    assert with_wd[with_wd.index("-w") + 1] == "/tmp/wd"

    # An omitted work dir must still produce one. This assertion used to require
    # the opposite ("a run without a work dir must not invent one"), which read
    # as defensive but encoded the defect: the dry-run command then carried no
    # ``-w``, and copy-pasting it into a ``--resume`` found no cache.
    no_wd = svc.build_command("rnaseq_workflow", {}, {}, "r1")
    assert "-w" in no_wd, "work dir must be defaulted, not omitted"


def test_run_workflow_pins_a_per_run_work_dir(monkeypatch, tmp_path):
    """A real launch must tie the work dir to the run, not to the cwd."""
    import inspect

    from omicsflow.services import nextflow as mod

    src = inspect.getsource(mod.NextflowService.run_workflow)
    assert "work_dir=str(work_dir" in src.replace(" ", ""), (
        "run_workflow must pass its own work dir, otherwise -resume cannot reuse anything"
    )


# ---------------------------------------------------------------------------
# CLI wiring
#
# These guard two defects that only show up on the CLI path, which is the path
# users actually take. Unit tests on ``build_command`` alone could not see them.
# ---------------------------------------------------------------------------


def test_dry_run_always_emits_a_work_dir():
    """``-w`` must appear even without ``--resume``.

    The printed dry-run command is what a user copies and re-runs. If it omits
    ``-w``, a later ``--resume`` finds no cache and silently re-executes
    everything.
    """
    from omicsflow.services.nextflow import NextflowService

    cmd = NextflowService().build_command("rnaseq_workflow", {}, {}, "r1")
    assert "-w" in cmd, "dry-run command has no work dir; -resume would find no cache"


def test_dry_run_and_real_run_use_the_same_work_dir():
    """Both paths must resolve ``-w`` to the same directory."""
    from omicsflow.services.nextflow import NextflowService

    svc = NextflowService()
    implicit = svc.build_command("rnaseq_workflow", {}, {}, "same-run")
    explicit = svc.build_command(
        "rnaseq_workflow", {}, {}, "same-run",
        work_dir=str(svc.output_dir / "same-run" / "work"),
    )
    assert (
        implicit[implicit.index("-w") + 1] == explicit[explicit.index("-w") + 1]
    ), "dry-run and real run would use different work dirs"


def test_cli_run_forwards_resume_to_the_service():
    """``--resume`` must reach ``run_workflow``, not just ``build_command``.

    It was accepted by the parser and honoured when building argv, but dropped
    at the service call, so the flag silently did nothing on a real run. The
    assertion therefore targets the ``run_workflow(...)`` call specifically —
    an earlier version merely grepped for ``resume=args.resume`` anywhere in
    ``cmd_run``, which also matched the ``build_command`` call and stayed green
    even with the service call stripped.
    """
    import ast
    import inspect
    import textwrap

    from omicsflow import cli

    tree = ast.parse(textwrap.dedent(inspect.getsource(cli.cmd_run)))
    forwarded = False
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        fn = node.func
        name = getattr(fn, "attr", None) or getattr(fn, "id", None)
        if name != "run_workflow":
            continue
        for kw in node.keywords:
            if kw.arg == "resume":
                src = ast.unparse(kw.value)
                forwarded = src == "args.resume"
    assert forwarded, "--resume is not forwarded to run_workflow(...)"

    # The argv must be built before the dry-run branch, or a real run raises
    # UnboundLocalError on `argv` before it can launch anything.
    source = textwrap.dedent(inspect.getsource(cli.cmd_run))
    assert source.index("argv = service.build_command") < source.index("if args.dry_run:")
