"""Pipeline advisor: recommend a pipeline *and cite the documents it used*.

The previous advisor was a dict lookup from assay name to a canned sentence.
This version retrieves matching skill documents, maps them to a registered
pipeline, and reports the evidence — plus what it does not know (organism,
read config) rather than inventing defaults.
"""
from __future__ import annotations

import logging
from typing import Optional

from omicsflow.services.agents.base import AgentResponse, BaseAgent

logger = logging.getLogger("omicsflow.agent.pipeline_advisor")

# Registered pipelines come from the single catalog so a recommendation can
# never point at a workflow file that does not exist (see services/pipeline_catalog.py).
from omicsflow.services.pipeline_catalog import DECLARED as PIPELINE_REGISTRY  # noqa: E402


class PipelineAdvisorAgent(BaseAgent):
    name = "pipeline_advisor"
    system_prompt = (
        "You are a bioinformatics pipeline advisor. Recommend one registered pipeline "
        "for the described assay and organism. State required inputs and the main "
        "failure risks. Do not invent tool versions or claim anything was run."
    )

    async def recommend(
        self,
        assay: str,
        organism: Optional[str] = None,
        paired_end: Optional[bool] = None,
        question: str = "",
    ) -> dict:
        pipeline = PIPELINE_REGISTRY.get(assay)
        hits = self.skill_evidence(f"{assay} pipeline workflow {question}".strip(), limit=4)
        result = AgentResponse(agent=self.name, status="ok", summary="")

        missing = []
        if not organism:
            missing.append("organism")
        if paired_end is None:
            missing.append("paired_end")

        if pipeline is None:
            result.status = "degraded"
            result.summary = f"No registered pipeline for assay '{assay}'."
            result.warnings.append(
                "The assay was not mapped to a workflow file in PIPELINE_REGISTRY; "
                "select a pipeline manually."
            )
            result.data = {"assay": assay, "candidates": list(PIPELINE_REGISTRY)}
            result.evidence = self.evidence_ids(hits)
            return result.as_dict()

        workflow_exists = self._workflow_exists(pipeline["workflow"])
        if not workflow_exists:
            result.warnings.append(
                f"Workflow entry '{pipeline['workflow']}' is not present on disk; "
                "the recommendation is a plan, not a runnable configuration."
            )

        data = {
            "assay": assay,
            "recommended_pipeline": assay,
            "label": pipeline.get("label", assay),
            "workflow_file": pipeline["workflow"],
            "workflow_available": workflow_exists,
            "tools": pipeline["tools"],
            "organism": organism,
            "paired_end": paired_end,
            "required_inputs": ["fastq_dir", "sample_sheet", "reference_genome"],
            "missing_inputs": missing,
            "supporting_skills": [
                {"name": h["name"], "category": h["category"], "score": h["score"]} for h in hits
            ],
            "risks": self._risks(assay, paired_end, organism),
        }

        result.data = data
        result.evidence = self.evidence_ids(hits)
        result.summary = (
            f"Recommended '{assay}' ({pipeline['workflow']}) using {', '.join(pipeline['tools'][:3])}."
        )
        if missing:
            result.warnings.append(f"Missing inputs: {', '.join(missing)} — defaults were not assumed.")
        return result.as_dict()

    def _workflow_exists(self, rel: str) -> bool:
        try:
            from omicsflow.services.paths import storage_layout

            base = storage_layout.workflow_dir
            target = base / rel
            if rel.endswith("/"):
                return target.is_dir()
            return target.exists()
        except Exception:  # noqa: BLE001
            return False

    @staticmethod
    def _risks(assay: str, paired_end: Optional[bool], organism: Optional[str]) -> list[str]:
        risks = []
        if assay in ("rnaseq", "smrna") and paired_end is False:
            risks.append("Single-end input: strandedness cannot be inferred; pass --stranded explicitly.")
        if assay in ("wgs", "wes", "somatic") and not organism:
            risks.append("No organism given: reference build choice is unresolved.")
        if assay == "scrnaseq":
            risks.append("10x chemistry version determines the barcode whitelist; verify before running.")
        if assay == "amplicon":
            risks.append("Primer region (V3-V4 / V4) changes the expected amplicon length and trimming.")
        return risks


pipeline_advisor = PipelineAdvisorAgent()
