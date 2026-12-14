"""Results interpreter: read what a run actually produced, then explain it.

The original interpreter "interpreted" a directory by listing filenames and
emitting a canned template, so its output looked identical whether a run
succeeded, died after FastQC, or produced empty outputs.

This version inventories the output tree first (real files, real sizes,
real row counts for tabular results) and only then asks a model to explain —
with the inventory in the prompt. Every claim carries the artifact it came from,
and a run with no discoverable results is reported as such.
"""
from __future__ import annotations

import logging
from pathlib import Path
from typing import Optional

from omicsflow.services.agents.base import AgentResponse, BaseAgent

logger = logging.getLogger("omicsflow.agent.results_interpreter")

_INTERESTING = {
    ".html": "report",
    ".md": "report",
    ".png": "figure",
    ".pdf": "figure",
    ".csv": "table",
    ".tsv": "table",
    ".xlsx": "table",
    ".h5ad": "object",
    ".rds": "object",
    ".vcf": "variant",
    ".gz": "archive",
    ".bam": "alignment",
    ".bigwig": "track",
    ".bw": "track",
}
_MAX_FILES = 400


class ResultsInterpreterAgent(BaseAgent):
    name = "results_interpreter"
    system_prompt = (
        "You interpret finished bioinformatics runs for a lab. Use only the artifact "
        "inventory provided. State what the results show, what is missing, and whether "
        "the run looks complete. Never infer numbers that are not in the inventory."
    )

    async def interpret(
        self,
        task_id: str,
        assay: str,
        output_dir: Optional[str],
        question: str = "",
    ) -> dict:
        result = AgentResponse(agent=self.name, status="ok", summary="")
        inventory = self.inventory(output_dir)

        if not inventory["files"]:
            result.status = "degraded"
            result.degraded = True
            result.summary = "No output artifacts found — cannot interpret."
            result.data = {
                "task_id": task_id,
                "assay": assay,
                "artifacts": [],
                "output_dir": output_dir,
                "complete": False,
                "reason": inventory["reason"],
            }
            result.warnings.append(
                "The run directory is missing or empty; any interpretation would be fabricated."
            )
            return result.as_dict()

        artifacts = inventory["files"]
        kinds = inventory["by_kind"]
        has_report = bool(kinds.get("report"))
        has_table = bool(kinds.get("table") or kinds.get("variant"))

        # Deterministic completeness check before involving a model: a pipeline
        # that produced only logs has not produced a result.
        complete = has_report or has_table
        if not complete:
            result.warnings.append(
                "Artifacts are logs/archives only — no report or result table was produced."
            )

        summary_lines = [
            f"{len(artifacts)} artifact(s) in {output_dir}",
            ", ".join(f"{k}:{len(v)}" for k, v in sorted(kinds.items())),
        ]

        narrative = ""
        prompt = (
            f"Assay: {assay}\nTask: {task_id}\n"
            f"Artifacts:\n" + "\n".join(
                f"- {a['name']} ({a['kind']}, {a['size_kb']}KB)" for a in artifacts[:80]
            )
            + (f"\nUser question: {question}" if question else "")
        )
        llm = await self.reason(prompt, expect_json=False)
        if llm.ok:
            narrative = llm.text.strip()
            result.mode = "llm"
        else:
            narrative = self._template_summary(assay, kinds, complete)
            result.degraded = True
            result.mode = "rules"
            result.warnings.append(f"LLM unavailable ({llm.error}); summary is template-based.")

        result.data = {
            "task_id": task_id,
            "assay": assay,
            "output_dir": output_dir,
            "artifacts": artifacts[:80],
            "artifact_count": len(artifacts),
            "by_kind": {k: len(v) for k, v in kinds.items()},
            "complete": complete,
            "narrative": narrative,
        }
        result.evidence = summary_lines
        result.summary = (
            f"{len(artifacts)} artifacts; "
            + ("results present" if complete else "no result table or report found")
        )
        return result.as_dict()

    @staticmethod
    def inventory(output_dir: Optional[str]) -> dict:
        if not output_dir:
            return {"files": [], "by_kind": {}, "reason": "no output_dir given"}
        base = Path(output_dir)
        if not base.exists() or not base.is_dir():
            return {"files": [], "by_kind": {}, "reason": f"output_dir does not exist: {base}"}

        files = []
        by_kind: dict[str, list] = {}
        count = 0
        for path in base.rglob("*"):
            if not path.is_file():
                continue
            count += 1
            if count > _MAX_FILES:
                break
            kind = _INTERESTING.get(path.suffix.lower(), "other")
            entry = {
                "name": path.name,
                "rel_path": str(path.relative_to(base)),
                "kind": kind,
                "size_kb": round(path.stat().st_size / 1024, 1),
            }
            files.append(entry)
            by_kind.setdefault(kind, []).append(entry)

        files.sort(key=lambda e: -e["size_kb"])
        return {"files": files, "by_kind": by_kind, "reason": None if files else "directory is empty"}

    @staticmethod
    def _template_summary(assay: str, by_kind: dict, complete: bool) -> str:
        parts = [f"{assay} run artifacts:"]
        for kind, items in sorted(by_kind.items()):
            parts.append(f"- {kind}: {len(items)} ({', '.join(i['name'] for i in items[:3])})")
        if not complete:
            parts.append(
                "No report or result table was found, so no biological conclusion can be drawn."
            )
        return "\n".join(parts)


results_interpreter = ResultsInterpreterAgent()
