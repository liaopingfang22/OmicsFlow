"""Tests for src/omicsflow/assets/wdl/ (WDL/Cromwell adapter assets).

History: developed under temp/hephaestus_wdl/ (team convention: workflow-side
tests outside the repo tests/ tree), promoted into tests/ on 2026-12-19 by
Zeus's ruling so the full pytest baseline covers them, together with the
pyproject.toml package-data addition for ``assets/wdl/**``.

Covers tools/wdl_adapt.py behaviour, the static honesty guarantees of
image_registry_map.json, cromwell_local91.conf, and the smoke case files, plus
the packaging contract that the wdl assets ship inside the wheel.

Run:
  cd /public/xalab/liaopingfang/OmicsFlow
  PYTHONPATH=src /public/home/liaopingfang/miniconda3/envs/omicsflow/bin/python \
      -m pytest tests/test_wdl_adapt.py -q
"""
from __future__ import annotations

import importlib.util
import json
import subprocess
import sys
from pathlib import Path

import pytest

from omicsflow import paths

WDL_DIR = paths.bundled_assets() / "wdl"
TOOL_PATH = WDL_DIR / "tools" / "wdl_adapt.py"

EXPECTED_WDL_ASSETS = [
    "README.md",
    "cromwell_local91.conf",
    "image_registry_map.json",
    "smoke/run_smoke.sh",
    "smoke/smoke_inputs.json",
    "smoke/smoke_local.wdl",
    "tools/wdl_adapt.py",
]


def _load_tool():
    spec = importlib.util.spec_from_file_location("wdl_adapt", TOOL_PATH)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    # dataclasses resolves annotations via sys.modules[cls.__module__]; the
    # module must be registered before exec or @dataclass explodes.
    sys.modules["wdl_adapt"] = mod
    spec.loader.exec_module(mod)
    return mod


@pytest.fixture(scope="module")
def adapt():
    return _load_tool()


SAMPLE_WDL = """version 1.0

task a {
  command <<<
    echo hi
  >>>
  runtime {
    docker: "us.gcr.io/broad-gotc-prod/gatk:4.6.1.0"
    memory: "2 GiB"
  }
}

task b {
  runtime {
    docker: "ubuntu:22.04"
  }
}

task c {
  runtime {
    container: "python:3.11"
  }
}
"""


# ---------------------------------------------------------------------------
# packaging contract: the wdl assets ship with the package
# ---------------------------------------------------------------------------

def test_wdl_assets_are_bundled():
    """assets/wdl/** is declared in pyproject package-data; every file that
    exists in the source tree must be reachable through bundled_assets() too,
    otherwise a clean wheel install silently loses the adapter assets."""
    present = [p.relative_to(WDL_DIR).as_posix() for p in WDL_DIR.rglob("*") if p.is_file()]
    for rel in EXPECTED_WDL_ASSETS:
        assert rel in present, f"missing from bundled assets: {rel}"
        assert (WDL_DIR / rel).stat().st_size > 0, f"bundled asset is empty: {rel}"


# ---------------------------------------------------------------------------
# inventory
# ---------------------------------------------------------------------------

def test_inventory_finds_all_refs_and_lines(adapt):
    refs = adapt.inventory(SAMPLE_WDL)
    assert [(r.attr, r.image) for r in refs] == [
        ("docker", "us.gcr.io/broad-gotc-prod/gatk:4.6.1.0"),
        ("docker", "ubuntu:22.04"),
        ("container", "python:3.11"),
    ]
    # 1-based line numbers must point at the actual lines
    lines = SAMPLE_WDL.splitlines()
    for r in refs:
        assert r.image in lines[r.line - 1]


# ---------------------------------------------------------------------------
# map-images
# ---------------------------------------------------------------------------

def test_map_images_exact_override_rewrites_only_that_ref(adapt):
    mapping = {
        "image_overrides": {
            "us.gcr.io/broad-gotc-prod/gatk:4.6.1.0": {
                "target": "docker.1ms.run/gatk:4.6.1.0",
                "status": "verified",
            }
        }
    }
    new_text, report = adapt.map_images(SAMPLE_WDL, mapping)
    assert "docker.1ms.run/gatk:4.6.1.0" in new_text
    # untouched refs stay byte-identical
    assert 'docker: "ubuntu:22.04"' in new_text
    assert 'container: "python:3.11"' in new_text
    assert {r["from"] for r in report["rewritten"]} == {
        "us.gcr.io/broad-gotc-prod/gatk:4.6.1.0"
    }
    # container: refs are image refs too (Cromwell-92 workaround form) -> unmapped
    assert [u["image"] for u in report["unmapped"]] == ["ubuntu:22.04", "python:3.11"]


