"""Contract and manifest tests.

The behaviours pinned here are the ones that silently rot:

* an assay with a missing required input must be *refused*, not run;
* an assay with **no** contract must report ``unvalidated`` rather than
  ``valid`` — claiming a pass we did not earn is the failure mode these tests
  exist to prevent;
* a manifest must let a reader reconstruct which inputs and tool versions
  produced a result, and must distinguish two runs that differ only in a
  parameter.
"""
import json
import sys
from pathlib import Path

import pytest

from omicsflow.contracts import (
    ContractError,
    PipelineContract,
    read_sample_sheet,
)


# ------------------------------------------------------------------- fixtures


@pytest.fixture()
def contracts_dir(tmp_path) -> Path:
    """A minimal params + input contract pair shaped like nf-core's schemas."""
    directory = tmp_path / "contracts"
    directory.mkdir()

    params_schema = {
        "$schema": "https://json-schema.org/draft/2020-12/schema",
        "title": "demo params",
        "type": "object",
        "allOf": [
            {"$ref": "#/$defs/input_output_options"},
            {"$ref": "#/$defs/analysis_options"},
        ],
        "$defs": {
            "input_output_options": {
                "title": "Input/output options",
                "type": "object",
                "required": ["fastq_dir", "sample_sheet"],
                "properties": {
                    "fastq_dir": {
                        "type": "string",
                        "format": "file-path",
                        "exists": True,
                        "errorMessage": "'fastq_dir' must be provided",
                    },
                    "sample_sheet": {"type": "string"},
                },
            },
            "analysis_options": {
                "title": "Analysis options",
                "type": "object",
                "properties": {
                    "method": {
                        "type": "string",
                        "enum": ["star_salmon", "salmon_only"],
                        "default": "star_salmon",
                    },
                    "threads": {
                        "type": "integer",
                        "minimum": 1,
                        "maximum": 16,
                        "default": 4,
                    },
                },
            },
        },
        "validate_params": True,
    }
    (directory / "demo.params.schema.json").write_text(json.dumps(params_schema))

    input_schema = {
        "$schema": "https://json-schema.org/draft/2020-12/schema",
        "type": "array",
        "items": {
            "type": "object",
            "properties": {
                "sample": {
                    "type": ["string", "integer"],
                    "pattern": r"^\S+$",
                    "errorMessage": "Sample name must be provided and cannot contain spaces",
                }
            },
            "required": ["sample"],
        },
    }
    (directory / "demo.input.schema.json").write_text(json.dumps(input_schema))
    return directory


@pytest.fixture()
def fastq_dir(tmp_path) -> Path:
    directory = tmp_path / "fastq"
    directory.mkdir()
    (directory / "S1_R1.fq.gz").write_text("x")
    return directory


# ------------------------------------------------------- contract: loading


def test_load_missing_contract_is_not_an_error(tmp_path):
    contract = PipelineContract.load("nonexistent", contracts_dir=tmp_path)
    assert contract.has_any_schema is False
    assert contract.required_params() == []


def test_load_rejects_malformed_json(tmp_path):
    (tmp_path / "broken.params.schema.json").write_text("{not json")
    with pytest.raises(ContractError):
        PipelineContract.load("broken", contracts_dir=tmp_path)


def test_required_params_collected_across_groups(contracts_dir):
    contract = PipelineContract.load("demo", contracts_dir=contracts_dir)
    assert contract.required_params() == ["fastq_dir", "sample_sheet"]


def test_defaults_come_from_all_groups(contracts_dir):
    contract = PipelineContract.load("demo", contracts_dir=contracts_dir)
    assert contract.defaults() == {"method": "star_salmon", "threads": 4}


# -------------------------------------------------- contract: validation


