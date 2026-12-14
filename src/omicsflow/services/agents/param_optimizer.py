"""Parameter optimizer: size resources from measured inputs and host capacity.

The previous version returned fixed thread/memory numbers per pipeline with no
relation to the data or the machine, which either wastes half the node or
gets OOM-killed. This version:

  * measures the actual input volume and host capacity;
  * applies published per-tool heuristics (STAR index/threads, Kraken2 DB
    memory, BWA-MEM2 index footprint) with the rule that produced each number;
  * caps against available memory so the suggestion is schedulable;
  * reports when host capacity could not be read, rather than assuming.
"""
from __future__ import annotations

import logging
import os
from pathlib import Path
from typing import Optional

from omicsflow.services.agents.base import AgentResponse, BaseAgent

logger = logging.getLogger("omicsflow.agent.param_optimizer")

# Peak-memory multipliers relative to input size, from tool documentation and
# common practice. These are *estimates* and are labeled as such in the output.
_PROFILE = {
    "rnaseq": {"mem_x": 2.0, "base_gb": 32, "cap_threads": 16, "note": "STAR genome index (~32GB hg38) dominates"},
    "wgs": {"mem_x": 3.0, "base_gb": 16, "cap_threads": 16, "note": "BWA-MEM2 index ~8x reference size"},
    "wes": {"mem_x": 3.0, "base_gb": 8, "cap_threads": 8, "note": "BWA + GATK local assembly"},
    "metagenomics": {"mem_x": 1.0, "base_gb": 64, "cap_threads": 16, "note": "Kraken2 standard DB ~50-70GB resident"},
    "amplicon": {"mem_x": 1.5, "base_gb": 8, "cap_threads": 8, "note": "DADA2 is R-side memory bound"},
    "scrnaseq": {"mem_x": 4.0, "base_gb": 16, "cap_threads": 16, "note": "sparse matrices + neighbour graphs"},
    "atac": {"mem_x": 2.0, "base_gb": 8, "cap_threads": 12, "note": "Bowtie2 index ~4GB"},
    "chipseq": {"mem_x": 2.0, "base_gb": 8, "cap_threads": 12, "note": "Bowtie2 index ~4GB"},
    "methylation": {"mem_x": 2.0, "base_gb": 8, "cap_threads": 8, "note": "Bismark index + bisulfite alignment"},
    "longread": {"mem_x": 3.0, "base_gb": 16, "cap_threads": 16, "note": "Minimap2 index for large genomes"},
    "somatic": {"mem_x": 3.0, "base_gb": 16, "cap_threads": 8, "note": "Mutect2 local assembly"},
    "cnv": {"mem_x": 2.0, "base_gb": 8, "cap_threads": 8, "note": "CNVkit binning + reference"},
    "proteomics": {"mem_x": 2.0, "base_gb": 16, "cap_threads": 8, "note": "MaxQuant is Windows-centric; DIA-NN is lighter"},
    "spatial": {"mem_x": 4.0, "base_gb": 16, "cap_threads": 8, "note": "spot x gene matrices"},
    "smrna": {"mem_x": 1.5, "base_gb": 8, "cap_threads": 8, "note": "small RNA alignment is cheap"},
    "tcr": {"mem_x": 2.0, "base_gb": 8, "cap_threads": 8, "note": "MiXCR alignment"},
    "qc": {"mem_x": 0.5, "base_gb": 2, "cap_threads": 4, "note": "FastQC is I/O bound"},
}
_DEFAULT_PROFILE = {"mem_x": 2.0, "base_gb": 8, "cap_threads": 8, "note": "generic profile"}


def _host_capacity() -> dict:
    """Read host CPU/memory. Returns what could be observed, and what not."""
    info: dict = {"cpu_count": os.cpu_count(), "mem_total_gb": None, "source": None}
    try:
        with open("/proc/meminfo") as fh:
            for line in fh:
                if line.startswith("MemTotal:"):
                    kb = int(line.split()[1])
                    info["mem_total_gb"] = round(kb / (1024**2), 1)
                    info["source"] = "/proc/meminfo"
                    break
    except (OSError, ValueError):
        pass
    return info


class ParamOptimizerAgent(BaseAgent):
    name = "param_optimizer"
    system_prompt = (
        "You size compute resources for a bioinformatics pipeline. Return JSON with "
        "threads, memory_gb and time_hours plus a one-line justification per value. "
        "Never suggest more memory than the host has."
    )

    async def optimize(self, assay: str, data_info: Optional[dict] = None) -> dict:
        data_info = data_info or {}
        result = AgentResponse(agent=self.name, status="ok", summary="")

        size_gb = data_info.get("total_size_gb")
        sample_count = data_info.get("sample_count")
        host = _host_capacity()
        profile = _PROFILE.get(assay, _DEFAULT_PROFILE)
        reasoning: list[str] = []

        if size_gb is None:
            size_gb = self._measure(data_info.get("input_dir"))
            if size_gb is not None:
                reasoning.append(f"measured input volume {size_gb}GB from input_dir")
        if size_gb is None:
            size_gb = 5.0
            reasoning.append("input volume unknown; assumed 5GB as a placeholder")
            result.warnings.append(
                "Input size was not supplied and could not be measured — resource numbers are placeholders."
            )

        estimate_mem = round(max(size_gb * profile["mem_x"], profile["base_gb"]), 1)
        reasoning.append(
            f"{assay}: max(input*{profile['mem_x']}, {profile['base_gb']}GB base) — {profile['note']}"
        )

        threads = min(profile["cap_threads"], host.get("cpu_count") or 4)
        reasoning.append(f"threads capped at {profile['cap_threads']} and at host cpu_count")

        if host.get("mem_total_gb"):
            ceiling = round(host["mem_total_gb"] * 0.85, 1)  # leave headroom for the OS
            if estimate_mem > ceiling:
                result.warnings.append(
                    f"Estimated {estimate_mem}GB peak exceeds 85% of host memory "
                    f"({host['mem_total_gb']}GB); request a larger node or subsample."
                )
                reasoning.append(f"capped to {ceiling}GB (85% of host memory)")
                estimate_mem = ceiling
        else:
            result.warnings.append("Host memory could not be read; memory cap not applied.")

        if sample_count:
            # wall-clock scales sub-linearly with sample count on these tools
            time_hours = round(max(0.5, 1.0 + 0.6 * float(sample_count) * (size_gb / max(sample_count, 1) / 5)), 1)
            reasoning.append(f"wall-clock from {sample_count} sample(s) and per-sample volume")
        else:
            time_hours = round(max(1.0, size_gb / 4), 1)
            reasoning.append("wall-clock from volume only (sample count unknown)")

        result.data = {
            "assay": assay,
            "threads": threads,
            "memory_gb": estimate_mem,
            "time_hours": time_hours,
            "gpu_required": assay in ("scrnaseq", "spatial", "proteomics") ,
            "host": host,
            "reasoning": reasoning,
            "is_estimate": True,
        }
        result.evidence = reasoning
        result.summary = (
            f"{assay}: {threads} threads, {estimate_mem}GB, ~{time_hours}h "
            f"(estimate from {size_gb}GB input)."
        )
        return result.as_dict()

    @staticmethod
    def _measure(input_dir: Optional[str]) -> Optional[float]:
        if not input_dir:
            return None
        path = Path(input_dir)
        if not path.exists():
            return None
        total = 0
        count = 0
        for child in path.rglob("*"):
            if child.is_file():
                total += child.stat().st_size
                count += 1
                if count > 20000:  # bounded walk
                    break
        return round(total / (1024**3), 2)


param_optimizer = ParamOptimizerAgent()
