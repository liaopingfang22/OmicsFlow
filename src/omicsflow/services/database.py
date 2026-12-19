"""Async database session management.

The engine is created on first use, not at import. That is deliberate: importing
``omicsflow.api.main`` must succeed on a machine with no database, because
``omicsflow doctor`` and the CLI do exactly that before anything is configured.

``local`` mode defaults to SQLite (``sqlite+aiosqlite``), so a fresh install works
with no PostgreSQL. ``server``/``hpc`` modes use the PostgreSQL URL from omicsflow.config.
"""
from __future__ import annotations

import logging
from typing import AsyncIterator, Optional

from sqlalchemy.ext.asyncio import (
    AsyncEngine,
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)

logger = logging.getLogger("omicsflow.database")

_engine: Optional[AsyncEngine] = None
_session_maker: Optional[async_sessionmaker] = None


def _build_engine() -> AsyncEngine:
    from omicsflow.config import get_settings

    settings = get_settings()
    url = settings.resolved_database_url()

    kwargs: dict = {"echo": False, "future": True, "pool_pre_ping": True}

    if url.startswith("sqlite"):
        # SQLite ignores pool sizing; these connect_args keep async usage sane.
        kwargs.pop("pool_pre_ping", None)
        kwargs["connect_args"] = {"check_same_thread": False}
    else:
        kwargs["pool_size"] = settings.pool_size
        kwargs["max_overflow"] = settings.max_overflow

    logger.debug("creating engine for %s", url.split("@")[-1])
    return create_async_engine(url, **kwargs)


def get_engine() -> AsyncEngine:
    global _engine
    if _engine is None:
        _engine = _build_engine()
    return _engine


def get_session_maker() -> async_sessionmaker:
    global _session_maker
    if _session_maker is None:
        _session_maker = async_sessionmaker(
            get_engine(), class_=AsyncSession, expire_on_commit=False
        )
    return _session_maker


async def get_db() -> AsyncIterator[AsyncSession]:
    async with get_session_maker()() as session:
        try:
            yield session
        finally:
            await session.close()


async def init_db() -> None:
    """Create tables. Safe to call repeatedly."""
    from omicsflow.models.database import Base

    engine = get_engine()
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)


async def interrupt_unfinished_tasks() -> int:
    """Mark orphanable tasks without asserting that an external process stopped."""
    from sqlalchemy import case, update
    from omicsflow.models.database import Task

    message = ("Interrupted by executor shutdown or restart; external process "
               "status is unknown. No automatic restart was attempted.")
    async with get_session_maker()() as session:
        result = await session.execute(
            update(Task).where(Task.status.in_(("queued", "running"))).values(
                status="interrupted",
                error_message=case(
                    (Task.error_message.is_not(None), Task.error_message + "\n" + message),
                    else_=message,
                ),
                completed_at=None,
            )
        )
        await session.commit()
        return result.rowcount


async def close_db() -> None:
    global _engine, _session_maker
    if _engine is not None:
        await _engine.dispose()
    _engine = None
    _session_maker = None


def __getattr__(name: str):
    """Backwards-compatible ``async_session_maker`` accessor.

    Kept because older call sites imported this name directly; resolving it
    lazily preserves the "no engine at import" guarantee.
    """
    if name == "async_session_maker":
        return get_session_maker()
    if name == "engine":
        return get_engine()
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
