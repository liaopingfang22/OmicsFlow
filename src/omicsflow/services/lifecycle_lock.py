"""Advisory locks for a single local, file-backed Web executor.

Locks are held on the SQLite database inode and the task output directory inode,
not on removable sidecar files. All cooperating Web executors must use the same
protocol. Neither resource may be replaced while the service is running. This
is not a distributed lock and does not control CLI, Celery or orphan processes.
"""
from __future__ import annotations

import os
from pathlib import Path

from sqlalchemy.engine import make_url


class LifecycleLock:
    def __init__(self, database_url: str, mode: str, output_dir: str | Path):
        url = make_url(database_url)
        if (mode != "local" or url.drivername != "sqlite+aiosqlite" or
                not url.database or url.database == ":memory:" or url.query or
                url.database.startswith("file:")):
            raise RuntimeError("The in-process executor requires local mode and a file-backed sqlite+aiosqlite database without URI options")
        self.path = Path(url.database).resolve()
        self.output_dir = Path(output_dir).expanduser().resolve()
        self._fds: list[int] = []

    def acquire(self) -> None:
        if self._fds:
            raise RuntimeError("Lifecycle lock is already held")
        try:
            import fcntl
        except ImportError as exc:
            raise RuntimeError("Lifecycle locking requires POSIX flock") from exc
        # Fixed acquisition order avoids opposing lock order among executors.
        # If opening or acquiring either resource fails, release everything.
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            self.output_dir.mkdir(parents=True, exist_ok=True)
            resources = (
                ("SQLite database", self.path, os.O_RDWR | os.O_CREAT),
                ("output directory", self.output_dir, os.O_RDONLY | os.O_DIRECTORY),
            )
            for label, path, flags in resources:
                fd = os.open(path, flags | getattr(os, "O_CLOEXEC", 0), 0o600)
                self._fds.append(fd)
                try:
                    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                except BlockingIOError as exc:
                    raise RuntimeError(f"Another OmicsFlow executor holds the {label} lifecycle lock: {path}") from exc
        except BaseException:
            self.release()
            raise

    def release(self) -> None:
        while self._fds:
            os.close(self._fds.pop())
