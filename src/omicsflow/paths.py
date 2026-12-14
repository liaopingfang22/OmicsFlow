"""Filesystem layout and runtime asset resolution.

Two classes of files exist and they are resolved differently:

*First-party, pinned to the release* — Nextflow workflows, modules, configs. They
are small (~260 KB), MIT-licensed in this repository, and shipped inside the
wheel under ``omicsflow/assets/``. They are read directly from the installed
package.

*Third-party, fetched on first use* — the bioSkills markdown corpus. Its upstream
provenance and redistribution terms are not verified document by document, so it
is not redistributed in the wheel. It is downloaded once into
``~/.omicsflow/assets/skills`` and verified against a pinned SHA-256 manifest.

Every path here is resolved lazily. Nothing is created at import time: importing
this module must succeed on a machine with no writable home, no database and no
network, because that is exactly the machine a fresh ``pip install`` runs on.
"""
from __future__ import annotations

import os
from pathlib import Path
from typing import Optional

# --------------------------------------------------------------------------
# Directory roots
# --------------------------------------------------------------------------


def package_root() -> Path:
    """Directory of the installed ``omicsflow`` package."""
    return Path(__file__).resolve().parent


def bundled_assets() -> Path:
    """Assets that ship inside the wheel (workflows, modules, configs)."""
    return package_root() / "assets"


def web_dist() -> Path:
    """Compiled frontend, if the build included one."""
    return package_root() / "web"


def home() -> Path:
    """Runtime root for user state.

    Honours ``OMICSFLOW_HOME`` first so tests and multi-instance installs can
    isolate themselves, then ``XDG_DATA_HOME``, then ``~/.omicsflow``.
    """
    explicit = os.environ.get("OMICSFLOW_HOME")
    if explicit:
        return Path(explicit).expanduser().resolve()
    xdg = os.environ.get("XDG_DATA_HOME")
    if xdg:
        return Path(xdg).expanduser().resolve() / "omicsflow"
    return Path.home() / ".omicsflow"


def data_dir() -> Path:
    return home() / "data"


def db_path() -> Path:
    return home() / "omicsflow.db"


def logs_dir() -> Path:
    return home() / "logs"


def runs_dir() -> Path:
    return data_dir() / "runs"


def downloads_dir() -> Path:
    return data_dir() / "downloads"


def shares_dir() -> Path:
    return data_dir() / "shares"


def cache_dir() -> Path:
    return home() / "cache"


def assets_dir() -> Path:
    """The installed package's own ``assets`` directory.

    Bundled specification data — workflows, modules, contracts — is part of the
    package and must be read from ``site-packages`` no matter where ``HOME``
    points.  Fetched, relocatable content (the skill corpus) lives under
    :func:`home` instead and is reached via :func:`skills_dir`.
    """
    return Path(__file__).resolve().parent / "assets"


def skills_dir() -> Path:
    """Where the skill corpus lives.

    Precedence, most specific first:

    1. ``OMICSFLOW_SKILLS_DIR`` — explicit override (tests, custom corpora).
    2. ``~/.omicsflow/assets/skills`` — the fetched-on-first-run copy.
    3. ``<package>/assets/skills`` — only present if somebody vendored the
       corpus into the package themselves.
    4. ``<repo>/skills`` — an editable/source checkout, so development does not
       need to download a corpus it already has.
    """
    override = os.environ.get("OMICSFLOW_SKILLS_DIR")
    if override:
        return Path(override).expanduser().resolve()

    fetched = home() / "assets" / "skills"
    if fetched.is_dir() and any(fetched.glob("*.md")):
        return fetched

    packaged = bundled_assets() / "skills"
    if packaged.is_dir() and any(packaged.glob("*.md")):
        return packaged

    source_checkout = package_root().parents[1] / "skills"
    if source_checkout.is_dir() and any(source_checkout.glob("*.md")):
        return source_checkout

    return fetched


def singularity_cache() -> Optional[Path]:
    """Container image cache directory, or ``None`` if the operator set none.

    Apptainer/Singularity images are large and usually live on a shared
    filesystem, so the platform must not invent a location: a wrong guess turns
    into a confusing pull failure. ``None`` means "let Nextflow use its default
    or fail with its own message".
    """
    env = os.environ.get("OMICSFLOW_SINGULARITY_CACHE")
    if env:
        return Path(env).expanduser().resolve()
    from omicsflow.config import get_settings

    configured = getattr(get_settings(), "singularity_cache", "") or ""
    return Path(configured).expanduser() if configured else None


def workflows_dir() -> Path:
    """Nextflow entry scripts. Always the bundled copy."""
    env = os.environ.get("OMICSFLOW_WORKFLOW_DIR")
    if env:
        return Path(env).expanduser().resolve()
    return bundled_assets() / "workflows"


def modules_dir() -> Path:
    env = os.environ.get("OMICSFLOW_MODULE_DIR")
    if env:
        return Path(env).expanduser().resolve()
    return bundled_assets() / "modules"


# --------------------------------------------------------------------------
# Directory creation — call explicitly, never at import
# --------------------------------------------------------------------------

CREATABLE = (data_dir, logs_dir, runs_dir, downloads_dir, shares_dir, cache_dir, assets_dir)


def ensure_runtime_dirs() -> list[Path]:
    """Create the runtime directories. Returns the ones actually created.

    Called by ``omicsflow init`` and by ``serve`` at startup. Deliberately not
    module-level: an import must not touch the filesystem.
    """
    created: list[Path] = []
    for factory in CREATABLE:
        target = factory()
        if not target.exists():
            try:
                target.mkdir(parents=True, exist_ok=True)
                created.append(target)
            except OSError:
                # A read-only home is not fatal for read-only commands; the
                # caller decides. Re-raising here would break `omicsflow doctor`.
                pass
    return created


def describe() -> dict:
    """Every resolved path, for `omicsflow doctor` and support requests."""
    sd = skills_dir()
    return {
        "home": str(home()),
        "database": str(db_path()),
        "data": str(data_dir()),
        "runs": str(runs_dir()),
        "logs": str(logs_dir()),
        "cache": str(cache_dir()),
        "assets": str(assets_dir()),
        "skills": str(sd),
        "skills_present": sd.is_dir() and any(sd.glob("*.md")),
        "workflows": str(workflows_dir()),
        "modules": str(modules_dir()),
        "web": str(web_dist()),
        "web_present": web_dist().is_dir(),
    }
