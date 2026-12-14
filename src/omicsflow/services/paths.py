"""Compatibility shim over :mod:`omicsflow.paths`.

An earlier revision introduced ``StorageLayout`` here. The canonical layout now
lives in :mod:`omicsflow.paths` (single source of truth, XDG-aware, with the
fetched-corpus precedence rules). This module re-expresses that layout under the
old attribute names so existing call sites keep working without a second,
divergent implementation of the same decisions.
"""
from __future__ import annotations

import os
from pathlib import Path
from typing import Optional

from omicsflow import paths as _paths


class StorageLayout:
    """Attribute view of :mod:`omicsflow.paths` for legacy call sites.

    Nothing is created on access; :meth:`ensure` is the explicit opt-in.
    """

    @property
    def home(self) -> Path:
        return _paths.home()

    @property
    def storage_dir(self) -> Path:
        return _paths.data_dir()

    @property
    def downloads_dir(self) -> Path:
        return _paths.downloads_dir()

    @property
    def shares_dir(self) -> Path:
        return _paths.shares_dir()

    @property
    def output_dir(self) -> Path:
        return _paths.runs_dir()

    @property
    def runs_dir(self) -> Path:
        return _paths.runs_dir()

    @property
    def cache_dir(self) -> Path:
        return _paths.cache_dir()

    @property
    def logs_dir(self) -> Path:
        return _paths.logs_dir()

    @property
    def skills_dir(self) -> Path:
        return _paths.skills_dir()

    @property
    def workflow_dir(self) -> Path:
        """Nextflow entry scripts (``assets/workflows``)."""
        return _paths.workflows_dir()

    @property
    def modules_dir(self) -> Path:
        return _paths.modules_dir()

    @property
    def singularity_cache(self) -> Optional[Path]:
        """Container image cache, or ``None`` when the operator has not set one.

        Returning ``None`` rather than a guessed path matters: the caller must
        decide whether to pass ``-singularity-cache`` at all, and inventing
        ``/data/singularity`` would make Nextflow fail on a host that does not
        have that directory.
        """
        return _paths.singularity_cache()

    def ensure(self) -> list[Path]:
        return _paths.ensure_runtime_dirs()

    def describe(self) -> dict:
        return _paths.describe()

    # ------------------------------------------------------------------
    # Legacy internal API
    # ------------------------------------------------------------------

    def _resolve(self, key: str) -> Path:
        """Resolve a named path *without creating it*.

        Kept because callers (and tests) rely on the "resolve does not touch the
        filesystem" guarantee when checking that importing this module creates
        nothing. Creation belongs to :meth:`_ensure`.
        """
        table = {
            "output": self.output_dir,
            "storage": self.storage_dir,
            "singularity": Path(_paths.cache_dir()) / "singularity",
            "workflows": self.workflow_dir,
            "modules": self.modules_dir,
            "skills": self.skills_dir,
            "downloads": self.downloads_dir,
            "shares": self.shares_dir,
            "logs": self.logs_dir,
        }
        if key not in table:
            raise KeyError(key)
        return table[key]

    # ------------------------------------------------------------------
    # Per-run directories
    # ------------------------------------------------------------------

    def run_dir(self, run_id: str) -> Path:
        """Per-run working directory.

        ``run_id`` is attacker-influenced (it comes from task records), so it is
        reduced to a single path segment before being joined. Without this,
        ``../../etc`` in a task id would escape the runs directory.
        """
        import os as _os

        safe = _os.path.basename(str(run_id).strip()) or "run"
        safe = safe.replace("\x00", "").replace(os.sep, "_") if os.sep in safe else safe.replace("\x00", "")
        path = self.output_dir / safe
        self._ensure(path)
        return path

    def _ensure(self, path: Path) -> Path:
        try:
            path.mkdir(parents=True, exist_ok=True)
        except OSError:
            # Read-only mount: surface the error at a call site that writes,
            # not at import time.
            pass
        return path


storage_layout = StorageLayout()
