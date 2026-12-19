from contextlib import asynccontextmanager
from datetime import datetime, timezone
from fastapi import FastAPI, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
import logging

from omicsflow import paths
from omicsflow.config import get_settings
from omicsflow.services.database import init_db, close_db, get_engine, interrupt_unfinished_tasks
from omicsflow.services.lifecycle_lock import LifecycleLock
from omicsflow.services.logging_config import setup_logging
from omicsflow.middleware import (
    RequestTracingMiddleware,
    RateLimitMiddleware,
    SecurityHeadersMiddleware,
    global_exception_handler,
)
from omicsflow.api import api_router

settings = get_settings()

# Setup logging
setup_logging(
    level="DEBUG" if settings.debug else "INFO",
    json_format=not settings.debug,
)
logger = logging.getLogger("omicsflow")

_start_time = datetime.now(timezone.utc)


@asynccontextmanager
async def lifespan(app: FastAPI):
    import asyncio
    from omicsflow.services import task_queue

    logger.info("OmicsFlow starting up...")
    # Use the actual engine URL: an engine may have been created during import.
    lock = LifecycleLock(
        get_engine().url.render_as_string(hide_password=False),
        settings.mode,
        task_queue.settings.resolved_output_dir(),
    )
    lock.acquire()
    initialized = False
    try:
        await init_db()
        initialized = True
        count = await interrupt_unfinished_tasks()
        # Discard stale in-memory status after an earlier lifespan in this process.
        task_queue._tasks.clear()
        logger.info("Database initialized; marked %d unfinished tasks interrupted", count)
        yield
    finally:
        try:
            if initialized:
                logger.info("OmicsFlow shutting down...")
                # Stop local bookkeeping before changing persisted state. Cancelling
                # an asyncio task does not prove its subprocess has terminated.
                executions = [task for task in task_queue._executions.values() if not task.done()]
                for task in executions:
                    task.cancel()
                if executions:
                    await asyncio.gather(*executions, return_exceptions=True)
                await interrupt_unfinished_tasks()
                # A later lifespan in the same process must not expose stale status.
                task_queue._tasks.clear()
        finally:
            try:
                await close_db()
            finally:
                lock.release()
                logger.info("Database connections closed; lifecycle lock released")


app = FastAPI(
    title=settings.app_name,
    description="BioSkills Based Bioinformatics Analysis Platform API",
    version=settings.version,
    lifespan=lifespan,
)

# Exception handler
app.add_exception_handler(Exception, global_exception_handler)

# Security middleware
app.add_middleware(SecurityHeadersMiddleware)
app.add_middleware(RateLimitMiddleware, requests_per_minute=settings.rate_limit_rpm)
app.add_middleware(RequestTracingMiddleware)

# CORS - restrict in production
if settings.debug:
    cors_origins = ["*"]
else:
    cors_origins = [o.strip() for o in settings.cors_origins.split(",") if o.strip()] if settings.cors_origins else ["http://localhost:3000"]
    if not cors_origins:
        cors_origins = ["http://localhost:3000"]
    logger.info(f"CORS origins (production): {cors_origins}")

# Security: warn if default secret key
if settings.secret_key in ("change-me", "your-secret-key", ""):
    logger.warning("⚠️  SECRET_KEY is using default value! Change it in production!")
app.add_middleware(
    CORSMiddleware,
    allow_origins=cors_origins,
    allow_credentials=True,
    allow_methods=["GET", "POST", "PUT", "DELETE"],
    allow_headers=["Authorization", "Content-Type"],
)

# Production mode warning: if cors_origins is non-empty and doesn't contain "*"
if cors_origins and "*" not in cors_origins:
    logger.warning(
        f"🔒 Production mode: CORS restricted to {cors_origins}. "
        "Ensure all required origins are included in CORS_ORIGINS env var."
    )

app.include_router(api_router, prefix="/api/v1")


@app.get("/health")
async def health_check():
    from omicsflow.services.task_queue import _tasks as active_tasks
    from omicsflow.services.websocket import get_ws_manager

    uptime = (datetime.now(timezone.utc) - _start_time).total_seconds()

    return {
        "status": "healthy",
        "app": settings.app_name,
        "version": settings.version,
        "mode": settings.mode,
        "uptime_seconds": int(uptime),
        "active_tasks": len(active_tasks),
        "ws_connections": get_ws_manager().active_connections,
        "debug": settings.debug,
    }


# --------------------------------------------------------------------------
# Frontend hosting
#
# The web UI is served by the same process so `pip install` + `omicsflow serve`
# is genuinely self-contained. Ordering matters: every /api route above is
# registered first, and the SPA catch-all is added last, so it can never shadow
# an API endpoint.
# --------------------------------------------------------------------------
_WEB = paths.web_dist()

if _WEB.is_dir() and (_WEB / "index.html").is_file():
    from fastapi.responses import FileResponse
    from fastapi.staticfiles import StaticFiles

    if (_WEB / "assets").is_dir():
        app.mount("/assets", StaticFiles(directory=_WEB / "assets"), name="assets")

    @app.get("/{full_path:path}", include_in_schema=False)
    async def spa_fallback(full_path: str):
        """Serve a real file when it exists, else index.html for client routing."""
        candidate = (_WEB / full_path).resolve()
        try:
            candidate.relative_to(_WEB.resolve())
        except ValueError:
            candidate = _WEB  # path traversal attempt -> ignore
        if candidate.is_file():
            return FileResponse(candidate)
        return FileResponse(_WEB / "index.html")

    logger.info("Serving web UI from %s", _WEB)
else:
    @app.get("/")
    async def root():
        """API-only install: describe what is available."""
        return {
            "app": settings.app_name,
            "version": settings.version,
            "mode": settings.mode,
            "docs": "/docs",
            "health": "/health",
            "web_ui": "not bundled",
        }

    logger.info("Web UI not bundled; running API-only (see /docs)")
