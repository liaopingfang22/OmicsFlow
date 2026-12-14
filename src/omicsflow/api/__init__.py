"""API package: single registration point for all routers.

Import order matters — FastAPI registers ``/skills/{name}`` style routes in
declaration order, so static sub-paths must be declared before parameters. That
is handled inside each module; this file only wires the prefixes.
"""
from fastapi import APIRouter

from omicsflow.api import (
    agents,
    ai,
    auth,
    datasets,
    ecosystem,
    pipelines,
    projects,
    public_data,
    results,
    sequencers,
    skills,
    tasks,
)

api_router = APIRouter()

api_router.include_router(auth.router)
api_router.include_router(datasets.router)
api_router.include_router(tasks.router)
api_router.include_router(pipelines.router)
api_router.include_router(skills.router)
api_router.include_router(ai.router)
api_router.include_router(agents.router)
api_router.include_router(ecosystem.router)
api_router.include_router(sequencers.router)
api_router.include_router(projects.router)
api_router.include_router(results.router)
api_router.include_router(public_data.router)

__all__ = ["api_router"]
