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
import hashlib
import re
import uuid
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
        """Build argv, resolving the original session when resuming.

        ``resume`` maps to Nextflow's ``-resume``: reuse cached tasks whose
        inputs and script are unchanged, which is what makes a failed 40-hour
        run restartable instead of restarting from zero.

        ``report`` writes the execution HTML report. Nextflow's own report
        already records per-task resources, timings and exit codes, so relying
        on it beats re-implementing execution accounting.
        """
        from omicsflow.services.paths import storage_layout

        # Validate even when a caller supplies its own work directory.
        run_dir = storage_layout.run_dir(run_id)
        name = workflow_name[:-3] if workflow_name.endswith(".nf") else workflow_name
        if not name or Path(name).name != name or name in {".", ".."} or "\\" in name:
            raise ValueError("workflow_name must be a single script name")
        workflow_file = self.workflow_dir / f"{name}.nf"
        if not workflow_file.is_file():
            raise FileNotFoundError(f"Nextflow workflow not found: {workflow_file}")

        # The web queue executes build_command itself in the parent of its
        # explicit work directory. Use that same cwd for history resolution.
        if work_dir is None:
            work_dir = str(run_dir / "work")
        cwd = Path(work_dir).absolute().parent
        prefix = "of_" + hashlib.sha256(run_id.encode()).hexdigest()[:16] + "_"
        attempt = prefix + uuid.uuid4().hex
        cmd: list[str] = [self.nextflow_path, "run", str(workflow_file),
                          "-name", attempt, "-w", str(work_dir)]
        if resume:
            session = self._original_session(cwd, prefix, workflow_file)
            cmd.extend(["-resume", session])
        cmd.extend(["-with-trace", f"trace-{attempt}.txt"])
        if report:
            cmd.extend(["-with-report", f"report-{attempt}.html"])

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

    @staticmethod
    def _original_session(cwd: Path, prefix: str, workflow_file: Path) -> str:
        """Resolve the first execution for this run, including failed runs.

        Never use bare -resume: that would select an unrelated latest session.
        """
        history = cwd / ".nextflow" / "history"
        try:
            lines = history.read_text(encoding="utf-8").splitlines()
        except OSError as exc:
            raise ValueError(f"Cannot resume: no readable Nextflow history in {cwd}") from exc
        for line in lines:
            fields = line.split("\t")
            if len(fields) >= 7 and re.fullmatch(re.escape(prefix) + r"[0-9a-f]{32}", fields[2]):
                try:
                    historical = shlex.split(fields[6])
                    script = historical[historical.index("run") + 1]
                    if Path(script).resolve() != workflow_file.resolve():
                        raise ValueError("Cannot resume: workflow differs from original session")
                    return str(uuid.UUID(fields[5]))
                except (IndexError, ValueError) as exc:
                    raise ValueError(f"Cannot resume: invalid original history or workflow mismatch: {exc}") from exc
        raise ValueError(f"Cannot resume: original session for this run not found in {history}")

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

        attempt = cmd[cmd.index("-name") + 1]
        # -log is a Nextflow global option (before run). Keep build_command
        # argv compatible with Web consumers that expect the script at [2].
        cmd[1:1] = ["-log", str(work_dir / f"nextflow-{attempt}.log")]
        log_path = work_dir / f"run-{attempt}.log"
        logger.info("Launching nextflow: %s", " ".join(shlex.quote(c) for c in cmd))

        # A genomics run takes hours. ``process.wait()`` inside an ``async def``
        # blocks the single event loop, so *every* other request — health checks,
        # task polling, the UI — stops responding for that whole duration. The
        # wait is pushed onto a worker thread; the event loop stays free.
        try:
            return_code = await asyncio.to_thread(
                self._spawn_and_wait, cmd, log_path, work_dir, run_id
            )
        except Exception as exc:
            # Popen may fail after the exclusive log file was created; keep the
            # attempted argv and any actual log, without claiming a pre-existing
            # colliding file belongs to this attempt.
            result = {
                "run_id": run_id,
                "status": "failed",
                "work_dir": str(work_dir),
                "return_code": None,
                "command": shlex.join(cmd),
                "error": f"{type(exc).__name__}: {exc}",
            }
            if not isinstance(exc, FileExistsError) and log_path.is_file():
                result["log_path"] = str(log_path)
                result["log"] = self._tail(log_path, _MAX_TAIL_LINES)
            return result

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

        with open(log_path, "x", encoding="utf-8") as log_file:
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
        # Prefer the latest attempt, while retaining compatibility with old logs.
        attempt_logs = sorted(work_dir.glob("run-of_*.log"), key=lambda p: p.stat().st_mtime_ns, reverse=True)
        for candidate in (*attempt_logs, work_dir / "run.log", work_dir / ".nextflow.log"):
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

