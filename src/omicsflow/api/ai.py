"""AI API: conversational assistant, intent routing and skill retrieval.

``/chat`` previously raised at request time (it imported a module that did not
exist). Skill lookup now goes through the BM25 index instead of a name list, so
``/skills`` can actually search 440 documents.
"""
from __future__ import annotations

from typing import Optional

from fastapi import APIRouter, HTTPException, Query, status
from pydantic import BaseModel

from omicsflow.services.ai_chat import ai_chat_service
from omicsflow.services.skills_index import skills_index

router = APIRouter(prefix="/ai", tags=["AI Analysis"])


class IntentRequest(BaseModel):
    message: str


class ChatRequest(BaseModel):
    message: str
    session_id: Optional[str] = None


@router.post("/intent")
async def analyze_intent(request: IntentRequest):
    """Deterministic assay router. Kept because callers rely on it being cheap."""
    from omicsflow.services.ai_chat import _rule_intent

    return _rule_intent(request.message)


@router.post("/chat")
async def chat(request: ChatRequest):
    """Conversational assistant. Degrades to rules when no LLM key is set."""
    import uuid

    session_id = request.session_id or str(uuid.uuid4())[:8]
    return await ai_chat_service.chat(session_id, request.message)


@router.get("/skills/stats")
async def skill_stats():
    """Index health: how many documents are searchable, and from where."""
    return skills_index.stats()


@router.get("/skills/categories")
async def skill_categories():
    return {"categories": skills_index.categories()}


@router.get("/skills")
async def list_skills(
    category: Optional[str] = None,
    q: str = Query("", description="free-text search over name/description/body"),
    limit: int = Query(20, ge=1, le=200),
):
    """List or search the skill corpus.

    With ``q`` this is a BM25 search; without it, a plain listing.
    """
    if q:
        return {
            "query": q,
            "results": skills_index.search(q, limit=limit, category=category),
        }
    names = list(skills_index.names(category))[:limit]
    return {"count": len(names), "skills": names}


@router.get("/skills/{skill_name}")
async def get_skill(skill_name: str):
    """Full skill document plus its metadata."""
    meta = skills_index.metadata(skill_name)
    body = skills_index.read(skill_name)
    if body is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Skill not found")
    return {"metadata": meta, "content": body}
