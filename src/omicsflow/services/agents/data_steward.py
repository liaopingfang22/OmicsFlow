"""Data steward: identify sequencing input from *observations*, not keywords.

The previous version scanned a free-text metadata string for words like
"single cell" and returned ``confidence: 0.9``. It never opened a file. On a
real drop from a sequencer directory that is guesswork: a ``*.fastq.gz`` from a
10x run and one from a bulk RNA-seq run are indistinguishable by name alone.

This version reads the first record of each gzipped FASTQ and derives:
  * platform signature (Illumina / BGI / Nanopore / PacBio)
  * read length and quality-encoding era
  * pair structure from ``_R1/_R2`` or ``_1/_2`` suffixes
  * 10x signature from the barcode geometry (R1 26-28bp + R2 >= 50bp)
and reports every inference with the observation it came from.
"""
from __future__ import annotations

import gzip
import logging
import re
from pathlib import Path
from typing import Iterable, Optional

from omicsflow.services.agents.base import AgentResponse, BaseAgent

logger = logging.getLogger("omicsflow.agent.data_steward")

_FASTQ_SUFFIXES = (".fastq.gz", ".fq.gz", ".fastq", ".fq")
_PAIR_RE = re.compile(r"[._-](?:R?)([12])(?=[._]|$)", re.IGNORECASE)
_PLATFORM_HINTS = {
    "illumina": ("@A00", "@A01", "@D00", "@E00", "@HWUSI", "@M0", "@N0", "@VH", "@K0"),
    "bgi": ("@V300", "@V350", "@CL100", "@E100", "@F00"),
    "nanopore": ("@",),  # ONT uses UUID read ids; handled by length check
}

# 10x: R1 is the 16bp barcode + 10bp UMI (+ linker) => 26-28 cycles typical.
_TENX_R1_RANGE = range(24, 31)
_TENX_R2_MIN = 50


def _open_text(path: Path):
    if path.suffix == ".gz" or path.name.endswith(".gz"):
        return gzip.open(path, "rt", errors="replace")
    return open(path, "rt", errors="replace")


def read_first_record(path: Path) -> Optional[dict]:
    """Read one FASTQ record. Returns None on empty/unreadable/failed files."""
    try:
        with _open_text(path) as fh:
            header = fh.readline().rstrip("\n")
            if not header.startswith("@"):
                return None
            seq = fh.readline().rstrip("\n")
            fh.readline()  # '+'
            qual = fh.readline().rstrip("\n")
    except (OSError, EOFError, gzip.BadGzipFile):
        return None
    if not seq:
        return None
    avg_q = None
    if qual:
        # Phred+33; gives a crude quality-era signal without a full parse.
        avg_q = round(sum(ord(c) - 33 for c in qual) / len(qual), 1)
    return {"header": header, "length": len(seq), "avg_qual": avg_q}


def _platform_from_header(header: str, read_len: int) -> str:
    for platform, prefixes in _PLATFORM_HINTS.items():
        if platform == "nanopore":
            continue
        if header.startswith(prefixes):
            return platform
    # ONT reads are long and carry no instrument-colon coordinates.
    if read_len > 400 or ":" not in header[1:40]:
        return "nanopore_or_pacbio"
    return "unknown"


def _pair_key(name: str) -> tuple[str, int]:
    match = _PAIR_RE.search(name)
    if match:
        return name[: match.start()], int(match.group(1))
    return name, 0


