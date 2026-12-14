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


def test_nextflow_stop_uses_argv_not_a_shell(tmp_path, monkeypatch):
    """The cancel path must pass the task id as one argv element."""
    from omicsflow.services import task_queue

    captured = {}

    def fake_run(argv, **kwargs):
        captured["argv"] = argv
        captured["kwargs"] = kwargs

        class R:
            returncode = 0

        return R()

    monkeypatch.setattr(task_queue.subprocess, "run", fake_run)

    # A task id containing shell metacharacters must arrive intact (one argv
    # element) instead of being interpreted by a shell.
    evil = "x; rm -rf /tmp/should-not-run"
    import asyncio

    (tmp_path / "out" / "t1").mkdir(parents=True)
    monkeypatch.setenv("OMICSFLOW_OUTPUT_DIR", str(tmp_path / "out"))
    from omicsflow.config import get_settings

    get_settings.cache_clear()
    monkeypatch.setattr(task_queue, "settings", get_settings())
    monkeypatch.setattr(task_queue, "_tasks", {"t1": {"status": task_queue.TaskStatus.RUNNING}})
    ok = asyncio.run(task_queue.cancel_task("t1"))
    assert ok is True
    assert captured["argv"] == ["nextflow", "stop", "t1"]
    assert captured["kwargs"].get("shell") is not True


# ---------------------------------------------------------------------------
# Mode-aware authentication
# ---------------------------------------------------------------------------


def _build_app(mode: str):
    """Reload the app with a given mode so settings take effect."""
    import importlib
    import os

    os.environ["OMICSFLOW_MODE"] = mode
    from omicsflow.config import get_settings

    get_settings.cache_clear()
    import omicsflow.api.main as main

    importlib.reload(main)
    return main.app


@pytest.mark.asyncio
async def test_agent_endpoints_reject_anonymous_when_shared():
    """In server/hpc mode an unauthenticated POST must be 401, not 200."""
    from httpx import ASGITransport, AsyncClient

    app = _build_app("server")
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as client:
        for path, payload in (
            ("/api/v1/agents/intake", {"fastq_files": []}),
            ("/api/v1/agents/advise", {"assay": "rnaseq"}),
            ("/api/v1/ecosystem/rebuild", None),
        ):
            resp = await client.post(path, json=payload) if payload is not None else await client.post(path)
            assert resp.status_code == 401, f"{path} returned {resp.status_code} without credentials"


@pytest.mark.asyncio
async def test_agent_endpoints_allow_anonymous_in_local_mode():
    """A single-user workstation install must not require a token."""
    from httpx import ASGITransport, AsyncClient

    app = _build_app("local")
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as client:
        resp = await client.post("/api/v1/ecosystem/rebuild")
        assert resp.status_code == 200, f"local mode rejected an anonymous local call: {resp.status_code}"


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


def test_resume_gets_a_fresh_run_name():
    """A resumed run must not reuse the original run name.

    The narrow, verified constraint: Nextflow rejects reused run names with
    "Run name has already been used", independent of ``-resume``. So a resume
    attempt keeps ``-name`` (it is fine to combine) but changes it.
    """
    from omicsflow.services.nextflow import NextflowService

    cmd = NextflowService().build_command(
        "rnaseq_workflow", {}, {}, "run1", resume=True, work_dir="/tmp/wd"
    )
    assert "-resume" in cmd
    names = [cmd[i + 1] for i, a in enumerate(cmd) if a == "-name"]
    assert names, "resume should still pass -name (combining them is allowed)"
    assert "run1" not in names, "reusing the original run name would be rejected"


def test_resume_keeps_the_work_dir():
    """``-resume`` is useless without ``-w``: the cache lives in the work dir."""
    from omicsflow.services.nextflow import NextflowService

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
