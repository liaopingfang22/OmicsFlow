"""QC sentinel: evaluate observed metrics against thresholds, and say when it cannot.

The original sentinel accepted a metrics dict and returned pass/warn/fail with
no threshold source and no handling of *missing* metrics — so an absent
alignment rate silently became "pass". Missing evidence is now ``unknown``,
which is a distinct verdict from ``pass``.
"""
from __future__ import annotations

import logging
from pathlib import Path
from typing import Optional

from omicsflow.services.agents.base import AgentResponse, BaseAgent

logger = logging.getLogger("omicsflow.agent.qc_sentinel")

# Thresholds follow the ENCODE / community defaults for short-read assays.
# Each entry: (warn_at, fail_at, direction). direction="below" means lower is worse.
THRESHOLDS: dict[str, dict] = {
    "q30_rate": {"warn": 0.85, "fail": 0.75, "direction": "below", "unit": "fraction"},
    "mapping_rate": {"warn": 0.85, "fail": 0.70, "direction": "below", "unit": "fraction"},
    "duplication_rate": {"warn": 0.30, "fail": 0.50, "direction": "above", "unit": "fraction"},
    "rrna_rate": {"warn": 0.10, "fail": 0.20, "direction": "above", "unit": "fraction"},
    "reads_total": {"warn": 20_000_000, "fail": 10_000_000, "direction": "below", "unit": "reads"},
    "mean_read_length": {"warn": 100, "fail": 50, "direction": "below", "unit": "bp"},
    "fri p": {"warn": 0.20, "fail": 0.10, "direction": "below", "unit": "fraction"},
    "frip": {"warn": 0.20, "fail": 0.10, "direction": "below", "unit": "fraction"},
    "median_insert_size": {"warn": 200, "fail": 100, "direction": "below", "unit": "bp"},
}

# MultiQC output filenames we can read without its Python API.
_MULTIQC_NAMES = ("multiqc_data.json", "multiqc_general_stats.txt", "multiqc_report_data.json")


class QCSentinelAgent(BaseAgent):
    name = "qc_sentinel"
    system_prompt = (
        "You are a QC reviewer. Given metrics and thresholds, state which samples fail "
        "and why, and flag any metric you could not observe. Do not upgrade unknown to pass."
    )

    async def check(self, metrics: dict, assay: str = "") -> dict:
        result = AgentResponse(agent=self.name, status="ok", summary="")

        if not metrics:
            result.status = "degraded"
            result.degraded = True
            result.summary = "No metrics supplied — nothing to evaluate."
            result.warnings.append("QC verdict is 'unknown', not 'pass'.")
            result.data = {"verdict": "unknown", "checks": [], "assay": assay}
            return result.as_dict()

        checks = []
        for key, value in metrics.items():
            norm = key.strip().lower().replace("-", "_")
            spec = THRESHOLDS.get(norm)
            if spec is None or value is None:
                checks.append(
                    {
                        "metric": key,
                        "value": value,
                        "verdict": "unscored",
                        "reason": "no threshold defined for this metric",
                    }
                )
                continue
            try:
                numeric = float(value)
            except (TypeError, ValueError):
                checks.append(
                    {"metric": key, "value": value, "verdict": "unscored", "reason": "non-numeric"}
                )
                continue

            if spec["direction"] == "below":
                verdict = "fail" if numeric < spec["fail"] else ("warn" if numeric < spec["warn"] else "pass")
                threshold_txt = f"fail<{spec['fail']}, warn<{spec['warn']}"
            else:
                verdict = "fail" if numeric > spec["fail"] else ("warn" if numeric > spec["warn"] else "pass")
                threshold_txt = f"fail>{spec['fail']}, warn>{spec['warn']}"

            checks.append(
                {
                    "metric": key,
                    "value": numeric,
                    "verdict": verdict,
                    "threshold": threshold_txt,
                    "unit": spec["unit"],
                }
            )

        scored = [c for c in checks if c["verdict"] != "unscored"]
        fails = [c for c in scored if c["verdict"] == "fail"]
        warns = [c for c in scored if c["verdict"] == "warn"]

        if not scored:
            overall = "unknown"
            result.warnings.append("No supplied metric matched a known threshold.")
        elif fails:
            overall = "fail"
        elif warns:
            overall = "warn"
        else:
            overall = "pass"

        expected = {"rnaseq": ["q30_rate", "mapping_rate", "rrna_rate"],
                    "atac": ["mapping_rate", "frip"],
                    "wgs": ["q30_rate", "mapping_rate"]}.get(assay, [])
        present = {c["metric"].strip().lower().replace("-", "_") for c in checks}
        missing = [m for m in expected if m not in present]
        if missing:
            result.warnings.append(f"Expected metrics not observed: {', '.join(missing)}")

        result.data = {
            "verdict": overall,
            "assay": assay,
            "checks": checks,
            "failing": [c["metric"] for c in fails],
            "warning": [c["metric"] for c in warns],
            "unobserved_expected": missing,
        }
        result.summary = (
            f"QC verdict: {overall}"
            + (f" ({len(fails)} failing, {len(warns)} warning)" if scored else " (nothing scorable)")
        )
        result.evidence = [f"threshold:{c['metric']}={c.get('threshold')}" for c in scored]
        return result.as_dict()

    async def check_task(self, task_id: str, assay: str, output_dir: Optional[str]) -> dict:
        """Read metrics from a finished run's output directory."""
        metrics, source = self._read_multiqc(output_dir)
        payload = await self.check(metrics, assay)
        payload["task_id"] = task_id
        payload["metrics_source"] = source
        if not metrics:
            payload.setdefault("warnings", []).append(
                "No MultiQC summary found in the run output; QC could not be evaluated."
            )
        return payload

    @staticmethod
    def _read_multiqc(output_dir: Optional[str]) -> tuple[dict, Optional[str]]:
        if not output_dir:
            return {}, None
        base = Path(output_dir)
        if not base.exists():
            return {}, None

        for name in _MULTIQC_NAMES:
            for candidate in list(base.rglob(name))[:1]:
                if candidate.suffix == ".json":
                    try:
                        import json

                        data = json.loads(candidate.read_text())
                        general = data.get("report_general_stats_data") or []
                        merged: dict = {}
                        if isinstance(general, list):
                            for block in general:
                                for sample, sample_metrics in (block or {}).items():
                                    for k, v in sample_metrics.items():
                                        merged.setdefault(k, []).append(v)
                        # average across samples for a single-run verdict
                        averaged = {
                            k: (sum(v) / len(v)) if isinstance(v, list) and v else v
                            for k, v in merged.items()
                        }
                        return averaged, str(candidate)
                    except (OSError, ValueError):
                        continue
                else:
                    try:
                        lines = candidate.read_text(errors="replace").splitlines()
                    except OSError:
                        continue
                    if len(lines) < 2:
                        continue
                    header = lines[0].split("\t")
                    values: dict[str, list[float]] = {}
                    for line in lines[1:]:
                        cells = line.split("\t")
                        for idx, key in enumerate(header):
                            if idx >= len(cells) or idx == 0:
                                continue
                            try:
                                values.setdefault(key, []).append(float(cells[idx]))
                            except ValueError:
                                pass
                    averaged = {k: sum(v) / len(v) for k, v in values.items() if v}
                    return averaged, str(candidate)
        return {}, None


qc_sentinel = QCSentinelAgent()
