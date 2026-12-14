"""Guard: every bundled workflow must compile with the Nextflow on this host.

This exists because the previous state was *0 of 16*: no pipeline could be
compiled at all, yet the Python test suite was green because nothing actually
invoked Nextflow. The failures were all real DSL-2 errors that no unit test can
see without a parser:

  * ``include ... from "${projectDir}/..."`` -- must be a literal path
  * script-level ``singularity { }`` blocks -- statements may not be mixed
    with script declarations
  * script-level ``log.info`` / ``workflow.onComplete`` -- same reason
  * Groovy ``switch`` inside ``def`` -- removed in Nextflow 26
  * ``emit:`` on an entry workflow -- rejected outright
  * module/process name mismatches (``FASTQC`` vs ``QC_FASTQC``)

Tests skip when Nextflow is not installed so the suite still runs on machines
that only need the API, but they never silently pass: the skip is reported and
``OMICSFLOW_REQUIRE_NEXTFLOW=1`` turns it into a hard failure for CI.
"""
from __future__ import annotations

import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

NEXTFLOW = shutil.which("nextflow")


def _workflow_dir() -> Path:
    from omicsflow import paths

    return paths.workflows_dir()


def _require_nextflow():
    if NEXTFLOW is None:
        if os.environ.get("OMICSFLOW_REQUIRE_NEXTFLOW") == "1":
            pytest.fail(
                "OMICSFLOW_REQUIRE_NEXTFLOW=1 but nextflow is not on PATH; "
                "workflow compilation is unverified"
            )
        pytest.skip("nextflow not installed; workflow compilation not checked")


def _compile(path: Path) -> tuple[bool, str]:
    """Return (ok, output) for one script, using Nextflow's own parser."""
    env = dict(os.environ)
    # JDK 17+ blocks reflective access Nextflow's Kryo serializer needs.
    opens = (
        "--add-opens=java.base/java.util=ALL-UNNAMED "
        "--add-opens=java.base/java.lang=ALL-UNNAMED"
    )
    env["NXF_OPTS"] = (env.get("NXF_OPTS", "") + " " + opens).strip()
    proc = subprocess.run(
        [NEXTFLOW, "inspect", str(path)],
        capture_output=True,
        text=True,
        timeout=180,
        cwd=str(path.parent),
        env=env,
    )
    out = (proc.stdout or "") + (proc.stderr or "")
    return proc.returncode == 0 and "ERROR ~" not in out, out


@pytest.mark.parametrize("script", sorted(p.name for p in _workflow_dir().glob("*.nf")) or ["<none>"])
def test_workflow_compiles(script):
    """Each bundled workflow must parse and compile."""
    _require_nextflow()
    target = _workflow_dir() / script
    if not target.exists():
        pytest.skip("no workflows bundled in this install")
    ok, output = _compile(target)
    assert ok, f"{script} does not compile:\n{output[-1500:]}"


def test_no_projectdir_interpolation_in_include():
    """``include ... from`` needs a literal path, not ``${projectDir}``."""
    _require_nextflow()
    offenders = []
    for path in _workflow_dir().glob("*.nf"):
        for lineno, line in enumerate(path.read_text().splitlines(), 1):
            if "include" in line and "from" in line and "${projectDir}" in line:
                offenders.append(f"{path.name}:{lineno}")
    assert not offenders, (
        "include with interpolated path (Nextflow fails to parse): " + ", ".join(offenders)
    )


def test_no_script_level_singularity_block():
    """A ``singularity { }`` block at script level is a compile error."""
    _require_nextflow()
    offenders = []
    for path in _workflow_dir().glob("*.nf"):
        for lineno, line in enumerate(path.read_text().splitlines(), 1):
            if line.startswith("singularity") and "{" in line:
                offenders.append(f"{path.name}:{lineno}")
    assert not offenders, "script-level singularity block: " + ", ".join(offenders)


def test_included_processes_actually_exist():
    """Every name an include lists must be defined in the target module.

    This caught ``include { FASTQC; MULTIQC }`` against a module that only
    defines ``QC_FASTQC`` / ``QC_MULTIQC`` -- six workflows were broken by it
    while every Python test stayed green.
    """
    import re

    base = _workflow_dir()
    problems = []
    for wf in base.glob("*.nf"):
        for line in wf.read_text().splitlines():
            m = re.match(r'\s*include\s*\{([^}]+)\}\s*from\s*"([^"]+)"', line)
            if not m:
                continue
            names = [x.strip() for x in m.group(1).split(";") if x.strip()]
            target = (base / m.group(2)).resolve()
            if not target.exists():
                problems.append(f"{wf.name}: module file missing {m.group(2)}")
                continue
            defined = set(re.findall(r"^process\s+(\w+)", target.read_text(), flags=re.M))
            for name in names:
                if name not in defined:
                    problems.append(
                        f"{wf.name}: includes {name!r} which {target.name} does not define"
                    )
    assert not problems, "broken includes:\n  " + "\n  ".join(problems)
