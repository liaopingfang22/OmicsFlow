"""Run manifest: the record that makes a run reproducible and auditable.

A bioinformatics result that cannot be re-derived is not a result. The lab
needs to answer, months later: *which inputs, which parameters, which tool
versions produced this output?* — and to prove that two runs that claim to be
identical actually were.

This follows the same idea as nf-core's reproducibility outputs (the trace file
plus a software-versions report), but writes one self-contained JSON document
next to the run so it survives being copied off the cluster.

What is recorded and what is not
--------------------------------
* Input files are hashed (SHA-256) and their sizes recorded, so a later run can
  prove the inputs had not changed. Large file *counts* are recorded as well as
  totals, because "24 FASTQs" vs "23 FASTQs" is the mistake that matters.
* Tool versions are captured by asking each tool, never assumed. A tool that is
  absent is recorded as ``null`` with a note — not omitted, because an omitted
  key reads as "fine".
* The exact command line is stored so the run can be repeated by hand.
"""
from __future__ import annotations

import hashlib
import json
import os
import platform
import shutil
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Optional

MANIFEST_NAME = "manifest.json"


# ---------------------------------------------------------------- utilities


def sha256_file(path: Path, chunk: int = 1024 * 1024) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as handle:
        while True:
            block = handle.read(chunk)
            if not block:
                break
            digest.update(block)
    return digest.hexdigest()


def hash_input(path: str | Path, *, follow_dir: bool = True) -> dict:
    """Describe one input: path, kind, size/count, and a content digest.

    A directory is summarised by hashing the sorted ``(name, size, mtime_ns)``
    of its files rather than the bytes of every file: hashing 200 GB of FASTQs
    on every run would be unacceptable, while the combination of name, size and
    mtime still catches the realistic failure (a file replaced or a sample
    added). The digest is explicitly labelled as a listing digest so nobody
    mistakes it for a content hash.
    """
    path = Path(path).expanduser()
    if not path.exists():
        return {"path": str(path), "exists": False}

    if path.is_file():
        return {
            "path": str(path),
            "kind": "file",
            "exists": True,
            "size_bytes": path.stat().st_size,
            "sha256": sha256_file(path),
            "digest_scope": "file contents",
        }

    if not follow_dir:
        return {"path": str(path), "kind": "dir", "exists": True}

    entries = []
    total = 0
    for child in sorted(p for p in path.rglob("*") if p.is_file()):
        stat = child.stat()
        total += stat.st_size
        entries.append(f"{child.relative_to(path)}\t{stat.st_size}\t{stat.st_mtime_ns}")

    # Prefix with the kind so an empty directory and an empty file cannot
    # produce the same digest (both would otherwise hash the empty string).
    listing_digest = hashlib.sha256(
        ("dir\n" + "\n".join(entries)).encode()
    ).hexdigest()
    return {
        "path": str(path),
        "kind": "dir",
        "exists": True,
        "file_count": len(entries),
        "total_bytes": total,
        "listing_sha256": listing_digest,
        "digest_scope": "name+size+mtime listing, not file contents",
    }


def tool_version(command: str, *, timeout: float = 15.0) -> dict:
    """Ask a tool for its version; say so plainly when it cannot be asked."""
    executable = shutil.which(command)
    if executable is None:
        return {"path": None, "version": None, "note": "not found on PATH"}

    for args in (["--version"], ["-version"], ["-v"], ["version"]):
        try:
            proc = subprocess.run(
                [executable, *args],
                capture_output=True,
                text=True,
                # Tool banners are not guaranteed to be UTF-8; `java -version`
                # in particular writes Latin-1 in some locales. Decoding with
                # replacement keeps a version probe from aborting the run that
                # is merely trying to describe itself.
                errors="replace",
                timeout=timeout,
            )
        except (subprocess.TimeoutExpired, OSError) as exc:
            return {"path": executable, "version": None, "note": f"{type(exc).__name__}"}
        output = (proc.stdout or proc.stderr or "").strip()
        if proc.returncode == 0 and output:
            # Strip replacement characters so the manifest stays valid UTF-8.
            first = output.splitlines()[0].replace("\ufffd", "").strip()
            return {"path": executable, "version": first[:200]}

    return {"path": executable, "version": None, "note": "no version flag responded"}


# ------------------------------------------------------------------ manifest


