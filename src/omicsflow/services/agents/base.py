"""Agent base class and shared contracts.

The original "6 agents" were keyword lookups that always returned
``confidence: 0.9`` and never consulted the skill corpus. That makes a wrong
recommendation indistinguishable from a right one — the most dangerous failure
mode for a lab platform, because downstream work inherits the error silently.

Every agent here must therefore:
  * return an ``evidence`` list naming what the decision rests on
    (skill documents, file observations, config facts);
  * return ``degraded=True`` plus a reason when it ran without an LLM, instead
    of presenting a heuristic as a model judgement;
  * never claim an action was executed — only what it recommends.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Optional


@dataclass
class AgentResponse:
    agent: str
    status: str  # "ok" | "degraded" | "error"
    summary: str
    data: dict = field(default_factory=dict)
    evidence: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    degraded: bool = False
    mode: str = "rules"  # "rules" | "llm"

    def as_dict(self) -> dict:
        return {
            "agent": self.agent,
            "status": self.status,
            "mode": self.mode,
            "summary": self.summary,
            "data": self.data,
            "evidence": self.evidence,
            "warnings": self.warnings,
            "degraded": self.degraded,
        }


class BaseAgent:
    """Common LLM-aware scaffolding.

    Subclasses implement ``heuristic()`` (always available) and may use
    ``reason()`` for the model-backed path.
    """

    name = "base"
    system_prompt = "You are a bioinformatics assistant."

    def __init__(self) -> None:
        from omicsflow.services.llm import llm_client

        self.llm = llm_client

    async def reason(self, prompt: str, expect_json: bool = True):
        return await self.llm.complete(prompt, self.system_prompt, expect_json=expect_json)

    def skill_evidence(self, query: str, limit: int = 3) -> list[dict]:
        """Retrieve grounding documents for a decision.

        Returning identifiers here (rather than paraphrased content) is what
        makes a recommendation auditable: the reviewer can open the same file.
        """
        try:
            from omicsflow.services.skills_index import skills_index

            return skills_index.search(query, limit=limit)
        except Exception:  # noqa: BLE001
            return []

    def evidence_ids(self, hits: list[dict]) -> list[str]:
        return [f"skill:{h['name']}" for h in hits]