def test_missing_required_input_is_reported_by_name(contracts_dir):
    contract = PipelineContract.load("demo", contracts_dir=contracts_dir)
    problems = contract.validate_params({})
    locations = {p["location"] for p in problems}
    assert "params.fastq_dir" in locations
    assert "params.sample_sheet" in locations
    # the schema's own errorMessage must be surfaced, not a generic one
    assert any("must be provided" in p["message"] for p in problems)


def test_enum_violation_is_rejected(contracts_dir, fastq_dir):
    contract = PipelineContract.load("demo", contracts_dir=contracts_dir)
    problems = contract.validate_params(
        {"fastq_dir": str(fastq_dir), "sample_sheet": "s.csv", "method": "hisat2"}
    )
    assert len(problems) == 1
    assert "star_salmon" in problems[0]["message"]


def test_numeric_bounds_enforced(contracts_dir, fastq_dir):
    contract = PipelineContract.load("demo", contracts_dir=contracts_dir)
    for bad, keyword in ((0, "minimum"), (17, "maximum")):
        problems = contract.validate_params(
            {"fastq_dir": str(fastq_dir), "sample_sheet": "s.csv", "threads": bad}
        )
        assert problems and keyword in problems[0]["message"]


def test_nonexistent_path_is_reported_as_missing_path_not_missing_param(
    contracts_dir, tmp_path
):
    """A supplied-but-wrong path must not be described as "not provided"."""
    contract = PipelineContract.load("demo", contracts_dir=contracts_dir)
    problems = contract.validate_params(
        {"fastq_dir": str(tmp_path / "nowhere"), "sample_sheet": "s.csv"}
    )
    assert len(problems) == 1
    assert "does not exist" in problems[0]["message"]
    assert "must be provided" not in problems[0]["message"]


def test_boolean_is_not_accepted_as_integer(contracts_dir, fastq_dir):
    """``True`` is an int in Python; the schema says integer."""
    contract = PipelineContract.load("demo", contracts_dir=contracts_dir)
    problems = contract.validate_params(
        {"fastq_dir": str(fastq_dir), "sample_sheet": "s.csv", "threads": True}
    )
    assert problems and "expected type" in problems[0]["message"]


def test_valid_inputs_produce_valid_status(contracts_dir, fastq_dir):
    contract = PipelineContract.load("demo", contracts_dir=contracts_dir)
    result = contract.validate_all(
        {"fastq_dir": str(fastq_dir), "sample_sheet": "s.csv"}, [{"sample": "S1"}]
    )
    assert result["status"] == "valid"
    assert result["problems"] == []


def test_no_contract_reports_unvalidated_not_valid(tmp_path):
    """Absence of a schema must never be reported as a pass."""
    contract = PipelineContract.load("unknown_assay", contracts_dir=tmp_path)
    result = contract.validate_all({"anything": 1}, [{"sample": "S1"}])
    assert result["status"] == "unvalidated"
    assert result["problems"] == []
    assert result["warnings"], "an unvalidated result must explain itself"


def test_sample_sheet_without_sample_column_fails(contracts_dir, fastq_dir):
    contract = PipelineContract.load("demo", contracts_dir=contracts_dir)
    result = contract.validate_all(
        {"fastq_dir": str(fastq_dir), "sample_sheet": "s.csv"}, [{"name": "S1"}]
    )
    assert result["status"] == "invalid"
    assert any("sample" in p["location"] for p in result["problems"])


def test_sample_name_with_space_fails(contracts_dir, fastq_dir):
    contract = PipelineContract.load("demo", contracts_dir=contracts_dir)
    result = contract.validate_all(
        {"fastq_dir": str(fastq_dir), "sample_sheet": "s.csv"}, [{"sample": "S 1"}]
    )
    assert result["status"] == "invalid"


def test_empty_sample_sheet_is_an_error(contracts_dir, fastq_dir):
    contract = PipelineContract.load("demo", contracts_dir=contracts_dir)
    result = contract.validate_all(
        {"fastq_dir": str(fastq_dir), "sample_sheet": "s.csv"}, []
    )
    assert result["status"] == "invalid"
    assert any("empty" in p["message"] for p in result["problems"])


