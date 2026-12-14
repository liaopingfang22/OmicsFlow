"""Async database engine and session factory.

The engine is created **lazily**. The original module built it at import time,
which made ``import api.main`` require a reachable PostgreSQL driver and a
configured URL — so the API, the OpenAPI schema and every test were coupled to
a live database. Deferring creation keeps import side-effect free; the first
real request or ``init_db()`` call provisions it.
"""
from __future__ import annotations

import logging
from typing import AsyncGenerator, Optional

from sqlalchemy.ext.asyncio import (
    AsyncEngine,
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)

from config import get_settings

logger = logging.getLogger("omicsflow.database")

_engine: Optional[AsyncEngine] = None
_session_maker: Optional[async_sessionmaker[AsyncSession]] = None


def get_engine() -> AsyncEngine:
    """Return the process-wide engine, creating it on first use."""
    global _engine
    if _engine is None:
        settings = get_settings()
        url = settings.database_url
        kwargs: dict = {"echo": settings.debug, "pool_pre_ping": True, "future": True}
        # SQLite (used by tests) does not accept pool sizing arguments.
        if not url.startswith("sqlite"):
            kwargs["pool_size"] = settings.pool_size
            kwargs["max_overflow"] = settings.max_overflow
        _engine = create_async_engine(url, **kwargs)
        logger.info("Database engine created for %s", url.split("@")[-1])
    return _engine


def get_session_maker() -> async_sessionmaker[AsyncSession]:
    global _session_maker
    if _session_maker is None:
        _session_maker = async_sessionmaker(
            get_engine(),
            class_=AsyncSession,
            expire_on_commit=False,
        )
    return _session_maker


async def get_db() -> AsyncGenerator[AsyncSession, None]:
    async with get_session_maker()() as session:
        try:
            yield session
        finally:
            await session.close()


async def init_db() -> None:
    from models.database import Base

    async with get_engine().begin() as conn:
        await conn.run_sync(Base.metadata.create_all)


async def close_db() -> None:
    global _engine, _session_maker
    if _engine is not None:
        await _engine.dispose()
        _engine = None
        _session_maker = None


class _SessionMakerProxy:
    """Backwards-compatible stand-in for the old module-level session maker.

    Older call sites do ``from services.database import async_session_maker``
    and call it directly. Binding the real maker at import time is what we are
    avoiding, so this proxy forwards each call to the lazily built factory.
    """

    def __call__(self, *args, **kwargs):
        return get_session_maker()(*args, **kwargs)


async_session_maker = _SessionMakerProxy()
