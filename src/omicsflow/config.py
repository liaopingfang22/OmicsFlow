"""Settings with a layered, install-friendly precedence chain.

Resolution order, lowest to highest:

    built-in defaults  →  <home>/config.toml  →  environment variables  →  explicit overrides

The defaults are chosen so that a plain ``pip install omicsflow && omicsflow
serve`` works on a laptop with no PostgreSQL, no Redis and no configuration --
``mode`` defaults to ``local``, which means SQLite plus an in-process queue.

Nothing here touches the filesystem or the network at import time.
"""
from __future__ import annotations

import os
from functools import lru_cache
from typing import Any, Literal, Optional

from pydantic import ConfigDict
from pydantic_settings import BaseSettings

Mode = Literal["local", "server", "hpc"]


def _read_toml(path) -> dict:
    """Read config.toml without assuming a TOML library on 3.10."""
    try:
        import tomllib  # py3.11+
    except ModuleNotFoundError:  # pragma: no cover - 3.10
        try:
            import tomli as tomllib  # type: ignore
        except ModuleNotFoundError:
            return {}
    try:
        with open(path, "rb") as fh:
            return tomllib.load(fh)
    except (OSError, ValueError):
        return {}


class Settings(BaseSettings):
    model_config = ConfigDict(
        env_prefix="OMICSFLOW_",
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
    )

    app_name: str = "OmicsFlow"
    version: str = "1.0.0"
    debug: bool = True

    # ---------------------------------------------------------------- runtime
    mode: Mode = "local"

    # --------------------------------------------------------------- database
    # Empty string means "derive from mode": local -> SQLite in the home dir,
    # server/hpc -> the PostgreSQL URL below.
    database_url: str = ""
    postgres_url: str = "postgresql+asyncpg://postgres:postgres@localhost:5432/omicsflow"
    pool_size: int = 20
    max_overflow: int = 10

    # ------------------------------------------------------------------ queue
    redis_url: str = "redis://localhost:6379/0"

    # ------------------------------------------------------------- nextflow
    # "nextflow" (not an absolute path) so the wheel is not tied to one host.
    nextflow_path: str = "nextflow"
    singularity_cache: str = ""
    singularity_enabled: bool = True

    # ---------------------------------------------------------------- assets
    # Empty means "use omicsflow.paths", which handles the fetched corpus.
    skills_dir: str = ""
    workflow_dir: str = ""
    output_dir: str = ""

    # ------------------------------------------------------------------ auth
    secret_key: str = "dev-secret-key-change-in-production"
    algorithm: str = "HS256"
    access_token_expire_minutes: int = 30
    refresh_token_expire_days: int = 7
    # Local single-user mode does not require a token on read endpoints.
    auth_required: bool = True

    # -------------------------------------------------------------------- AI
    openai_api_key: Optional[str] = None
    anthropic_api_key: Optional[str] = None
    ai_model: str = "claude-sonnet-4-20250514"
    ai_max_tokens: int = 1024
    ai_timeout: float = 30.0
    # Optional; raises PubMed rate limits from 3/s to 10/s.
    ncbi_api_key: Optional[str] = None

    # ------------------------------------------------------------------ misc
    max_upload_size: int = 10 * 1024 * 1024 * 1024
    log_level: str = "INFO"
    log_json: bool = False
    cors_origins: str = ""
    rate_limit_rpm: int = 120

    # -------------------------------------------------------------- derived
    def resolved_database_url(self) -> str:
        """The URL to actually connect with, per mode."""
        if self.database_url:
            return self.database_url
        if self.mode == "local":
            from omicsflow import paths

            return f"sqlite+aiosqlite:///{paths.db_path()}"
        return self.postgres_url

    def resolved_output_dir(self):
        if self.output_dir:
            from pathlib import Path

            return Path(self.output_dir).expanduser()
        from omicsflow import paths

        return paths.runs_dir()

    def resolved_skills_dir(self):
        if self.skills_dir:
            from pathlib import Path

            return Path(self.skills_dir).expanduser()
        from omicsflow import paths

        return paths.skills_dir()

    def resolved_workflow_dir(self):
        if self.workflow_dir:
            from pathlib import Path

            return Path(self.workflow_dir).expanduser()
        from omicsflow import paths

        return paths.workflows_dir()

    def uses_celery(self) -> bool:
        """Only server/hpc modes use the distributed queue."""
        return self.mode in ("server", "hpc")


def _apply_toml(values: dict) -> None:
    """Fold config.toml into the environment so Settings picks it up once.

    Kept as an env bridge rather than a second parse path so there is exactly
    one precedence implementation (pydantic-settings').
    """
    flat: dict[str, Any] = {}
    for key, value in values.items():
        if isinstance(value, dict):
            for sub_key, sub_value in value.items():
                flat[f"{key}_{sub_key}"] = sub_value
        else:
            flat[key] = value
    for key, value in flat.items():
        env_key = f"OMICSFLOW_{key.upper()}"
        if env_key in os.environ:
            continue  # explicit env wins over the file
        if isinstance(value, bool):
            os.environ[env_key] = "true" if value else "false"
        elif value is not None:
            os.environ[env_key] = str(value)


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    from omicsflow import paths

    config_file = paths.home() / "config.toml"
    if config_file.is_file():
        _apply_toml(_read_toml(config_file))
    return Settings()


def reload_settings() -> Settings:
    """Drop the cache — used by `init` after writing config.toml."""
    get_settings.cache_clear()
    return get_settings()