# ---------------------------------------------------- sample sheet parsing


def test_read_csv_sample_sheet(tmp_path):
    path = tmp_path / "s.csv"
    path.write_text("sample,fastq_1\nS1,a.fq.gz\nS2,b.fq.gz\n")
    assert read_sample_sheet(path) == [
        {"sample": "S1", "fastq_1": "a.fq.gz"},
        {"sample": "S2", "fastq_1": "b.fq.gz"},
    ]


def test_read_tsv_sample_sheet(tmp_path):
    path = tmp_path / "s.tsv"
    path.write_text("sample\tfastq_1\nS1\ta.fq.gz\n")
    assert read_sample_sheet(path) == [{"sample": "S1", "fastq_1": "a.fq.gz"}]


def test_short_row_pads_rather_than_shifts_columns(tmp_path):
    """A missing trailing column must not pull values into the wrong field."""
    path = tmp_path / "s.csv"
    path.write_text("sample,fastq_1,fastq_2\nS1,a.fq.gz\n")
    rows = read_sample_sheet(path)
    assert rows[0]["fastq_1"] == "a.fq.gz"
    assert rows[0]["fastq_2"] == ""


def test_missing_sample_sheet_raises(tmp_path):
    with pytest.raises(ContractError):
        read_sample_sheet(tmp_path / "absent.csv")


# -------------------------------------------------------------- manifests


@pytest.fixture()
def manifest_mod():
    import omicsflow.manifest as mod

    return mod


def test_manifest_records_contract_status_and_params(manifest_mod, tmp_path, fastq_dir):
    manifest = manifest_mod.RunManifest("run-1", "demo")
    manifest.set_params({"threads": 8})
    manifest.set_contract({"status": "valid", "checked_params": 3})
    manifest.add_input("fastq_dir", fastq_dir)
    manifest.finish("completed")

    path = manifest.write(tmp_path)
    data = json.loads(path.read_text())

    assert data["run_id"] == "run-1"
    assert data["contract"]["status"] == "valid"
    assert data["params"] == {"threads": 8}
    assert data["inputs"][0]["file_count"] == 1


def test_manifest_write_is_atomic_no_tmp_left(manifest_mod, tmp_path):
    manifest = manifest_mod.RunManifest("run-2", "demo")
    manifest.finish()
    manifest.write(tmp_path)
    assert not list(tmp_path.glob("*.tmp"))


def test_empty_dir_digest_differs_from_empty_file(manifest_mod, tmp_path):
    """An empty directory and an empty file must not share a digest."""
    empty_dir = tmp_path / "d"
    empty_dir.mkdir()
    empty_file = tmp_path / "f"
    empty_file.write_text("")

    dir_record = manifest_mod.hash_input(empty_dir)
    file_record = manifest_mod.hash_input(empty_file)

    assert dir_record["listing_sha256"] != file_record["sha256"]
    assert dir_record["kind"] == "dir"
    assert file_record["kind"] == "file"


def test_missing_input_is_recorded_as_absent(manifest_mod, tmp_path):
    record = manifest_mod.hash_input(tmp_path / "nope")
    assert record["exists"] is False


def test_tool_version_of_unknown_binary_is_explicit(manifest_mod):
    record = manifest_mod.tool_version("definitely-not-a-real-tool-xyz")
    assert record["version"] is None
    assert "not found" in record["note"]


def test_tool_version_of_python_is_captured(manifest_mod):
    """A tool that exists must yield a usable version string."""
    record = manifest_mod.tool_version(sys.executable)
    assert record["version"], f"no version captured for {sys.executable}"


