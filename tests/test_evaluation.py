"""Tests for the frozen evaluation gate (the Sage-Med-Harness transplant)."""
import pytest

from omicsflow.services.evaluation import (
    Criterion,
    EvaluationGate,
    GateFrozenError,
    answer_grounding_gate,
    run_acceptance_gate,
)


def _gate(**params):
    return EvaluationGate(
        name="t",
        criteria=[
            Criterion(
                id="has_output",
                description="an output table exists",
                kind="artifact_glob",
                params=params or {"pattern": "*.csv", "min_count": 1},
            )
        ],
    )


def test_unfrozen_gate_refuses_to_evaluate(tmp_path):
    gate = _gate()
    result = gate.evaluate(output_dir=str(tmp_path))
    assert result["status"] == "refused"
    assert result["passed"] is False


def test_freeze_produces_a_stable_hash():
    a, b = _gate(), _gate()
    assert a.freeze() == b.freeze()


def test_frozen_gate_rejects_spec_changes():
    gate = _gate()
    gate.freeze()
    with pytest.raises(GateFrozenError):
        gate.register_custom("x", lambda ctx: (True, "", {}))


def test_passes_when_artifact_present(tmp_path):
    (tmp_path / "counts.csv").write_text("a\n1\n")
    gate = _gate()
    gate.freeze()
    result = gate.evaluate(output_dir=str(tmp_path))
    assert result["status"] == "pass"


def test_fails_when_artifact_absent(tmp_path):
    gate = _gate()
    gate.freeze()
    result = gate.evaluate(output_dir=str(tmp_path))
    assert result["status"] == "fail"
    assert "has_output" in result["failed_required"]


def test_missing_metric_fails_rather_than_skips():
    gate = EvaluationGate(
        name="m",
        criteria=[Criterion(id="q30", description="q30", kind="metric_threshold",
                            params={"metric": "q30_rate", "op": ">=", "value": 0.85})],
    )
    gate.freeze()
    result = gate.evaluate(metrics={})
    assert result["passed"] is False
    assert "not observed" in result["results"][0]["detail"]


def test_metric_threshold_respects_the_operator():
    gate = EvaluationGate(
        name="m",
        criteria=[Criterion(id="q30", description="q30", kind="metric_threshold",
                            params={"metric": "q30_rate", "op": ">=", "value": 0.85})],
    )
    gate.freeze()
    assert gate.evaluate(metrics={"q30_rate": 0.90})["passed"] is True
    assert gate.evaluate(metrics={"q30_rate": 0.80})["passed"] is False


def test_optional_criterion_does_not_block():
    gate = EvaluationGate(
        name="o",
        criteria=[
            Criterion(id="req", description="r", kind="metric_threshold",
                      params={"metric": "x", "op": ">=", "value": 1}, required=True),
            Criterion(id="opt", description="o", kind="metric_threshold",
                      params={"metric": "y", "op": ">=", "value": 1}, required=False),
        ],
    )
    gate.freeze()
    result = gate.evaluate(metrics={"x": 5})
    assert result["passed"] is True
    assert result["criteria_passed"] == 1


def test_raising_check_is_a_failure_not_a_pass():
    gate = EvaluationGate(name="c", criteria=[Criterion(id="boom", description="d", kind="custom")])
    gate.register_custom("boom", lambda ctx: (_ for _ in ()).throw(ValueError("bad")))
    gate.freeze()
    result = gate.evaluate(context={})
    assert result["passed"] is False
    assert "ValueError" in result["results"][0]["detail"]


def test_grounding_gate_requires_evidence():
    gate = answer_grounding_gate()
    assert gate.evaluate(context={"evidence": [], "degraded": False})["passed"] is False
    assert gate.evaluate(context={"evidence": ["skill:x"], "degraded": False})["passed"] is True


def test_grounding_gate_rejects_degraded_answers():
    gate = answer_grounding_gate()
    result = gate.evaluate(context={"evidence": ["skill:x"], "degraded": True})
    assert result["passed"] is False
    assert "not_degraded" in result["failed_required"]


def test_run_acceptance_gate_reads_real_files(tmp_path):
    gate = run_acceptance_gate("rnaseq")
    assert gate.evaluate(output_dir=str(tmp_path))["status"] == "fail"
    (tmp_path / "multiqc_report.html").write_text("<html/>")
    assert gate.evaluate(output_dir=str(tmp_path))["status"] == "pass"
