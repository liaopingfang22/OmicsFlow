"""Shared CLI/Web validation; fixtures contain no scientific data."""
import csv
import json
from pathlib import Path

import pytest

from omicsflow.cli import main
from omicsflow.contracts import ContractError, PipelineContract, validate_effective_inputs


@pytest.fixture
def inputs(tmp_path):
    for name in ("r1.fq", "r2.fq", "genome.fa", "genes.gtf", "tx.fa"):
        (tmp_path / name).write_text("fixture")
    sheet = tmp_path / "samples.tsv"
    with sheet.open("w", newline="") as handle:
        csv.writer(handle, delimiter="\t").writerows([
            ["sample_id", "read1", "read2"],
            ["s1", str(tmp_path / "r1.fq"), str(tmp_path / "r2.fq")],
        ])
    params = {"sample_sheet": str(sheet), "fastq_dir": str(tmp_path),
              "reference": str(tmp_path / "genome.fa"), "gtf": str(tmp_path / "genes.gtf"),
              "transcriptome": str(tmp_path / "tx.fa")}
    return sheet, params


def test_shared_validates_effective_sheet_and_returns_launch_params(inputs, tmp_path):
    sheet, params = inputs
    params["sample_sheet"] = sheet.name
    effective, rows, verdict = validate_effective_inputs("rnaseq", params, base_dir=tmp_path)
    assert verdict["status"] == "valid"
    assert effective["sample_sheet"] == str(sheet)
    assert rows[0]["sample_id"] == "s1"


def test_sheet_sources_must_agree(inputs, tmp_path):
    sheet, params = inputs
    with pytest.raises(ContractError, match="conflicting"):
        validate_effective_inputs("rnaseq", params, tmp_path / "other.tsv")
    validate_effective_inputs("rnaseq", params, sheet)


@pytest.mark.parametrize("content,match", [
    ("sample,read1,read2\ns,a,b\n", "missing columns"),
    ("sample_id\tread1\tread1\tread2\ns\ta\tb\tc\n", "duplicate"),
    ("sample_id\tread1\tread2\ns\ta\n", "malformed"),
    ("sample_id\tread1\tread2\ns\ta\tb\textra\n", "malformed"),
    ("sample_id\tread1\tread2\n\"unterminated\n", "cannot read"),
    ("sample_id,read1,read2\ns,a,b\n", "missing columns"),
])
def test_invalid_sheet_format(inputs, content, match):
    sheet, params = inputs
    sheet.write_text(content)
    with pytest.raises(ContractError, match=match):
        validate_effective_inputs("rnaseq", params)


def test_empty_and_nonexistent_effective_sheet_are_rejected(inputs, tmp_path):
    sheet, params = inputs
    sheet.write_text("sample_id\tread1\tread2\n")
    _, _, verdict = validate_effective_inputs("rnaseq", params)
    assert verdict["status"] == "invalid"
    params["sample_sheet"] = "missing.tsv"
    with pytest.raises(ContractError, match="cannot read"):
        validate_effective_inputs("rnaseq", params, base_dir=tmp_path)


def test_defaults_are_part_of_effective_validation(inputs):
    sheet, params = inputs
    contract = PipelineContract.load("rnaseq")
    contract.param_properties()["method"]["default"] = "not-a-method"
    _, _, verdict = validate_effective_inputs("rnaseq", params, contract=contract)
    assert verdict["status"] == "invalid"
    assert any(p["location"] == "params.method" for p in verdict["problems"])


def test_duplicates_and_missing_reads(inputs):
    sheet, params = inputs
    with sheet.open("a") as handle:
        handle.write("s1\t/does/not/exist\t\n")
    _, _, verdict = validate_effective_inputs("rnaseq", params)
    assert verdict["status"] == "invalid"
    assert any("duplicate" in x["message"] for x in verdict["problems"])
    assert any(x["location"] == "rows[1].read1" for x in verdict["problems"])
    assert any(x["location"] == "rows[1].read2" for x in verdict["problems"])


def test_relative_reads_are_not_assumed_relative_to_sheet(inputs):
    sheet, params = inputs
    sheet.write_text("sample_id\tread1\tread2\ns\tr1.fq\tr2.fq\n")
    _, _, verdict = validate_effective_inputs("rnaseq", params)
    assert verdict["status"] == "invalid"
    assert sum("absolute" in p["message"] for p in verdict["problems"]) == 2


def test_quoted_tsv_and_quoted_tabs_in_paths(inputs, tmp_path):
    sheet, params = inputs
    weird = tmp_path / "r\tone.fq"
    weird.touch()
    with sheet.open("w", newline="") as handle:
        csv.writer(handle, delimiter="\t").writerows([
            ["sample_id", "read1", "read2"], ["s1", str(weird), str(tmp_path / "r2.fq")]])
    _, rows, verdict = validate_effective_inputs("rnaseq", params)
    assert verdict["status"] == "valid"
    assert rows[0]["read1"] == str(weird)


def test_missing_input_parameter_file_is_checked_even_for_bare_name(inputs, tmp_path):
    _, params = inputs
    params["reference"] = "absent.fa"
    _, _, result = validate_effective_inputs("rnaseq", params, base_dir=tmp_path)
    assert result["status"] == "invalid"
    assert any(p["location"] == "params.reference" for p in result["problems"])


def test_cli_validate_params_sheet_and_conflicts(inputs, tmp_path, capsys):
    sheet, params = inputs
    paramfile = tmp_path / "params.json"
    paramfile.write_text(json.dumps(params))
    assert main(["pipeline", "validate", "rnaseq", "--params", str(paramfile)]) == 0
    sheet.write_text("sample_id\tread1\tread2\ns\tmissing\tmissing\n")
    assert main(["pipeline", "validate", "rnaseq", "--params", str(paramfile)]) == 1
    assert main(["pipeline", "validate", "rnaseq", "--params", str(paramfile),
                 "--sample-sheet", str(tmp_path / "other.tsv")]) == 2
    assert main(["pipeline", "validate", "rnaseq", "--params", str(paramfile),
                 "--set", f"sample_sheet={tmp_path / 'other.tsv'}"]) == 2


def test_run_validates_effective_sheet_before_nextflow(inputs, tmp_path, monkeypatch, capsys):
    from omicsflow.services.nextflow import NextflowService
    from omicsflow.services import pipeline_catalog

    sheet, params = inputs
    paramfile = tmp_path / "params.json"
    paramfile.write_text(json.dumps(params))
    sheet.write_text("sample_id\tread1\tread2\ns\tbad\tbad\n")
    monkeypatch.setattr(pipeline_catalog, "resolve", lambda _: {
        "available": True, "workflow": "rnaseq_workflow", "resolved_path": __file__})
    def forbidden(*args, **kwargs):
        raise AssertionError("service must not be reached for invalid inputs")
    monkeypatch.setattr(NextflowService, "__init__", forbidden)
    assert main(["run", "rnaseq", "--params", str(paramfile), "--dry-run"]) == 1
    assert "refusing to start" in capsys.readouterr().err


def test_non_rnaseq_retains_original_override_semantics(inputs, tmp_path):
    sheet, params = inputs
    csvfile = tmp_path / "generic.csv"
    csvfile.write_text("sample\nA\n")
    contract = PipelineContract("demo", input_schema={"items": {"properties": {"sample": {"type": "string"}}, "required": ["sample"]}})
    effective, rows, result = validate_effective_inputs("demo", params, csvfile, contract=contract)
    assert effective["sample_sheet"] == str(sheet)
    assert rows == [{"sample": "A"}]
    assert result["status"] == "valid"
