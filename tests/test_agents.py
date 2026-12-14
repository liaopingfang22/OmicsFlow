"""Tests for the agent layer.

The point of these tests is the *epistemic* contract: an agent that cannot
observe something must say so, and must never upgrade "unknown" to "pass".
"""
import gzip
import textwrap

import pytest

from omicsflow.services.agents.data_steward import DataStewardAgent
from omicsflow.services.agents.param_optimizer import ParamOptimizerAgent
from omicsflow.services.agents.pipeline_advisor import PipelineAdvisorAgent
from omicsflow.services.agents.qc_sentinel import QCSentinelAgent
from omicsflow.services.agents.results_interpreter import ResultsInterpreterAgent


# --------------------------------------------------------------------- helpers
def write_fastq(path, seq_len=100, header="@A00123:1:H7:1:1101:1000:1000", n_records=1):
    with gzip.open(path, "wt") as fh:
        for i in range(n_records):
            seq = "A" * seq_len
            fh.write(f"{header} {i}\n{seq}\n+\n{'I' * seq_len}\n")
    return path


# ---------------------------------------------------------------- data steward
@pytest.mark.asyncio
async def test_steward_detects_10x_geometry(tmp_path):
    write_fastq(tmp_path / "s1_R1.fastq.gz", seq_len=28)
    write_fastq(tmp_path / "s1_R2.fastq.gz", seq_len=91)
    agent = DataStewardAgent()
    out = await agent.analyze([str(tmp_path / "s1_R1.fastq.gz"), str(tmp_path / "s1_R2.fastq.gz")])
    assert out["data"]["assay"] == "scrnaseq"
    assert out["data"]["paired_end"] is True
    assert "10x" in out["data"]["confidence_basis"]


@pytest.mark.asyncio
async def test_steward_does_not_guess_bulk_assay(tmp_path):
    """Bulk RNA-seq and WGS are indistinguishable from name + length alone."""
    write_fastq(tmp_path / "a_R1.fastq.gz", seq_len=150)
    write_fastq(tmp_path / "a_R2.fastq.gz", seq_len=150)
    agent = DataStewardAgent()
    out = await agent.analyze([str(tmp_path / "a_R1.fastq.gz"), str(tmp_path / "a_R2.fastq.gz")])
    assert out["data"]["assay"] == "unknown"
    assert out["data"]["confidence"] < 0.5
    assert any("ambiguous" in w or "confidence" in w.lower() for w in out["warnings"])


@pytest.mark.asyncio
async def test_steward_uses_declared_metadata_when_no_signature(tmp_path):
    write_fastq(tmp_path / "a_R1.fastq.gz", seq_len=150)
    write_fastq(tmp_path / "a_R2.fastq.gz", seq_len=150)
    agent = DataStewardAgent()
    out = await agent.analyze(
        [str(tmp_path / "a_R1.fastq.gz"), str(tmp_path / "a_R2.fastq.gz")],
        metadata={"assay": "RNA-seq"},
    )
    assert out["data"]["assay"] == "rnaseq"
    assert out["data"]["confidence"] < 0.9, "a declared label must not reach 10x-level confidence"


@pytest.mark.asyncio
async def test_steward_reports_unreadable_input(tmp_path):
    bad = tmp_path / "broken_R1.fastq.gz"
    bad.write_bytes(b"not gzip at all")
    agent = DataStewardAgent()
    out = await agent.analyze([str(bad)])
    assert out["status"] == "error"
    assert "parse" in out["summary"].lower()


@pytest.mark.asyncio
async def test_steward_empty_input_is_an_error():
    agent = DataStewardAgent()
    out = await agent.analyze([])
    assert out["status"] == "error"


# ------------------------------------------------------------------- advisor
@pytest.mark.asyncio
async def test_advisor_flags_missing_inputs_instead_of_defaulting():
    agent = PipelineAdvisorAgent()
    out = await agent.recommend("rnaseq")
    assert out["data"]["recommended_pipeline"] == "rnaseq"
    assert set(out["data"]["missing_inputs"]) == {"organism", "paired_end"}
    assert any("Missing inputs" in w for w in out["warnings"])


@pytest.mark.asyncio
async def test_advisor_reports_unknown_assay():
    agent = PipelineAdvisorAgent()
    out = await agent.recommend("proteomics_from_mars")
    assert out["status"] == "degraded"
    assert out["data"]["candidates"]


@pytest.mark.asyncio
async def test_advisor_states_whether_workflow_exists_on_disk():
    agent = PipelineAdvisorAgent()
    out = await agent.recommend("tcr")  # declared in catalog but no workflow file
    assert "workflow_available" in out["data"]
    if not out["data"]["workflow_available"]:
        assert any("not present on disk" in w for w in out["warnings"])


