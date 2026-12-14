"""Agent orchestrator.

The orchestrator now threads *observations* between agents instead of calling
each one with static defaults. Two rules it enforces:

1. A downstream agent never receives a fabricated upstream result. If the data
   steward could not identify the assay, the advisor is told the assay is
   unknown rather than being handed "rnaseq" (which the old code did via
   ``metadata.get("organism", "Homo sapiens")`` style defaults).
2. Each stage contributes its own warnings and evidence to one trace, so a
   reviewer can see which conclusion rested on which observation.

``full_analysis_plan`` returns a plan; it never claims anything ran.
"""
from __future__ import annotations

import logging
import time
from typing import Optional

from omicsflow.services.agents.data_steward import data_steward
from omicsflow.services.agents.literature_agent import literature_agent
from omicsflow.services.agents.param_optimizer import param_optimizer
from omicsflow.services.agents.pipeline_advisor import pipeline_advisor
from omicsflow.services.agents.qc_sentinel import qc_sentinel
from omicsflow.services.agents.results_interpreter import results_interpreter

logger = logging.getLogger("omicsflow.orchestrator")


class AgentOrchestrator:
    """Coordinates the specialised agents across the task lifecycle."""

    async def on_new_data(
        self,
        fastq_files: list,
        metadata: Optional[dict] = None,
        include_literature: bool = True,
    ) -> dict:
        """Intake: identify the data, then advise a pipeline from that identity."""
        started = time.time()
        analysis = await data_steward.analyze(fastq_files, metadata)

        assay = analysis["data"].get("assay", "unknown")
        advice = await pipeline_advisor.recommend(
            assay,
            organism=(metadata or {}).get("organism"),
            paired_end=analysis["data"].get("paired_end"),
        )

        literature = None
        if include_literature and assay != "unknown":
            literature = await literature_agent.get_references(assay)

        trace = self._trace(
            [
                ("data_steward", analysis),
                ("pipeline_advisor", advice),
                *([("literature_agent", literature)] if literature else []),
            ],
            started,
        )
        return {
            "event": "new_data",
            "assay": assay,
            "data_analysis": analysis,
            "pipeline_recommendation": advice,
            "literature": literature,
            "trace": trace,
        }

    async def on_task_start(self, assay: str, data_info: Optional[dict] = None) -> dict:
        """Sizing: derive resources from measured inputs and host capacity."""
        started = time.time()
        optimized = await param_optimizer.optimize(assay, data_info or {})
        return {
            "event": "task_start",
            "assay": assay,
            "optimized_params": optimized,
            "trace": self._trace([("param_optimizer", optimized)], started),
        }

    async def on_task_complete(
        self,
        task_id: str,
        assay: str,
        output_dir: Optional[str],
        question: str = "",
    ) -> dict:
        """Review: interpret artifacts and evaluate observed QC."""
        started = time.time()
        interpretation = await results_interpreter.interpret(task_id, assay, output_dir, question)
        qc = await qc_sentinel.check_task(task_id, assay, output_dir)

        # If QC found no metrics, say so once at the top level as well.
        blocked = qc.get("data", {}).get("verdict") in (None, "unknown")

        return {
            "event": "task_complete",
            "task_id": task_id,
            "assay": assay,
            "interpretation": interpretation,
            "qc_check": qc,
            "qc_unavailable": blocked,
            "trace": self._trace(
                [("results_interpreter", interpretation), ("qc_sentinel", qc)], started
            ),
        }

    async def full_analysis_plan(
        self,
        assay: str,
        organism: Optional[str] = None,
        question: str = "",
        data_info: Optional[dict] = None,
        include_literature: bool = False,
    ) -> dict:
        """A plan only: pipeline + sizing + (optionally) references."""
        started = time.time()
        advice = await pipeline_advisor.recommend(assay, organism=organism, question=question)
        params = await param_optimizer.optimize(assay, data_info or {})
        literature = (
            await literature_agent.get_references(assay) if include_literature else None
        )

        stages = [("pipeline_advisor", advice), ("param_optimizer", params)]
        if literature:
            stages.append(("literature_agent", literature))

        return {
            "assay": assay,
            "organism": organism,
            "pipeline": advice,
            "resources": params,
            "literature": literature,
            "is_plan": True,
            "note": "This is a recommendation. No pipeline was executed and no result is implied.",
            "trace": self._trace(stages, started),
        }

    @staticmethod
    def _trace(stages: list[tuple[str, dict]], started: float) -> dict:
        degraded = [name for name, payload in stages if payload.get("degraded")]
        warnings = [
            f"{name}: {w}" for name, payload in stages for w in payload.get("warnings", []) or []
        ]
        return {
            "stages": [name for name, _ in stages],
            "degraded_stages": degraded,
            "warnings": warnings,
            "elapsed_seconds": round(time.time() - started, 3),
            "all_degraded_free": not degraded,
        }


orchestrator = AgentOrchestrator()
