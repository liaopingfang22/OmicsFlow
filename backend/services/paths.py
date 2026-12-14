"""Filesystem path resolution.

Paths come from ``Settings`` but must be *resolved late* and created *lazily*.
Importing a module must never touch the filesystem: the original build called
``Path(settings.output_dir).mkdir()`` at import time, which raised
``PermissionError: /data/output`` on any host that did not have that directory,
making the whole backend unimportable (tests included).
"""
from __future__ import annotations

import os
from pathlib import Path

from config import get_settings


class StorageLayout:
    """Resolved, lazily created directories for the platform.

    Every accessor creates its directory on demand, so a read-only or
    not-yet-provisioned host still imports and serves the API; the error only
    surfaces when a job actually needs to write.
    """

    def __init__(self) -> None:
        self._cache: dict[str, Path] = {}

    def _resolve(self, key: str) -> Path:
        if key in self._cache:
            return self._cache[key]

        settings = get_settings()
        raw = {
            "output": settings.output_dir,
            "storage": settings.storage_path,
            "singularity": settings.singularity_cache,
            "workflows": settings.workflow_dir,
            "skills": settings.skills_dir,
        }[key]

        path = Path(raw).expanduser()
        if not path.is_absolute():
            # Relative paths are resolved against the repository root so the
            # defaults work from a fresh clone.
            path = (Path(__file__).resolve().parents[2] / path).resolve()
        self._cache[key] = path
        return path

    @staticmethod
    def _ensure(path: Path) -> Path:
        try:
            path.mkdir(parents=True, exist_ok=True)
        except OSError:
            # Read-only mount / missing permissions: surface it at call sites
            # that actually write, not at import time.
            pass
        return path

    @property
    def output_dir(self) -> Path:
        return self._ensure(self._resolve("output"))

    @property
    def storage_dir(self) -> Path:
        return self._ensure(self._resolve("storage"))

    @property
    def singularity_cache(self) -> Path:
        return self._resolve("singularity")

    @property
    def workflow_dir(self) -> Path:
        return self._resolve("workflows")

    @property
    def skills_dir(self) -> Path:
        return self._resolve("skills")

    def run_dir(self, run_id: str) -> Path:
        """Per-run working directory.

        ``run_id`` is attacker-influenced (it comes from task records), so it is
        sanitised to a single path segment before being joined — the original
        code joined it raw, which allowed ``../../`` traversal.
        """
        safe = os.path.basename(str(run_id).strip()) or "run"
        safe = safe.replace("\x00", "")
        path = self.output_dir / safe
        self._ensure(path)
        return path


storage_layout = StorageLayout()