@pytest.mark.asyncio
async def test_advisor_cites_skills():
    agent = PipelineAdvisorAgent()
    out = await agent.recommend("rnaseq", organism="Homo sapiens", paired_end=True)
    assert out["evidence"], "a recommendation must name its supporting documents"


# ----------------------------------------------------------------- optimizer
@pytest.mark.asyncio
async def test_optimizer_marks_placeholder_when_size_unknown():
    agent = ParamOptimizerAgent()
    out = await agent.optimize("rnaseq", {})
    assert out["data"]["is_estimate"] is True
    assert any("placeholder" in w for w in out["warnings"])


@pytest.mark.asyncio
async def test_optimizer_scales_with_input_size():
    agent = ParamOptimizerAgent()
    small = await agent.optimize("rnaseq", {"total_size_gb": 2})
    large = await agent.optimize("rnaseq", {"total_size_gb": 200})
    assert large["data"]["memory_gb"] >= small["data"]["memory_gb"]


@pytest.mark.asyncio
async def test_optimizer_never_exceeds_host_memory():
    agent = ParamOptimizerAgent()
    out = await agent.optimize("metagenomics", {"total_size_gb": 500})
    host_mem = out["data"]["host"].get("mem_total_gb")
    if host_mem:
        assert out["data"]["memory_gb"] <= host_mem


# --------------------------------------------------------------------- qc
@pytest.mark.asyncio
async def test_qc_missing_metrics_is_unknown_not_pass():
    agent = QCSentinelAgent()
    out = await agent.check({}, "rnaseq")
    assert out["data"]["verdict"] == "unknown"
    assert out["degraded"] is True
    assert any("not 'pass'" in w for w in out["warnings"])


@pytest.mark.asyncio
async def test_qc_scores_known_metrics():
    agent = QCSentinelAgent()
    out = await agent.check({"q30_rate": 0.95, "mapping_rate": 0.95}, "rnaseq")
    assert out["data"]["verdict"] == "pass"


@pytest.mark.asyncio
async def test_qc_fails_on_low_mapping_rate():
    agent = QCSentinelAgent()
    out = await agent.check({"mapping_rate": 0.5}, "rnaseq")
    assert out["data"]["verdict"] == "fail"
    assert "mapping_rate" in out["data"]["failing"]


@pytest.mark.asyncio
async def test_qc_unscored_metric_is_not_silently_dropped():
    agent = QCSentinelAgent()
    out = await agent.check({"some_made_up_metric": 42}, "rnaseq")
    assert out["data"]["verdict"] == "unknown"
    assert any(c["verdict"] == "unscored" for c in out["data"]["checks"])


@pytest.mark.asyncio
async def test_qc_task_without_output_dir_says_it_could_not_evaluate(tmp_path):
    agent = QCSentinelAgent()
    out = await agent.check_task("t1", "rnaseq", str(tmp_path / "missing"))
    assert out["data"]["verdict"] == "unknown"
    assert out["metrics_source"] is None
    assert any("could not be evaluated" in w for w in out["warnings"])


# -------------------------------------------------------------- interpreter
@pytest.mark.asyncio
async def test_interpreter_refuses_to_interpret_empty_directory(tmp_path):
    agent = ResultsInterpreterAgent()
    out = await agent.interpret("t1", "rnaseq", str(tmp_path))
    assert out["status"] == "degraded"
    assert out["data"]["complete"] is False
    assert any("fabricated" in w for w in out["warnings"])


@pytest.mark.asyncio
async def test_interpreter_lists_real_artifacts(tmp_path):
    (tmp_path / "multiqc_report.html").write_text("<html></html>")
    (tmp_path / "counts.csv").write_text("gene,count\nA,1\n")
    agent = ResultsInterpreterAgent()
    out = await agent.interpret("t1", "rnaseq", str(tmp_path))
    kinds = out["data"]["by_kind"]
    assert kinds.get("report") == 1
    assert kinds.get("table") == 1
    assert out["data"]["complete"] is True


@pytest.mark.asyncio
async def test_interpreter_flags_logs_only_run(tmp_path):
    (tmp_path / "run.log").write_text("started\nfailed\n")
    agent = ResultsInterpreterAgent()
    out = await agent.interpret("t1", "rnaseq", str(tmp_path))
    assert out["data"]["complete"] is False
    assert any("no report or result table" in w.lower() or "result table" in w.lower()
               for w in out["warnings"])


@pytest.mark.asyncio
async def test_interpreter_missing_directory(tmp_path):
    agent = ResultsInterpreterAgent()
    out = await agent.interpret("t1", "rnaseq", str(tmp_path / "nope"))
    assert out["status"] == "degraded"
    assert out["data"]["artifacts"] == []