def test_map_images_unmapped_refs_never_silently_changed(adapt):
    new_text, report = adapt.map_images(SAMPLE_WDL, {})
    assert new_text == SAMPLE_WDL
    assert len(report["unmapped"]) == 3
    assert report["rewritten"] == []


def test_map_images_disabled_rule_is_reported_not_applied(adapt):
    mapping = {"prefix_rules": [{"from": "us.gcr.io/", "to": "docker.1ms.run/", "enabled": False}]}
    new_text, report = adapt.map_images(SAMPLE_WDL, mapping)
    assert "us.gcr.io/broad-gotc-prod/gatk" in new_text
    assert report["rewritten"] == []
    assert report["disabled_matches"] == [
        {"image": "us.gcr.io/broad-gotc-prod/gatk:4.6.1.0", "rule_from": "us.gcr.io/", "line": 8}
    ]


def test_map_images_enabled_prefix_keeps_repo_tail(adapt):
    mapping = {"prefix_rules": [{"from": "us.gcr.io/", "to": "docker.1ms.run/", "enabled": True}]}
    new_text, report = adapt.map_images(SAMPLE_WDL, mapping)
    assert 'docker: "docker.1ms.run/broad-gotc-prod/gatk:4.6.1.0"' in new_text
    assert len(report["rewritten"]) == 1


def test_map_images_longest_prefix_wins(adapt):
    mapping = {
        "prefix_rules": [
            {"from": "us.gcr.io/", "to": "mirror-a/", "enabled": True},
            {"from": "us.gcr.io/broad-gotc-prod/", "to": "mirror-b/", "enabled": True},
        ]
    }
    new_text, _ = adapt.map_images(SAMPLE_WDL, mapping)
    assert "mirror-b/broad-gotc-prod" in new_text or "mirror-b/" in new_text
    assert "mirror-a/broad-gotc-prod" not in new_text


# ---------------------------------------------------------------------------
# runtime-attr (Cromwell 91/92 workaround)
# ---------------------------------------------------------------------------

def test_runtime_attr_docker_to_container_keeps_values(adapt):
    new_text, report = adapt.runtime_attr(SAMPLE_WDL, "container")
    assert report["converted"] == 2
    assert 'container: "us.gcr.io/broad-gotc-prod/gatk:4.6.1.0"' in new_text
    assert 'container: "ubuntu:22.04"' in new_text
    assert 'container: "python:3.11"' in new_text  # already container, untouched
    assert "docker:" not in new_text


def test_runtime_attr_roundtrip_is_identity(adapt):
    # roundtrip is identity only for samples that started docker-only
    docker_only = SAMPLE_WDL.replace('container: "python:3.11"', 'docker: "python:3.11"')
    once, r1 = adapt.runtime_attr(docker_only, "container")
    assert r1["converted"] == 3
    back, r2 = adapt.runtime_attr(once, "docker")
    assert back == docker_only
    assert r2["converted"] == 3


def test_runtime_attr_rejects_unknown_target(adapt):
    with pytest.raises(ValueError):
        adapt.runtime_attr(SAMPLE_WDL, "singularity")


# ---------------------------------------------------------------------------
# localize-inputs (gs:// -> local)
# ---------------------------------------------------------------------------

def test_localize_inputs_rewrites_mapped_prefixes_in_dicts_and_lists(adapt):
    inputs = {
        "Wf.ref_fasta": "gs://my-bucket/ref/hg38.fa",
        "Wf.fastqs": ["gs://my-bucket/s1_R1.fastq.gz", "gs://other-bucket/s2_R1.fastq.gz"],
        "Wf.strandedness": "unstranded",
    }
    new_inputs, report = adapt.localize_inputs(inputs, {"gs://my-bucket/": "/nfs/reference/"})
    assert new_inputs["Wf.ref_fasta"] == "/nfs/reference/ref/hg38.fa"
    assert new_inputs["Wf.fastqs"][0] == "/nfs/reference/s1_R1.fastq.gz"
    # unmapped bucket preserved verbatim
    assert new_inputs["Wf.fastqs"][1] == "gs://other-bucket/s2_R1.fastq.gz"
    assert new_inputs["Wf.strandedness"] == "unstranded"
    assert len(report["rewritten"]) == 2
    assert report["unresolved"] == [
        {"path": "Wf.fastqs[1]", "value": "gs://other-bucket/s2_R1.fastq.gz"}
    ]


