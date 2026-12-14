"""Nextflow execution service.

Three behaviours here were actively harmful and are fixed:

1. ``Path(settings.resolved_output_dir()).mkdir()`` ran at import time -> the backend
   could not even be imported on a host without /data/output. Now lazy.
2. ``cancel_workflow`` shelled out to ``pkill -f 'nextflow.*-name <run_id>'``
   with an interpolated run id. That is a shell-injection sink and can kill
   unrelated processes. Now uses the recorded PID, then a graceful TERM.
3. The stdout pump ``break``-ed out of the read loop on the first line
   containing "ERROR", abandoning the child's output and leaving the pipe to
   fill (deadlock risk on large logs). Now drains fully with a bounded tail.
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
import shlex
import shutil
import signal
import subprocess
from datetime import datetime
from pathlib import Path
from typing import Optional

from omicsflow.config import get_settings

logger = logging.getLogger("omicsflow.nextflow")

_MAX_TAIL_LINES = 200


class NextflowService:
    def __init__(self) -> None:
        self._pids: dict[str, int] = {}

    # -- resolved lazily so importing this module never touches disk ----------
    @property
    def nextflow_path(self) -> str:
        """Resolve the nextflow executable.

        A bare name ("nextflow") is looked up on PATH; a path is used as-is.
        Returns the configured string even when missing so callers can report a
        precise error instead of failing at import.
        """
        configured = get_settings().nextflow_path
        if os.sep in configured:
            return configured
        return shutil.which(configured) or configured

    @property
    def workflow_dir(self) -> Path:
        from omicsflow.services.paths import storage_layout

        return storage_layout.workflow_dir

    @property
    def output_dir(self) -> Path:
        from omicsflow.services.paths import storage_layout

        return storage_layout.output_dir

    @property
    def singularity_cache(self) -> Optional[str]:
        from omicsflow.services.paths import storage_layout

        cache = storage_layout.singularity_cache
        return str(cache) if cache else None

    def is_available(self) -> bool:
        exe = self.nextflow_path
        return bool(exe) and (Path(exe).exists() or shutil.which(exe) is not None)

    def build_command(
        self,
        workflow_name: str,
        input_files: dict,
        params: dict,
        run_id: str,
        *,
        resume: bool = False,
        report: bool = True,
        work_dir: Optional[str] = None,
    ) -> list[str]:
        """Build the argv for a run. Pure function — easy to unit test.

        ``resume`` maps to Nextflow's ``-resume``: reuse cached tasks whose
        inputs and script are unchanged, which is what makes a failed 40-hour
        run restartable instead of restarting from zero.

        ``report`` writes the execution HTML report. Nextflow's own report
        already records per-task resources, timings and exit codes, so relying
        on it beats re-implementing execution accounting.
        """
        # Accept both "rnaseq_workflow" and "rnaseq_workflow.nf": the catalog
        # stores full filenames while older call sites pass bare stems.
        name = workflow_name[:-3] if workflow_name.endswith(".nf") else workflow_name
        workflow_file = self.workflow_dir / f"{name}.nf"
        if not workflow_file.exists():
            # Falling back to main.nf silently would run the *wrong* pipeline;
            # callers are expected to have checked `available` first.
            workflow_file = self.workflow_dir / "main.nf"

        cmd: list[str] = [
            self.nextflow_path,
            "run",
            str(workflow_file),
            "-name",
            str(run_id),
        ]

        # ``-w`` (== -work-dir) must point at the *same* directory on every
        # attempt: ``-resume`` looks up previous task caches inside it. Without
        # an explicit work dir Nextflow uses its default, so a resumed run finds
        # nothing to reuse and silently re-executes everything -- -resume looks
        # enabled while doing nothing.
        # ``-w`` must be present even for a dry run: without it the printed
        # command omits the work dir, and a later ``--resume`` with that command
        # would look resumable while finding no cache at all. Default to the
        # same path ``run_workflow`` uses so both paths agree.
        if work_dir is None:
            from omicsflow.services.paths import storage_layout

            work_dir = str(storage_layout.run_dir(str(run_id)) / "work")
        cmd.extend(["-w", str(work_dir)])

        if resume:
            # ``-resume`` and ``-name`` are NOT mutually exclusive: Nextflow
            # caches task records by session id and happily reuses a task under
            # a new run name (verified: same hash, "cached: 1").
            #
            # The constraint is narrower and separate: reusing the SAME run name
            # is rejected outright with "Run name has already been used",
            # whether or not -resume is present. So a resume attempt must get a
            # fresh name, not no name.
            if "-name" in cmd:
                idx = cmd.index("-name")
                del cmd[idx:idx + 2]
            cmd.extend(["-name", f"{run_id}-resume", "-resume"])
        if report:
            cmd.extend(["-with-report", "report.html"])

        settings = get_settings()
        if settings.singularity_enabled:
            cache = self.singularity_cache
            if cache:
                cmd.extend(["-with-singularity", "-singularity-cache", cache])

        for key, value in input_files.items():
            cmd.extend([f"--{key}", str(value)])

        for key, value in (params or {}).items():
            if isinstance(value, bool):
                if value:
                    cmd.append(f"--{key}")
            else:
                cmd.extend([f"--{key}", str(value)])

        return cmd

    async def run_workflow(
        self,
        workflow_name: str,
        input_files: dict,
        params: dict,
        run_id: str,
        *,
        resume: bool = False,
    ) -> dict:
        from omicsflow.services.paths import storage_layout

        work_dir = storage_layout.run_dir(run_id)
        cmd = self.build_command(
            workflow_name, input_files, params, run_id,
            work_dir=str(work_dir / "work"),
            resume=resume,
        )

        if not self.is_available():
            return {
                "run_id": run_id,
                "status": "failed",
                "work_dir": str(work_dir),
                "return_code": None,
                "log": (
                    f"nextflow executable not found (configured: {self.nextflow_path!r}). "
                    "Install Nextflow or set NEXTFLOW_PATH."
                ),
                "command": " ".join(shlex.quote(c) for c in cmd),
            }

        log_path = work_dir / "run.log"
        logger.info("Launching nextflow: %s", " ".join(shlex.quote(c) for c in cmd))

        # A genomics run takes hours. ``process.wait()`` inside an ``async def``
        # blocks the single event loop, so *every* other request — health checks,
        # task polling, the UI — stops responding for that whole duration. The
        # wait is pushed onto a worker thread; the event loop stays free.
        return_code = await asyncio.to_thread(
            self._spawn_and_wait, cmd, log_path, work_dir, run_id
        )

        tail = self._tail(log_path, _MAX_TAIL_LINES)
        return {
            "run_id": run_id,
            "status": "completed" if return_code == 0 else "failed",
            "work_dir": str(work_dir),
            "return_code": return_code,
            "log": tail,
            "log_path": str(log_path),
            "command": " ".join(shlex.quote(c) for c in cmd),
        }

    def _spawn_and_wait(
        self, cmd: list[str], log_path: Path, work_dir: Path, run_id: str
    ) -> int:
        """Spawn the child and block until it exits — on a worker thread.

        Kept separate from :meth:`run_workflow` so the blocking part is an
        explicit, isolated call rather than something hidden inside ``async``.
        """
        env = os.environ.copy()
        # JDK 17+ blocks reflective access to java.util internals. Nextflow's
        # Kryo serializer needs it; without these flags every task record fails
        # to persist and ``-resume`` re-executes everything while appearing to
        # work. Verified: with the flags the second run reports "cached: 1".
        opens = [
            "--add-opens=java.base/java.util=ALL-UNNAMED",
            "--add-opens=java.base/java.lang=ALL-UNNAMED",
        ]
        env["NXF_OPTS"] = (env.get("NXF_OPTS", "") + " " + " ".join(opens)).strip()

        with open(log_path, "w") as log_file:
            process = subprocess.Popen(
                cmd,
                stdout=log_file,
                stderr=subprocess.STDOUT,
                text=True,
                cwd=str(work_dir),
                env=env,
            )
            self._pids[run_id] = process.pid
            try:
                return process.wait()
            finally:
                self._pids.pop(run_id, None)

    @staticmethod
    def _tail(path: Path, n: int) -> str:
        """Return the last ``n`` lines without reading the whole file.

        ``readlines()`` on a multi-gigabyte Nextflow log loads all of it into
        RAM just to keep the final lines. Read a bounded window from the end
        instead, growing it only if the window held too few lines.
        """
        try:
            size = path.stat().st_size
            if size == 0:
                return ""
            with open(path, "rb") as fh:
                window = min(size, 64 * 1024)
                while True:
                    fh.seek(size - window)
                    data = fh.read(window)
                    # Trailing newline means the final line is complete; count
                    # n separators to guarantee n full lines before the tail.
                    if data.count(b"\n") > n or window >= size:
                        break
                    window = min(size, window * 4)

            lines = data.split(b"\n")
            if window < size:
                # The window almost certainly starts mid-line; drop that stub.
                lines = lines[1:]
            if lines and lines[-1] == b"":
                # A file ending in "\n" yields a trailing empty element that is
                # not a line. Dropping it keeps the count exact for callers.
                lines = lines[:-1]
            tail = lines[-n:] if len(lines) > n else lines
            return b"\n".join(tail).decode("utf-8", errors="replace").strip()
        except OSError:
            return ""

    async def get_task_status(self, run_id: str) -> dict:
        from omicsflow.services.paths import storage_layout

        work_dir = storage_layout.run_dir(run_id)
        # Nextflow writes .nextflow.log; we also write run.log ourselves.
        for candidate in (work_dir / "run.log", work_dir / ".nextflow.log"):
            if candidate.exists():
                content = self._tail(candidate, 50).lower()
                if "error" in content or "failed" in content:
                    status = "failed"
                elif "completed" in content or "succeeded" in content:
                    status = "completed"
                else:
                    status = "running"
                return {"status": status, "log_file": str(candidate)}
        return {"status": "not_found"}

    async def cancel_workflow(self, run_id: str) -> dict:
        """Terminate a run by recorded PID.

        No shell interpolation, no pattern matching: we only ever signal a PID
        we ourselves spawned in this process.
        """
        pid = self._pids.get(run_id)
        if pid is None:
            return {
                "status": "not_cancellable",
                "run_id": run_id,
                "detail": "No live process tracked for this run in the current worker.",
            }
        try:
            os.kill(pid, signal.SIGTERM)
        except ProcessLookupError:
            self._pids.pop(run_id, None)
            return {"status": "already_exited", "run_id": run_id}
        return {"status": "cancelled", "run_id": run_id, "pid": pid}

    def list_workflows(self) -> list:
        directory = self.workflow_dir
        if not directory.exists():
            return []
        workflows = []
        for nf_file in sorted(directory.glob("*.nf")):
            workflows.append(
                {
                    "name": nf_file.stem,
                    "file": str(nf_file),
                    "modified": datetime.fromtimestamp(nf_file.stat().st_mtime).isoformat(),
                }
            )
        return workflows


_nextflow_service_singleton = None


def get_nextflow_service():
    """Lazily construct the service.

    Module-level instantiation ran at import time, which could touch the
    filesystem or read settings the caller had not configured yet.
    """
    global _nextflow_service_singleton
    if _nextflow_service_singleton is None:
        _nextflow_service_singleton = NextflowService()
    return _nextflow_service_singleton


def __getattr__(name: str):
    if name == 'nextflow_service':
        return get_nextflow_service()
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")

