"""Frozen evaluation gate.

Sage-Med-Harness's second core mechanism is a **frozen independent evaluator**:
criteria are fixed before a run, the evaluator does not see the composer's
optimisation state, and only observable traces/outputs are graded. That is what
stops a platform from "improving" a workflow by quietly loosening its own
acceptance bar.

``EvaluationGate`` implements that in a small, auditable form:

  * a spec declares criteria; ``freeze()`` hashes it and refuses later edits;
  * ``evaluate()`` grades only artefacts + metrics that exist on disk;
  * a missing artefact is a **failure of that criterion**, never a skip;
  * the receipt records the spec hash, so a pass is reproducible later.

Gates are used for two things here: judging a pipeline run before its results
are released, and judging an agent answer before it is presented as grounded.
"""
from __future__ import annotations

import hashlib
import json
import logging
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, Optional

logger = logging.getLogger("omicsflow.evaluation")


@dataclass
class Criterion:
    id: str
    description: str
    # One of: "artifact_exists" | "artifact_glob" | "metric_threshold" | "custom"
    kind: str
    params: dict = field(default_factory=dict)
    required: bool = True


@dataclass
class CriterionResult:
    id: str
    passed: bool
    detail: str
    observed: Optional[dict] = None

    def as_dict(self) -> dict:
        return {
            "id": self.id,
            "passed": self.passed,
            "detail": self.detail,
            "observed": self.observed,
        }


class GateFrozenError(RuntimeError):
    """Raised when a frozen spec is modified."""


class EvaluationGate:
    def __init__(self, name: str, criteria: list[Criterion]) -> None:
        self.name = name
        self._criteria = list(criteria)
        self._frozen = False
        self._spec_hash: Optional[str] = None
        self._custom: dict[str, Callable[[dict], tuple[bool, str, dict]]] = {}

    # ------------------------------------------------------------------ spec
    def register_custom(self, criterion_id: str, fn: Callable[[dict], tuple[bool, str, dict]]) -> None:
        if self._frozen:
            raise GateFrozenError("cannot register a check on a frozen gate")
        self._custom[criterion_id] = fn

    def spec(self) -> dict:
        return {
            "name": self.name,
            "criteria": [
                {
                    "id": c.id,
                    "description": c.description,
                    "kind": c.kind,
                    "params": c.params,
                    "required": c.required,
                }
                for c in self._criteria
            ],
        }

    def freeze(self) -> str:
        """Lock the spec and return its hash.

        After this point the criteria cannot change; callers must build a new
        gate to change the bar, which leaves an auditable trail of two specs.
        """
        payload = json.dumps(self.spec(), sort_keys=True, separators=(",", ":"))
        self._spec_hash = hashlib.sha256(payload.encode()).hexdigest()
        self._frozen = True
        logger.info("Gate %s frozen at %s", self.name, self._spec_hash[:12])
        return self._spec_hash

    @property
    def frozen(self) -> bool:
        return self._frozen

    @property
    def spec_hash(self) -> Optional[str]:
        return self._spec_hash

    # -------------------------------------------------------------- evaluate
    def evaluate(
        self,
        output_dir: Optional[str] = None,
        metrics: Optional[dict] = None,
        context: Optional[dict] = None,
    ) -> dict:
        if not self._frozen:
            # Grading against an unfrozen spec is not reproducible.
            return {
                "gate": self.name,
                "status": "refused",
                "reason": "Spec is not frozen; call freeze() before evaluating.",
                "passed": False,
            }

        base = Path(output_dir) if output_dir else None
        metrics = metrics or {}
        context = context or {}
        results: list[CriterionResult] = []

        for criterion in self._criteria:
            try:
                results.append(self._run_one(criterion, base, metrics, context))
            except Exception as exc:  # noqa: BLE001 - a broken check is not a pass
                results.append(
                    CriterionResult(criterion.id, False, f"check raised {type(exc).__name__}: {exc}")
                )

        required = [r for r, c in zip(results, self._criteria) if c.required]
        passed = all(r.passed for r in required)

        return {
            "gate": self.name,
            "status": "pass" if passed else "fail",
            "passed": passed,
            "spec_hash": self._spec_hash,
            "criteria_total": len(results),
            "criteria_passed": sum(1 for r in results if r.passed),
            "results": [r.as_dict() for r in results],
            "failed_required": [r.id for r, c in zip(results, self._criteria) if c.required and not r.passed],
        }

    def _run_one(self, c: Criterion, base: Optional[Path], metrics: dict, context: dict) -> CriterionResult:
        if c.kind == "artifact_exists":
            rel = c.params.get("path", "")
            if base is None:
                return CriterionResult(c.id, False, "no output_dir supplied", {"base": None})
            target = base / rel
            return CriterionResult(
                c.id, target.exists(), f"{rel} {'found' if target.exists() else 'missing'}", {"path": str(target)}
            )

        if c.kind == "artifact_glob":
            pattern = c.params.get("pattern", "*")
            min_count = int(c.params.get("min_count", 1))
            if base is None:
                return CriterionResult(c.id, False, "no output_dir supplied", {"base": None})
            hits: list[str] = []
            # Support brace alternation like "*.{html,csv}": pathlib.glob does not,
            # and a literal brace pattern silently matched nothing.
            patterns = _expand_braces(pattern)
            for pat in patterns:
                hits.extend(sorted(p.name for p in base.rglob(pat)))
            hits = sorted(set(hits))
            ok = len(hits) >= min_count
            return CriterionResult(
                c.id,
                ok,
                f"{len(hits)} match(es) for {pattern} (need >= {min_count})",
                {"matches": hits[:10], "patterns": patterns},
            )

        if c.kind == "metric_threshold":
            key = c.params.get("metric", "")
            op = c.params.get("op", ">=")
            threshold = c.params.get("value")
            if key not in metrics or metrics[key] is None:
                # Absence of the metric is a failure: an unmeasured criterion
                # must never be scored as satisfied.
                return CriterionResult(c.id, False, f"metric '{key}' was not observed", {"available": sorted(metrics)})
            value = metrics[key]
            passed = _compare(value, op, threshold)
            return CriterionResult(
                c.id, passed, f"{key}={value} {op} {threshold} -> {'ok' if passed else 'violated'}", {"value": value}
            )

        if c.kind == "custom":
            fn = self._custom.get(c.id)
            if fn is None:
                return CriterionResult(c.id, False, f"no custom check registered for {c.id}")
            ok, detail, observed = fn(context)
            return CriterionResult(c.id, bool(ok), detail, observed)

        return CriterionResult(c.id, False, f"unknown criterion kind '{c.kind}'")