def test_localize_inputs_does_not_mutate_input_object(adapt):
    inputs = {"Wf.ref": "gs://b/x.fa"}
    adapt.localize_inputs(inputs, {"gs://b/": "/local/"})
    assert inputs == {"Wf.ref": "gs://b/x.fa"}


# ---------------------------------------------------------------------------
# CLI (subprocess, same interpreter)
# ---------------------------------------------------------------------------

def test_cli_inventory_on_smoke_wdl(tmp_path):
    smoke = WDL_DIR / "smoke" / "smoke_local.wdl"
    proc = subprocess.run(
        [sys.executable, str(TOOL_PATH), "inventory", str(smoke)],
        capture_output=True, text=True, timeout=60,
    )
    assert proc.returncode == 0, proc.stderr
    refs = json.loads(proc.stdout)
    assert [r["image"] for r in refs] == ["ubuntu:22.04"]


def test_cli_map_images_with_real_map_rewrites_nothing(tmp_path):
    """With today's honest mapping (no enabled rules) nothing may be rewritten."""
    smoke = WDL_DIR / "smoke" / "smoke_local.wdl"
    map_file = WDL_DIR / "image_registry_map.json"
    out = tmp_path / "out.wdl"
    proc = subprocess.run(
        [sys.executable, str(TOOL_PATH), "map-images", str(smoke),
         "-m", str(map_file), "-o", str(out)],
        capture_output=True, text=True, timeout=60,
    )
    assert proc.returncode == 0, proc.stderr
    report = json.loads(proc.stdout)
    assert report["rewritten"] == []
    assert out.read_text() == smoke.read_text()


# ---------------------------------------------------------------------------
# Static honesty checks on the committed assets
# ---------------------------------------------------------------------------

def test_smoke_wdl_uses_docker_attr_and_bash_image():
    text = (WDL_DIR / "smoke" / "smoke_local.wdl").read_text(encoding="utf-8")
    assert 'docker: "ubuntu:22.04"' in text          # Cromwell 91 keeps docker:
    assert "~{message}" in text                       # WDL 1.0 placeholder
    assert "hello warp-verify" in text                # matches verified 2026-12-18 case


def test_smoke_inputs_matches_workflow_name():
    data = json.loads((WDL_DIR / "smoke" / "smoke_inputs.json").read_text(encoding="utf-8"))
    assert "smoke_local.message" in data


def test_cromwell_conf_disables_hash_lookup_and_enables_call_caching():
    text = (WDL_DIR / "cromwell_local91.conf").read_text(encoding="utf-8")
    assert "hash-lookup" in text and "enabled = false" in text
    assert "call-caching" in text
    assert "include required(classpath(\"application\"))" in text


def test_registry_map_matches_documented_evidence():
    data = json.loads(
        (WDL_DIR / "image_registry_map.json").read_text(encoding="utf-8")
    )
    # evidence from docs/OmicsFlow_WARP验证报告.md §3.1
    for host in ["us.gcr.io", "gcr.io", "registry-1.docker.io"]:
        assert host in data["network_constraints"]["unreachable_verified_2026-12-18"]
    # the five images with no public mirror (§2.2 of the half-month plan)
    assert set(data["warp_images_needing_internal_import"]["images"]) == {
        "fgbio", "samtools-star", "umi_tools", "rnaseqc", "tag-tools"
    }
    # honesty: nothing is enabled without pull evidence
    assert data["prefix_rules"] == []
    assert data["image_overrides"] == {}
    assert "verify" in data["integrity_rule"].lower()


def test_run_smoke_script_is_complete_recipe():
    text = (WDL_DIR / "smoke" / "run_smoke.sh").read_text(encoding="utf-8")
    assert "cromwell_local91.conf" in text
    assert "womtool" in text
    assert "docker.m.daocloud.io" in text
    # honest status line: script itself not replayed on this host
    assert "NOT been replayed" in text


def test_wdl_dir_readme_documents_provenance_boundary():
    text = (WDL_DIR / "README.md").read_text(encoding="utf-8")
    # the README must keep the provenance rule visible: no third-party WARP
    # WDLs bundled, packaging status stated truthfully
    assert "pyproject.toml" in text
    assert "wheel" in text.lower()