def test_compare_identical_runs(manifest_mod, tmp_path, fastq_dir):
    def build():
        manifest = manifest_mod.RunManifest("run-x", "demo")
        manifest.set_params({"threads": 4})
        manifest.add_input("fastq_dir", fastq_dir)
        manifest.finish()
        return manifest.data

    assert manifest_mod.compare_manifests(build(), build())["identical"] is True


def test_compare_detects_parameter_change(manifest_mod, fastq_dir):
    first = manifest_mod.RunManifest("a", "demo")
    first.set_params({"threads": 4})
    first.add_input("fastq_dir", fastq_dir)

    second = manifest_mod.RunManifest("b", "demo")
    second.set_params({"threads": 8})
    second.add_input("fastq_dir", fastq_dir)

    diff = manifest_mod.compare_manifests(first.finish(), second.finish())
    assert diff["identical"] is False
    assert any(d["field"] == "params.threads" for d in diff["differences"])


def test_compare_ignores_run_id_and_timestamps(manifest_mod, fastq_dir):
    first = manifest_mod.RunManifest("a", "demo")
    first.add_input("fastq_dir", fastq_dir)
    second = manifest_mod.RunManifest("b", "demo")
    second.add_input("fastq_dir", fastq_dir)

    diff = manifest_mod.compare_manifests(first.finish(), second.finish())
    assert diff["identical"] is True, diff["differences"]


def test_compare_detects_input_change(manifest_mod, tmp_path):
    one = tmp_path / "one"
    one.mkdir()
    (one / "a.fq").write_text("a")

    two = tmp_path / "two"
    two.mkdir()
    (two / "a.fq").write_text("a")
    (two / "b.fq").write_text("b")  # an extra sample

    first = manifest_mod.RunManifest("1", "demo")
    first.add_input("fastq_dir", one)
    second = manifest_mod.RunManifest("2", "demo")
    second.add_input("fastq_dir", two)

    diff = manifest_mod.compare_manifests(first.finish(), second.finish())
    assert diff["identical"] is False
    assert any(d["field"].startswith("inputs.") for d in diff["differences"])


# ------------------------------------------------ shipped contracts sanity


def test_every_available_pipeline_has_a_readable_contract():
    """Bundled contracts must parse, or `run` would fail at the last moment."""
    from omicsflow.services.pipeline_catalog import list_pipelines

    data = list_pipelines()
    for entry in data["pipelines"]:
        if not entry["available"]:
            continue
        contract = PipelineContract.load(entry["assay"])
        assert isinstance(contract.has_any_schema, bool)
        if contract.has_any_schema:
            assert contract.source, "a loaded contract must name its source file"


# ---------------------------------------------------------------------------
# Default-path resolution
#
# Every other test here passes ``contracts_dir=`` explicitly. That let a real
# bug through: the shipped schemas live under the *package* (they are published
# specifications, not downloaded content), but ``assets_dir()`` pointed at
# ``$HOME``, so a clean install loaded zero contracts and the CLI reported
# ``UNVALIDATED`` for every assay. These tests deliberately do not pass
# ``contracts_dir`` so the shipped location is what gets exercised.
# ---------------------------------------------------------------------------


def test_shipped_contract_loads_without_explicit_dir():
    """The bundled rnaseq contract must be discoverable by default."""
    contract = PipelineContract.load("rnaseq")
    assert contract is not None, (
        "rnaseq contract not found on the default path; a clean install would "
        "report UNVALIDATED for every assay"
    )
    # ``required`` is derived during validation, not stored as an attribute:
    # validating an empty parameter set must therefore complain about every
    # mandatory input rather than silently passing.
    result = contract.validate_all({}, None)
    assert result["status"] == "invalid", (
        "shipped rnaseq contract accepted an empty parameter set"
    )
    assert len(result["problems"]) >= 5, (
        f"expected the 5 mandatory rnaseq inputs, got {len(result['problems'])}"
    )