class RunManifest:
    """Accumulates one run's record and writes it atomically."""

    def __init__(
        self,
        run_id: str,
        assay: str,
        *,
        pipeline_version: Optional[str] = None,
    ) -> None:
        self.data: dict[str, Any] = {
            "run_id": run_id,
            "assay": assay,
            "pipeline_version": pipeline_version,
            "started_at": _now(),
            "finished_at": None,
            "status": "running",
            "inputs": [],
            "params": {},
            "contract": None,
            "tool_versions": {},
            # Container digests are the part of reproducibility that survives a
            # tool upgrade: `samtools 1.13` says nothing about which image ran.
            # Nextflow resolves these at launch; the launcher records them here.
            "containers": {},
            "environment": {
                "python": sys.version.split()[0],
                "platform": platform.platform(),
                "omicsflow": _package_version(),
            },
            "command": None,
            "outputs": [],
            "notes": [],
        }

    # ------------------------------------------------------------- adding
    def add_input(self, slot: str, path: str | Path) -> dict:
        record = {"slot": slot, **hash_input(path)}
        self.data["inputs"].append(record)
        return record

    def set_params(self, params: dict) -> None:
        self.data["params"] = dict(params)

    def set_contract(self, contract_result: Optional[dict]) -> None:
        """Store the validation verdict *including its ``status``*.

        ``unvalidated`` is preserved rather than dropped: a reader must be able
        to see that inputs were not checked, instead of inferring they were.
        """
        self.data["contract"] = contract_result

    def add_tool(self, name: str, command: Optional[str] = None) -> None:
        self.data["tool_versions"][name] = tool_version(command or name)

    def add_container(self, process: str, image: str) -> None:
        """Record the container a process actually ran in."""
        self.data["containers"][process] = image

    def set_pipeline_source(self, path: str | Path) -> None:
        """Fingerprint the workflow entry script itself.

        A manifest that pins inputs and tools but not the pipeline code cannot
        explain why two runs of the same data disagreed: the script may differ.
        """
        path = Path(path)
        self.data["pipeline_source"] = {
            "path": path.name,
            "sha256": sha256_file(path) if path.is_file() else None,
        }

    def set_command(self, argv: list[str]) -> None:
        self.data["command"] = " ".join(argv)

    def add_output(self, path: str | Path) -> None:
        record = {"path": str(path), **hash_input(path)}
        self.data["outputs"].append(record)

    def note(self, message: str) -> None:
        self.data["notes"].append(message)

    # ------------------------------------------------------------ finishing
    def finish(self, status: str = "completed") -> dict:
        self.data["status"] = status
        self.data["finished_at"] = _now()
        return self.data

    def write(self, directory: str | Path) -> Path:
        """Write ``manifest.json`` atomically.

        A half-written manifest is worse than none: it would look like a valid
        record of a run that never completed. Write to a temp file in the same
        directory, then rename.
        """
        directory = Path(directory)
        directory.mkdir(parents=True, exist_ok=True)
        target = directory / MANIFEST_NAME
        temp = target.with_suffix(".json.tmp")
        temp.write_text(json.dumps(self.data, indent=2, sort_keys=False) + "\n", encoding="utf-8")
        os.replace(temp, target)
        return target


# -------------------------------------------------------------- comparison


def compare_manifests(a: dict, b: dict) -> dict:
    """Diff two manifests to answer "was this really the same run?".

    Intentionally ignores timestamps and run ids — those differ by definition —
    and compares everything that would change the scientific result.
    """
    differences: list[dict] = []

    for key in ("assay", "pipeline_version"):
        if a.get(key) != b.get(key):
            differences.append({"field": key, "first": a.get(key), "second": b.get(key)})

    if a.get("params") != b.get("params"):
        first, second = a.get("params") or {}, b.get("params") or {}
        for name in sorted(set(first) | set(second)):
            if first.get(name) != second.get(name):
                differences.append(
                    {
                        "field": f"params.{name}",
                        "first": first.get(name),
                        "second": second.get(name),
                    }
                )

    def input_fingerprints(manifest: dict) -> dict:
        out = {}
        for record in manifest.get("inputs", []):
            key = record.get("slot") or record.get("path")
            out[key] = (
                record.get("sha256")
                or record.get("listing_sha256")
                or record.get("total_bytes")
            )
        return out

    first_inputs = input_fingerprints(a)
    second_inputs = input_fingerprints(b)
    for slot in sorted(set(first_inputs) | set(second_inputs)):
        if first_inputs.get(slot) != second_inputs.get(slot):
            differences.append(
                {
                    "field": f"inputs.{slot}",
                    "first": first_inputs.get(slot),
                    "second": second_inputs.get(slot),
                }
            )

    tool_names = sorted(set(a.get("tool_versions", {})) | set(b.get("tool_versions", {})))
    for name in tool_names:
        first = (a.get("tool_versions", {}).get(name) or {}).get("version")
        second = (b.get("tool_versions", {}).get(name) or {}).get("version")
        if first != second:
            differences.append(
                {"field": f"tool_versions.{name}", "first": first, "second": second}
            )

    # The workflow script and the container images change the result just as
    # much as the inputs do. Omitting them made `identical: true` a false
    # statement about reproducibility.
    first_src = (a.get("pipeline_source") or {}).get("sha256")
    second_src = (b.get("pipeline_source") or {}).get("sha256")
    if first_src != second_src:
        differences.append(
            {"field": "pipeline_source.sha256", "first": first_src, "second": second_src}
        )

    first_containers = a.get("containers") or {}
    second_containers = b.get("containers") or {}
    for process in sorted(set(first_containers) | set(second_containers)):
        if first_containers.get(process) != second_containers.get(process):
            differences.append(
                {
                    "field": f"containers.{process}",
                    "first": first_containers.get(process),
                    "second": second_containers.get(process),
                }
            )

    return {
        "identical": not differences,
        "differences": differences,
        "compared_fields": [
            "assay",
            "pipeline_version",
            "pipeline_source",
            "params",
            "inputs",
            "tool_versions",
            "containers",
        ],
        "ignored_fields": ["run_id", "started_at", "finished_at", "status"],
    }


def read_manifest(path: str | Path) -> dict:
    path = Path(path)
    if path.is_dir():
        path = path / MANIFEST_NAME
    return json.loads(path.read_text(encoding="utf-8"))


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _package_version() -> Optional[str]:
    try:
        from importlib.metadata import version

        return version("omicsflow")
    except Exception:
        return None
