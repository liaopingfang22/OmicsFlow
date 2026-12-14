"""Single source of truth for the pipeline catalog.

``PIPELINE_REGISTRY`` in the advisor and the Nextflow files on disk used to
drift apart — the advisor could recommend ``tcr`` while ``immune/`` held only a
module directory, and the docs counted 17 pipelines while ``workflows/`` held
16. Both are reconciled here: the catalog is derived from what exists, and a
declared-but-missing workflow is reported instead of being silently offered.
"""
from __future__ import annotations

from pathlib import Path
from typing import Optional

# Declared pipelines: assay -> (workflow entry, tools, human label)
DECLARED: dict[str, dict] = {
    "rnaseq": {"workflow": "rnaseq_workflow.nf", "tools": ["STAR", "Salmon", "FastQC", "MultiQC"], "label": "RNA-seq quantification"},
    "wgs": {"workflow": "wgs_variant_workflow.nf", "tools": ["BWA-MEM2", "GATK"], "label": "WGS germline variants"},
    "wes": {"workflow": "wes_workflow.nf", "tools": ["BWA", "GATK", "PanelQC"], "label": "WES / exome capture"},
    "de": {"workflow": "de_workflow.nf", "tools": ["edgeR", "DESeq2"], "label": "Differential expression"},
    "cnv": {"workflow": "cnv_workflow.nf", "tools": ["CNVkit"], "label": "Copy-number variation"},
    "metagenomics": {"workflow": "metagenomics_workflow.nf", "tools": ["Kraken2", "Bracken"], "label": "Shotgun metagenomics"},
    "amplicon": {"workflow": "amplicon_workflow.nf", "tools": ["DADA2", "Phyloseq"], "label": "16S/ITS amplicon"},
    "scrnaseq": {"workflow": "scrnaseq_workflow.nf", "tools": ["Scanpy", "Scrublet", "CellTypist"], "label": "Single-cell RNA-seq"},
    "atac": {"workflow": "atac_workflow.nf", "tools": ["Bowtie2", "MACS3"], "label": "ATAC-seq accessibility"},
    "chipseq": {"workflow": "chipseq_workflow.nf", "tools": ["Bowtie2", "MACS3", "HOMER"], "label": "ChIP-seq peaks"},
    "smrna": {"workflow": "smrna_workflow.nf", "tools": ["miRDeep2", "miRge3"], "label": "small RNA / miRNA"},
    "somatic": {"workflow": "somatic_workflow.nf", "tools": ["Mutect2"], "label": "Somatic variants (tumour-normal)"},
    "methylation": {"workflow": "methylation_workflow.nf", "tools": ["Bismark", "methylKit"], "label": "DNA methylation"},
    "longread": {"workflow": "longread_workflow.nf", "tools": ["Minimap2", "Sniffles", "Clair3"], "label": "Long-read (ONT/PacBio)"},
    "spatial": {"workflow": "spatial_workflow.nf", "tools": ["Squidpy"], "label": "Spatial transcriptomics"},
    "proteomics": {"workflow": "proteomics_workflow.nf", "tools": ["MaxQuant", "DIA-NN"], "label": "Mass-spec proteomics"},
    "tcr": {"workflow": "tcr_workflow.nf", "tools": ["MiXCR"], "label": "TCR/BCR repertoire"},
    "qc": {"workflow": "qc_workflow.nf", "tools": ["FastQC", "MultiQC"], "label": "Read QC only"},
}


def _workflow_dir() -> Path:
    from omicsflow.services.paths import storage_layout

    return storage_layout.workflow_dir


def resolve(assay: str) -> Optional[dict]:
    entry = DECLARED.get(assay)
    if entry is None:
        return None
    base = _workflow_dir()
    target = base / entry["workflow"]
    contract = _contract_summary(assay)
    return {
        "assay": assay,
        "label": entry["label"],
        "workflow": entry["workflow"],
        "tools": entry["tools"],
        "available": target.exists(),
        "resolved_path": str(target),
        "contract": contract,
    }


def _contract_summary(assay: str) -> dict:
    """Describe the input contract, or say plainly that there isn't one.

    ``has_contract: false`` is reported rather than omitted so a caller can
    tell "no schema declared" apart from "schema declared and satisfied".
    """
    try:
        from omicsflow.contracts import PipelineContract

        contract = PipelineContract.load(assay)
    except Exception as exc:  # an unreadable contract must not hide the pipeline
        return {"has_contract": False, "error": str(exc)}

    if not contract.has_any_schema:
        return {"has_contract": False}
    return {
        "has_contract": True,
        "required_params": contract.required_params(),
        "param_count": len(contract.param_properties()),
        "has_input_schema": bool(contract.input_schema),
        "source": contract.source,
    }



def list_pipelines() -> dict:
    """Every declared pipeline with an on-disk availability flag."""
    base = _workflow_dir()
    pipelines = []
    for assay in DECLARED:
        info = resolve(assay)
        if info:
            pipelines.append(info)

    present = sorted(p.name for p in base.glob("*.nf")) if base.exists() else []
    available = [p["assay"] for p in pipelines if p["available"]]

    return {
        "declared_count": len(DECLARED),
        "available_count": len(available),
        "available": available,
        "missing": [p["assay"] for p in pipelines if not p["available"]],
        "workflow_files_on_disk": present,
        "pipelines": pipelines,
        "workflow_dir": str(base),
    }