def test_shipped_contracts_cover_every_available_workflow():
    """Every assay with a workflow on disk must load a contract by default.

    Note this goes through ``PipelineContract.load`` WITHOUT ``contracts_dir``,
    i.e. the same resolution the CLI uses. A version of this test that read
    ``paths.bundled_assets()`` directly would bypass ``assets_dir()`` and stay
    green even when the CLI could not see any contract — it would assert the
    file exists on disk rather than that the loader can find it.
    """
    from omicsflow.services.pipeline_catalog import list_pipelines

    data = list_pipelines()
    unvalidated = []
    for entry in data["pipelines"]:
        if not entry["available"]:
            continue
        contract = PipelineContract.load(entry["assay"])
        # ``load`` NEVER returns None: with no schema files it hands back an
        # empty contract, so ``contract is None`` is a tautology that would stay
        # green even when nothing loaded. Ask the contract what it actually
        # knows instead: an empty param set must be REJECTED by a real schema.
        status = contract.validate_all({}, None)["status"]
        if status == "unvalidated":
            unvalidated.append(entry["assay"])
    assert not unvalidated, (
        f"available pipelines whose contract is empty on the default path "
        f"(UNVALIDATED means no schema was found): {unvalidated}"
    )


def test_contract_loader_and_cli_agree_on_the_same_directory():
    """The loader's default dir must be the one the CLI actually reads.

    Guards against a refactor that fixes the path in one place only. This is the
    assertion that would have caught the original defect: the schemas were on
    disk *and* the loader looked somewhere else.
    """
    from omicsflow import paths
    from omicsflow.contracts import _contracts_dir_for_default_path

    loader_dir = Path(_contracts_dir_for_default_path()).resolve()
    shipped_dir = (paths.bundled_assets() / "contracts").resolve()
    assert loader_dir == shipped_dir, (
        f"loader reads {loader_dir} but the schemas ship in {shipped_dir}; "
        "a clean install would report UNVALIDATED for every assay"
    )


# ---------------------------------------------------------------------------
# Reproducibility: resume, container provenance, manifest comparison
#
# These guard the claim "two runs of the same data can be shown to be the same
# run". The failure mode to avoid is a comparator that returns identical=True
# because it never looked at the fields that differ.
# ---------------------------------------------------------------------------


def test_build_command_adds_resume_and_report(tmp_path, monkeypatch):
    import shlex

    from omicsflow.services.nextflow import NextflowService
    from omicsflow.services.paths import StorageLayout

    root = tmp_path / "runs"
    monkeypatch.setattr(StorageLayout, "output_dir", property(lambda self: root))
    monkeypatch.setattr(NextflowService, "workflow_dir", property(lambda self: tmp_path))
    workflow = tmp_path / "rnaseq_workflow.nf"
    workflow.write_text("workflow {}")
    svc = NextflowService()
    plain = svc.build_command("rnaseq_workflow", {}, {}, "r1", resume=False)

    assert "-resume" not in plain
    assert "-with-report" in plain
    with pytest.raises(ValueError, match="history"):
        svc.build_command("rnaseq_workflow", {}, {}, "r1", resume=True)

    # Match an actual invocation to a specific historical session, not the most
    # recent arbitrary session selected by a bare -resume flag.
    session = "12345678-1234-1234-1234-123456789abc"
    history = root / "r1" / ".nextflow" / "history"
    history.parent.mkdir()
    history.write_text(
        "2020-01-01\tERR\t" + plain[plain.index("-name") + 1]
        + "\t-\thash\t" + session + "\tnextflow run "
        + shlex.quote(str(workflow)) + "\n"
    )
    resumed = svc.build_command("rnaseq_workflow", {}, {}, "r1", resume=True)
    assert resumed[resumed.index("-resume") + 1] == session
    assert resumed[resumed.index("-name") + 1] != plain[plain.index("-name") + 1]
    assert resumed[resumed.index("-w") + 1] == plain[plain.index("-w") + 1]
    assert "-with-report" in resumed