class DataStewardAgent(BaseAgent):
    name = "data_steward"
    system_prompt = (
        "You are the data-intake steward of a sequencing lab. Decide what assay a "
        "set of FASTQ files most likely is, and say which observation supports it. "
        "If the evidence is insufficient, say so instead of guessing."
    )

    async def analyze(self, fastq_files: Iterable[str], metadata: Optional[dict] = None) -> dict:
        files = [Path(f) for f in fastq_files]
        result = AgentResponse(agent=self.name, status="ok", summary="")

        if not files:
            result.status = "error"
            result.summary = "No input files supplied."
            result.warnings.append("fastq_files was empty")
            return result.as_dict()

        observations: list[str] = []
        total_size = 0
        layouts: dict[str, set[int]] = {}
        read_lengths: list[int] = []
        platforms: set[str] = set()
        unreadable: list[str] = []

        for path in files:
            if path.exists():
                total_size += path.stat().st_size
            base, direction = _pair_key(path.name)
            layouts.setdefault(base, set()).add(direction)

            rec = read_first_record(path) if path.exists() else None
            if rec is None:
                unreadable.append(path.name)
                continue
            read_lengths.append(rec["length"])
            platforms.add(_platform_from_header(rec["header"], rec["length"]))

        if unreadable and len(unreadable) == len(files):
            result.status = "error"
            result.summary = "None of the supplied files could be parsed as FASTQ."
            result.data = {"unreadable": unreadable[:10], "file_count": len(files)}
            return result.as_dict()

        # ---- pair structure from filenames, cross-checked with file counts ----
        pair_dirs = {b: sorted(d) for b, d in layouts.items()}
        paired = all({1, 2}.issubset(d) for d in pair_dirs.values()) and bool(pair_dirs)
        sample_count = len(pair_dirs)
        if not paired and len(files) == 2 * sample_count and sample_count > 0:
            result.warnings.append(
                "File count suggests paired-end but no _R1/_R2 suffix was found; "
                "confirm naming before running a paired-end pipeline."
            )

        # ---- 10x geometry: short R1 + long R2 ----
        r1_len = r2_len = None
        for path in files:
            _, direction = _pair_key(path.name)
            rec = read_first_record(path) if path.exists() else None
            if rec is None:
                continue
            if direction == 1:
                r1_len = r1_len or rec["length"]
            elif direction == 2:
                r2_len = r2_len or rec["length"]

        ten_x_signature = (
            r1_len is not None
            and r2_len is not None
            and r1_len in _TENX_R1_RANGE
            and r2_len >= _TENX_R2_MIN
        )

        mean_len = round(sum(read_lengths) / len(read_lengths), 1) if read_lengths else None
        platform = "illumina" if "illumina" in platforms else (sorted(platforms)[0] if platforms else "unknown")

        observations.append(f"inspected {len(files) - len(unreadable)}/{len(files)} files")
        if mean_len:
            observations.append(f"mean read length {mean_len}bp")
        if r1_len and r2_len:
            observations.append(f"R1={r1_len}bp R2={r2_len}bp")
        if ten_x_signature:
            observations.append("R1/R2 geometry matches 10x barcode+UMI layout")

        # ---- assay inference ------------------------------------------------
        meta = {k.lower(): v for k, v in (metadata or {}).items()}
        declared = str(meta.get("data_type") or meta.get("assay") or "").lower()

        assay, confidence, basis = self._infer_assay(
            declared=declared,
            ten_x=ten_x_signature,
            mean_len=mean_len,
            platform=platform,
        )

        hits = self.skill_evidence(f"{assay} quality control input requirements", limit=3)

        result.data = {
            "assay": assay,
            "confidence": confidence,
            "confidence_basis": basis,
            "sample_count": sample_count,
            "file_count": len(files),
            "paired_end": paired,
            "platform": platform,
            "mean_read_length": mean_len,
            "r1_length": r1_len,
            "r2_length": r2_len,
            "total_size_gb": round(total_size / (1024**3), 3),
            "observations": observations,
            "unreadable": unreadable[:10],
            "declared_assay": declared or None,
            "recommended_pipeline": assay if assay != "unknown" else None,
            "related_skills": [h["name"] for h in hits],
        }
        result.evidence = observations + self.evidence_ids(hits)
        result.summary = (
            f"Identified {assay} ({confidence:.2f}) from {sample_count} sample(s), "
            f"{'paired' if paired else 'single'}-end, {platform}."
        )
        if len(unreadable) and len(unreadable) < len(files):
            result.warnings.append(f"{len(unreadable)} file(s) unreadable and skipped.")
        if confidence < 0.5:
            result.warnings.append(
                "Low confidence: supply metadata (assay/data_type) or confirm the read geometry."
            )
        return result.as_dict()

    @staticmethod
    def _infer_assay(declared: str, ten_x: bool, mean_len: Optional[float], platform: str) -> tuple[str, float, str]:
        """Assay call with an explicit basis so a reviewer can audit it."""
        if ten_x:
            return "scrnaseq", 0.9, "10x barcode geometry (R1 24-30bp + R2>=50bp)"
        if platform == "nanopore_or_pacbio" and mean_len and mean_len > 400:
            return "longread", 0.85, f"long reads (mean {mean_len}bp)"
        if declared:
            keyword_map = {
                "rna": "rnaseq", "rna-seq": "rnaseq", "transcriptome": "rnaseq",
                "wgs": "wgs", "genome": "wgs",
                "wes": "wes", "exome": "wes",
                "16s": "amplicon", "its": "amplicon", "amplicon": "amplicon",
                "atac": "atac", "chip": "chipseq",
                "methyl": "methylation", "bisulfite": "methylation",
                "single": "scrnaseq", "10x": "scrnaseq",
                "mirna": "smrna", "small rna": "smrna",
                "metagenom": "metagenomics",
                "proteom": "proteomics",
            }
            for key, assay in keyword_map.items():
                if key in declared:
                    return assay, 0.75, f"declared metadata '{declared}'"
            return "unknown", 0.3, f"declared metadata '{declared}' not recognised"

        # No 10x geometry, no declaration: short uniform reads are the common
        # case, but bulk RNA-seq and WGS are indistinguishable at this level.
        if mean_len and mean_len <= 160:
            return "unknown", 0.35, "short uniform reads; bulk assay ambiguous without metadata"
        return "unknown", 0.2, "insufficient observations"


data_steward = DataStewardAgent()
