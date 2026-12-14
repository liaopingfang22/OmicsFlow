"""Component ecosystem API — the Sage-Med-Harness style surface.

Endpoints:
  GET  /ecosystem/stats                 audit counts and risk shares
  GET  /ecosystem/components            search/filter by kind and verdict ceiling
  GET  /ecosystem/components/{id}       full component + audit card
  GET  /ecosystem/components/{id}/neighbors  relation graph traversal
  POST /ecosystem/rebuild               re-index after editing skills/workflows
  GET  /ecosystem/gates                 the frozen evaluation specs
"""
from __future__ import annotations

from fastapi import APIRouter, HTTPException, Query, status, Depends

from omicsflow.services.ecosystem import component_registry
from omicsflow.services.evaluation import answer_grounding_gate, run_acceptance_gate

from omicsflow.api.deps import require_user_when_shared
router = APIRouter(prefix="/ecosystem", tags=["Ecosystem"])


@router.get("/stats")
async def ecosystem_stats():
    """Audit summary. ``by_verdict`` is the safety picture of the catalog."""
    return component_registry.build()


@router.post("/rebuild")
async def rebuild_ecosystem(
    _user=Depends(require_user_when_shared),
):
    """Re-scan skills/workflows/modules and re-audit. Safe to call repeatedly."""
    return component_registry.build(force=True)


@router.get("/components")
async def list_components(
    q: str = Query("", description="substring match over id/name/capabilities"),
    kind: str | None = Query(None, description="skill | workflow | module | agent"),
    max_verdict: str | None = Query(
        None, description="exclude riskier components: no_risk_identified | needs_confirmation"
    ),
    limit: int = Query(20, ge=1, le=200),
):
    return {
        "query": q,
        "kind": kind,
        "max_verdict": max_verdict,
        "components": component_registry.search(q, kind=kind, max_verdict=max_verdict, limit=limit),
    }


@router.get("/components/{component_id:path}/neighbors")
async def component_neighbors(component_id: str):
    result = component_registry.neighbors(component_id)
    if not result["found"]:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Component not found")
    return result


@router.get("/components/{component_id:path}")
async def get_component(component_id: str):
    component = component_registry.get(component_id)
    if component is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Component not found")
    return component


@router.get("/gates")
async def list_gates():
    """Frozen acceptance specs with their hashes (reproducibility anchor)."""
    gates = [run_acceptance_gate("rnaseq"), answer_grounding_gate()]
    return {
        "gates": [
            {"name": g.name, "spec_hash": g.spec_hash, "frozen": g.frozen, "criteria": g.spec()["criteria"]}
            for g in gates
        ]
    }
