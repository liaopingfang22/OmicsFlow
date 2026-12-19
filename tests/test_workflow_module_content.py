"""Regression guards for nextflow module definitions we fixed.

These are content assertions (Nextflow scripts aren't executed in unit tests);
the workflow compilation tests cover syntax.
"""
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
ASSETS = ROOT / "src" / "omicsflow" / "assets"


def _read(rel: str) -> str:
    return (ASSETS / rel).read_text(encoding="utf-8")


def test_trim_adapters_is_paired_and_binds_r1_r2():
    qc = _read("modules/quality_control/qc.nf")
    block = qc[qc.index("process TRIM_ADAPTERS"):]
    assert "path(read1), path(read2)" in block
    assert "trim_galore --paired" in block
    assert '${sample}_R1_val_1.fq.gz' in block
    assert '${sample}_R2_val_2.fq.gz' in block


def test_salmon_merge_receives_directories_not_tuples():
    wf = _read("workflows/rnaseq_workflow.nf")
    assert "SALMON_QUANT.out.quant.collect()" not in wf
    assert wf.count("SALMON_QUANT.out.quant.map { sample, quant_dir -> quant_dir }.collect()") == 2


def test_salmon_merge_strips_only_suffix_and_publishes():
    salmon = _read("modules/rnaseq_quant/salmon_quant.nf")
    block = salmon[salmon.index("process SALMON_MERGE"):]
    assert "d.replace('_quant', '')" not in block
    assert "d.endswith('_quant')" in block
    assert 'publishDir "${params.output_dir}"' in block


def test_rnaseq_outputs_are_published():
    for rel in (
        "modules/quality_control/qc.nf",
        "modules/read_alignment/star_alignment.nf",
        "modules/rnaseq_quant/salmon_quant.nf",
        "modules/utils/samtools.nf",
    ):
        assert 'publishDir "${params.output_dir}' in _read(rel), rel


def test_rnaseq_indexes_star_bam():
    wf = _read("workflows/rnaseq_workflow.nf")
    assert "SAMTOOLS_INDEX_TUPLE(STAR_ALIGN.out.bam)" in wf