def _expand_braces(pattern: str) -> list[str]:
    """Expand ``*.{html,csv,md}`` into separate glob patterns.

    ``pathlib.Path.glob`` treats braces literally, so a brace pattern matches
    nothing — which would make a gate fail for the wrong reason.
    """
    import itertools
    import re

    match = re.search(r"\{([^{}]*)\}", pattern)
    if not match:
        return [pattern]
    options = [o.strip() for o in match.group(1).split(",") if o.strip()]
    head, tail = pattern[: match.start()], pattern[match.end() :]
    out = []
    for option in options:
        out.extend(_expand_braces(f"{head}{option}{tail}"))
    return out or [pattern]


def _compare(value, op: str, threshold) -> bool:
    try:
        v, t = float(value), float(threshold)
    except (TypeError, ValueError):
        return False
    return {
        ">=": v >= t,
        ">": v > t,
        "<=": v <= t,
        "<": v < t,
        "==": v == t,
        "!=": v != t,
    }.get(op, False)


# --------------------------------------------------------------- presets -----
def run_acceptance_gate(assay: str) -> EvaluationGate:
    """Gate a finished pipeline run before its results are released."""
    gate = EvaluationGate(
        name=f"run_acceptance:{assay}",
        criteria=[
            Criterion(
                id="has_report_or_table",
                description="the run produced a report or a result table",
                kind="artifact_glob",
                params={"pattern": "*.{html,csv,tsv,md}", "min_count": 1},
            ),
            Criterion(
                id="has_multiqc",
                description="MultiQC summary is present so QC can be inspected",
                kind="artifact_glob",
                params={"pattern": "multiqc_data.json", "min_count": 1},
                required=False,
            ),
        ],
    )
    gate.freeze()
    return gate


def answer_grounding_gate() -> EvaluationGate:
    """Gate an agent answer: claims must carry evidence ids."""
    gate = EvaluationGate(
        name="answer_grounding",
        criteria=[
            Criterion(
                id="cites_evidence",
                description="the answer names at least one evidence item",
                kind="custom",
            ),
            Criterion(
                id="not_degraded",
                description="the answer was not produced by a degraded path",
                kind="custom",
            ),
        ],
    )

    gate.register_custom(
        "cites_evidence",
        lambda ctx: (
            len(ctx.get("evidence") or []) > 0,
            f"{len(ctx.get('evidence') or [])} evidence item(s)",
            {"evidence": (ctx.get("evidence") or [])[:5]},
        ),
    )
    gate.register_custom(
        "not_degraded",
        lambda ctx: (
            not ctx.get("degraded", False),
            "degraded" if ctx.get("degraded") else "full-fidelity path",
            {"degraded": ctx.get("degraded", False)},
        ),
    )
    gate.freeze()
    return gate