def test_build_command_does_not_duplicate_nf_suffix():
    """Passing 'x.nf' must not produce 'x.nf.nf'."""
    from omicsflow.services.nextflow import NextflowService

    svc = NextflowService()
    argv = svc.build_command("rnaseq_workflow.nf", {}, {}, "r1")
    assert sum("rnaseq_workflow" in part for part in argv) == 1


def test_manifest_records_pipeline_source_digest(tmp_path):
    from omicsflow.manifest import RunManifest

    wf = tmp_path / "wf.nf"
    wf.write_text("process A { }", encoding="utf-8")

    m = RunManifest("r1", "demo")
    m.set_pipeline_source(wf)
    data = m.finish()
    assert data["pipeline_source"]["sha256"], "pipeline script digest was not recorded"


def test_compare_detects_changed_pipeline_source(tmp_path):
    """A changed workflow script must make two runs non-identical."""
    from omicsflow.manifest import RunManifest, compare_manifests

    wf = tmp_path / "wf.nf"
    wf.write_text("version 1", encoding="utf-8")
    a = RunManifest("r1", "demo")
    a.set_pipeline_source(wf)
    a.set_params({"threads": 8})
    first = a.finish()

    wf.write_text("version 2", encoding="utf-8")
    b = RunManifest("r2", "demo")
    b.set_pipeline_source(wf)
    b.set_params({"threads": 8})
    second = b.finish()

    result = compare_manifests(first, second)
    assert result["identical"] is False
    assert any(d["field"] == "pipeline_source.sha256" for d in result["differences"])


def test_compare_detects_changed_container_image():
    """Same inputs, different image = different result; must not be 'identical'."""
    from omicsflow.manifest import RunManifest, compare_manifests

    a = RunManifest("r1", "demo")
    a.add_container("STAR_ALIGN", "docker://biocontainers/star:2.7.11b--h5ca1c30_1")
    first = a.finish()

    b = RunManifest("r2", "demo")
    b.add_container("STAR_ALIGN", "docker://biocontainers/star:2.7.10a--h9ee0642_0")
    second = b.finish()

    result = compare_manifests(first, second)
    assert result["identical"] is False
    assert any("containers.STAR_ALIGN" in d["field"] for d in result["differences"])


def test_compare_reports_identical_for_a_true_rerun(tmp_path):
    """The positive case still works — otherwise the comparator always says 'no'."""
    from omicsflow.manifest import RunManifest, compare_manifests

    wf = tmp_path / "wf.nf"
    wf.write_text("process A { }", encoding="utf-8")

    def make(run_id):
        m = RunManifest(run_id, "demo")
        m.set_pipeline_source(wf)
        m.set_params({"threads": 8, "method": "star_salmon"})
        m.add_container("STAR_ALIGN", "docker://star:2.7.11b")
        return m.finish()

    result = compare_manifests(make("r1"), make("r2"))
    assert result["identical"] is True, result["differences"]


def test_manifest_cli_exit_code_signals_difference(tmp_path, capsys):
    """`manifest compare` must exit 1 when runs differ — callers rely on it."""
    import json as _json

    from omicsflow import cli
    from omicsflow.manifest import RunManifest

    wf = tmp_path / "wf.nf"
    wf.write_text("v1", encoding="utf-8")
    a = RunManifest("r1", "demo"); a.set_pipeline_source(wf); pa = a.finish()
    (tmp_path / "a.json").write_text(_json.dumps(pa), encoding="utf-8")

    wf.write_text("v2", encoding="utf-8")
    b = RunManifest("r2", "demo"); b.set_pipeline_source(wf); pb = b.finish()
    (tmp_path / "b.json").write_text(_json.dumps(pb), encoding="utf-8")

    rc = cli.main(["manifest", "compare", str(tmp_path / "a.json"), str(tmp_path / "b.json")])
    assert rc == 1, "compare must exit non-zero when the runs differ"
