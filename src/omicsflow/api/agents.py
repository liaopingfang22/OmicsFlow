"""Agent API: expose the six agents with their evidence and degradation state.

These endpoints are the honest replacement for the old "agent" story: every
response says which evidence it used, whether it ran with or without an LLM, and
what it could not determine.
"""
from __future__ import annotations

from typing import Optional

from fastapi import APIRouter, Depends, HTTPException, status
from pydantic import BaseModel, Field

from omicsflow.api.deps import get_current_active_user, require_user_when_shared
from omicsflow.models.database import User

from omicsflow.services.agents.data_steward import data_steward
from omicsflow.services.agents.literature_agent import literature_agent
from omicsflow.services.agents.orchestrator import orchestrator
from omicsflow.services.agents.param_optimizer import param_optimizer
from omicsflow.services.agents.pipeline_advisor import pipeline_advisor
from omicsflow.services.agents.qc_sentinel import qc_sentinel
from omicsflow.services.agents.results_interpreter import results_interpreter
from omicsflow.services.evaluation import answer_grounding_gate
from omicsflow.services.pipeline_catalog import list_pipelines

router = APIRouter(prefix="/agents", tags=["Agents"])


# --------------------------------------------------------------------- models
class IntakeRequest(BaseModel):
    fastq_files: list[str] = Field(..., description="absolute paths to FASTQ files")
    metadata: Optional[dict] = None
    include_literature: bool = True


class AdviseRequest(BaseModel):
    assay: str
    organism: Optional[str] = None
    paired_end: Optional[bool] = None
    question: str = ""


class OptimizeRequest(BaseModel):
    assay: str
    total_size_gb: Optional[float] = None
    sample_count: Optional[int] = None
    input_dir: Optional[str] = None


class InterpretRequest(BaseModel):
    task_id: str
    assay: str
    output_dir: Optional[str] = None
    question: str = ""


class QCRequest(BaseModel):
    metrics: dict = Field(default_factory=dict)
    assay: str = ""


class LiteratureRequest(BaseModel):
    assay: str
    limit: int = Field(5, ge=1, le=20)
    query: Optional[str] = None


class PlanRequest(BaseModel):
    assay: str
    organism: Optional[str] = None
    question: str = ""
    total_size_gb: Optional[float] = None
    sample_count: Optional[int] = None
    include_literature: bool = False


# ------------------------------------------------------------------ endpoints
@router.get("/catalog")
async def pipelines_catalog():
    """Registered pipelines and whether their workflow file exists on disk."""
    return list_pipelines()


@router.post("/intake")
async def intake(request: IntakeRequest,
    _user=Depends(require_user_when_shared),
):
    """Identify incoming data, then advise a pipeline from that identity."""
    return await orchestrator.on_new_data(
        request.fastq_files, request.metadata, include_literature=request.include_literature
    )


@router.post("/advise")
async def advise(request: AdviseRequest,
    _user=Depends(require_user_when_shared),
):
    return await pipeline_advisor.recommend(
        request.assay,
        organism=request.organism,
        paired_end=request.paired_end,
        question=request.question,
    )


@router.post("/optimize")
async def optimize(request: OptimizeRequest,
    _user=Depends(require_user_when_shared),
):
    data_info = {
        k: v
        for k, v in {
            "total_size_gb": request.total_size_gb,
            "sample_count": request.sample_count,
            "input_dir": request.input_dir,
        }.items()
        if v is not None
    }
    return await param_optimizer.optimize(request.assay, data_info)


@router.post("/interpret")
async def interpret(request: InterpretRequest,
    _user=Depends(require_user_when_shared),
):
    return await results_interpreter.interpret(
        request.task_id, request.assay, request.output_dir, request.question
    )


@router.post("/qc")
async def qc(request: QCRequest,
    _user=Depends(require_user_when_shared),
):
    return await qc_sentinel.check(request.metrics, request.assay)


@router.post("/literature")
async def literature(request: LiteratureRequest,
    _user=Depends(require_user_when_shared),
):
    return await literature_agent.get_references(request.assay, request.limit, request.query)


@router.post("/plan")
async def plan(request: PlanRequest,
    _user=Depends(require_user_when_shared),
):
    data_info = {
        k: v
        for k, v in {"total_size_gb": request.total_size_gb, "sample_count": request.sample_count}.items()
        if v is not None
    }
    return await orchestrator.full_analysis_plan(
        request.assay,
        organism=request.organism,
        question=request.question,
        data_info=data_info,
        include_literature=request.include_literature,
    )


@router.post("/grounding-check")
async def grounding_check(payload: dict,
    _user=Depends(require_user_when_shared),
):
    """Grade an agent answer against the frozen grounding gate.

    Used by reviewers: an answer without evidence ids does not pass, and the
    response includes the spec hash so the verdict is reproducible.
    """
    gate = answer_grounding_gate()
    return gate.evaluate(context=payload)
