"""Safe resume contract, with an offline real Nextflow integration test."""
import asyncio
import hashlib
import shlex
from pathlib import Path

import pytest

from omicsflow.services.nextflow import NextflowService
from omicsflow.services.paths import storage_layout

LAUNCHER = Path("/home/master/.local/bin/nextflow")


@pytest.fixture
def isolated(tmp_path, monkeypatch):
    monkeypatch.setenv("OMICSFLOW_HOME", str(tmp_path / "home"))
    from omicsflow.config import get_settings
    get_settings.cache_clear()
    monkeypatch.setattr(NextflowService, "workflow_dir", property(lambda self: tmp_path))
    monkeypatch.setattr(NextflowService, "nextflow_path", property(lambda self: str(LAUNCHER)))
    monkeypatch.setenv("NXF_OFFLINE", "true")
    yield tmp_path
    get_settings.cache_clear()


@pytest.mark.parametrize("run_id", ["", ".", "..", "../escape", "/tmp/escape", "a/b", "a\\b", "bad\x00id", " name "])
def test_run_id_rejected(isolated, run_id):
    with pytest.raises(ValueError):
        storage_layout.run_dir(run_id)
    with pytest.raises(ValueError):
        NextflowService().build_command("missing", {}, {}, run_id, work_dir="/tmp/work")


def test_symlink_escape_rejected(isolated):
    root = storage_layout.output_dir
    root.mkdir(parents=True, exist_ok=True)
    (root / "evil").symlink_to(isolated, target_is_directory=True)
    with pytest.raises(ValueError):
        storage_layout.run_dir("evil")


def test_missing_script_never_falls_back(isolated):
    (isolated / "main.nf").write_text("workflow {}")
    with pytest.raises(FileNotFoundError):
        NextflowService().build_command("missing", {}, {}, "run1")


def test_resume_missing_session_fails_closed(isolated):
    (isolated / "toy.nf").write_text("workflow {}")
    with pytest.raises(ValueError, match="history"):
        NextflowService().build_command("toy", {}, {}, "run1", resume=True)


def test_cli_resume_requires_explicit_id(capsys):
    from omicsflow.cli import build_parser
    args = build_parser().parse_args(["run", "rnaseq", "--resume", "--dry-run"])
    assert args.func(args) == 2
    assert "explicit --run-id" in capsys.readouterr().err


def test_session_is_bound_to_run_and_not_most_recent(isolated):
    import uuid
    (isolated / "toy.nf").write_text("workflow {}")
    service = NextflowService()
    history = storage_layout.run_dir("target") / ".nextflow" / "history"
    history.parent.mkdir()
    original, later = str(uuid.uuid4()), str(uuid.uuid4())
    first = service.build_command("toy", {}, {}, "target")
    unrelated = service.build_command("toy", {}, {}, "other")
    def line(cmd, session):
        return "2020-01-01\tERR\t" + cmd[cmd.index("-name") + 1] + "\t-\thash\t" + session + "\tnextflow run " + shlex.quote(cmd[2]) + "\n"
    history.write_text(line(first, original) + line(unrelated, later))
    resumed = service.build_command("toy", {}, {}, "target", resume=True)
    assert resumed[resumed.index("-resume") + 1] == original


def test_cli_rejects_traversal_before_assay_lookup(isolated, capsys):
    from omicsflow.cli import build_parser
    args = build_parser().parse_args(["run", "rnaseq", "--run-id", "../oops", "--dry-run"])
    assert args.func(args) == 2
    assert "run_id" in capsys.readouterr().err


@pytest.mark.skipif(not LAUNCHER.is_file(), reason="offline Nextflow launcher not installed")
def test_real_failed_run_and_two_resumes(isolated):
    script = isolated / "toy.nf"
    marker = isolated / "allow_success"
    counter = isolated / "first_step_executions"
    script.write_text(r'''
nextflow.enable.dsl=2
process FIRST {
    output:
    path 'first.txt'
    script:
    """
    echo first >> '${params.counter}'
    echo 'first result' > first.txt
    """
}
process SECOND {
    input:
    path value
    output:
    path 'final.txt'
    script:
    """
    test -f '${params.marker}' || exit 7
    cat ${value} > final.txt
    echo 'second result' >> final.txt
    """
}
workflow {
    FIRST()
    SECOND(FIRST.out)
}
''', encoding="utf-8")
    service = NextflowService()
    params = {"counter": str(counter), "marker": str(marker)}
    def run(resume=False):
        return asyncio.run(service.run_workflow("toy", {}, params, "case-1", resume=resume))
    first = run()
    assert first["status"] == "failed", first
    assert counter.read_text().splitlines() == ["first"]
    first_log = Path(first["log_path"])
    original = first_log.read_bytes()
    marker.touch()
    second = run(True)
    assert second["status"] == "completed", second
    third = run(True)
    assert third["status"] == "completed", third
    assert counter.read_text().splitlines() == ["first"]
    commands = [shlex.split(r["command"]) for r in (first, second, third)]
    assert len({c[c.index("-name") + 1] for c in commands}) == 3
    assert commands[1][commands[1].index("-resume") + 1] == commands[2][commands[2].index("-resume") + 1]
    run_dir = Path(first["work_dir"])
    traces = [run_dir / c[c.index("-with-trace") + 1] for c in commands]
    assert len(list(run_dir.glob("trace-of_*.txt"))) == 3
    assert all("CACHED" in trace.read_text() for trace in traces[1:])
    assert len({r["log_path"] for r in (first, second, third)}) == 3
    assert first_log.read_bytes() == original
    assert len(list(run_dir.glob("nextflow-of_*.log"))) == 3
    (isolated / "other.nf").write_text("workflow {}")
    with pytest.raises(ValueError, match="workflow mismatch"):
        service.build_command("other", {}, params, "case-1", resume=True)
    final_files = list((run_dir / "work").glob("*/*/final.txt"))
    assert len(final_files) == 1
    assert final_files[0].read_text() == "first result\nsecond result\n"


@pytest.fixture
def cli_toy(isolated, monkeypatch):
    from omicsflow.contracts import PipelineContract
    from omicsflow.manifest import RunManifest
    from omicsflow.services import pipeline_catalog
    import platform

    # Avoid platform's own subprocess probe being intercepted by Popen mocks.
    monkeypatch.setattr(platform, "platform", lambda: "test-platform")

    workflow = isolated / "toy.nf"
    workflow.write_text("workflow {}", encoding="utf-8")
    monkeypatch.setattr(pipeline_catalog, "resolve", lambda assay: {
        "workflow": "toy.nf", "available": True, "resolved_path": str(workflow),
    })
    class Contract:
        def validate_all(self, params, rows):
            return {"status": "valid", "problems": []}
        def defaults(self):
            return {}
    monkeypatch.setattr(PipelineContract, "load", lambda assay: Contract())
    monkeypatch.setattr(RunManifest, "add_tool", lambda self, tool: None)
    monkeypatch.setattr(NextflowService, "is_available", lambda self: True)
    return isolated


@pytest.mark.parametrize("exit_code", [0, 7])
def test_cli_manifest_matches_launched_command_and_log(cli_toy, monkeypatch, exit_code):
    import json
    import subprocess
    from omicsflow.cli import main

    launched = {}
    build_count = 0
    build = NextflowService.build_command
    def counted_build(self, *args, **kwargs):
        nonlocal build_count
        build_count += 1
        return build(self, *args, **kwargs)
    monkeypatch.setattr(NextflowService, "build_command", counted_build)
    class Process:
        pid = 12345
        def wait(self):
            return exit_code
    def popen(cmd, *, stdout, stderr, text, cwd, env):
        launched.update(command=cmd.copy(), log_path=stdout.name, cwd=cwd)
        stdout.write("captured output\n")
        return Process()
    monkeypatch.setattr(subprocess, "Popen", popen)
    output = cli_toy / "manifests with spaces"
    rc = main(["run", "toy", "--run-id", "case-1", "--outdir", str(output),
               "--set", "message=hello world"])
    manifest = json.loads((output / "case-1" / "manifest.json").read_text())
    assert rc == (0 if exit_code == 0 else 1)
    assert build_count == 1
    assert shlex.split(manifest["command"]) == launched["command"]
    assert manifest["log_path"] == launched["log_path"]
    assert Path(manifest["log_path"]).read_text() == "captured output\n"
    assert manifest["return_code"] == exit_code
    assert manifest["status"] == ("completed" if exit_code == 0 else "failed")
    command = launched["command"]
    attempt = command[command.index("-name") + 1]
    assert Path(manifest["log_path"]).name == f"run-{attempt}.log"
    assert Path(command[command.index("-log") + 1]).name == f"nextflow-{attempt}.log"


def test_cli_spawn_exception_records_attempt_and_existing_log(cli_toy, monkeypatch, capsys):
    import json
    import subprocess
    from omicsflow.cli import main

    attempted = []
    def popen(cmd, **kwargs):
        attempted.extend(cmd)
        raise PermissionError("cannot start")
    monkeypatch.setattr(subprocess, "Popen", popen)
    output = cli_toy / "manifests"
    rc = main(["run", "toy", "--run-id", "case-2", "--outdir", str(output)])
    manifest = json.loads((output / "case-2" / "manifest.json").read_text())
    assert rc == 1 and manifest["status"] == "failed"
    assert shlex.split(manifest["command"]) == attempted
    assert Path(manifest["log_path"]).is_file()
    assert any("PermissionError: cannot start" in note for note in manifest["notes"])
    assert "cannot start" in capsys.readouterr().err


def test_cli_dry_run_never_launches_and_keeps_quoted_plan(cli_toy, monkeypatch):
    import json
    from omicsflow.cli import main
    async def no_launch(*args, **kwargs):
        pytest.fail("dry-run launched workflow")
    monkeypatch.setattr(NextflowService, "run_workflow", no_launch)
    output = cli_toy / "dry output"
    assert main(["run", "toy", "--run-id", "plan", "--outdir", str(output),
                 "--dry-run", "--set", "message=hello world"]) == 0
    manifest = json.loads((output / "plan" / "manifest.json").read_text())
    assert manifest["status"] == "planned"
    cmd = shlex.split(manifest["command"])
    assert cmd[cmd.index("--message") + 1] == "hello world"
    assert "-w" in cmd and "-log" not in cmd
    assert "log_path" not in manifest


@pytest.mark.parametrize("result", [{"status": "completed"}, {"status": "failed"}])
def test_cli_accepts_legacy_mock_result_without_command(cli_toy, monkeypatch, result):
    import json
    from omicsflow.cli import main
    async def legacy(self, workflow_name, input_files, params, run_id, *, resume=False):
        return result
    monkeypatch.setattr(NextflowService, "run_workflow", legacy)
    output = cli_toy / "legacy"
    rc = main(["run", "toy", "--run-id", "case-3", "--outdir", str(output)])
    manifest = json.loads((output / "case-3" / "manifest.json").read_text())
    assert rc == (0 if result["status"] == "completed" else 1)
    assert manifest["status"] == result["status"]
    assert manifest["command"] is None


def test_cli_service_exception_writes_failed_manifest(cli_toy, monkeypatch, capsys):
    import json
    from omicsflow.cli import main
    async def broken(*args, **kwargs):
        raise RuntimeError("unexpected execution failure")
    monkeypatch.setattr(NextflowService, "run_workflow", broken)
    output = cli_toy / "errors"
    assert main(["run", "toy", "--run-id", "case-4", "--outdir", str(output)]) == 1
    manifest = json.loads((output / "case-4" / "manifest.json").read_text())
    assert manifest["status"] == "failed" and manifest["command"] is None
    assert "unexpected execution failure" in capsys.readouterr().err


def test_cli_real_subprocess_receives_manifest_command(cli_toy, monkeypatch):
    import json
    from omicsflow.cli import main

    recorded = cli_toy / "received.json"
    executable = cli_toy / "fake nextflow"
    executable.write_text(
        "#!/usr/bin/env python3\n"
        "import json, sys\n"
        f"open({str(recorded)!r}, 'w').write(json.dumps(sys.argv))\n"
        "print('real subprocess output')\n", encoding="utf-8"
    )
    executable.chmod(0o755)
    monkeypatch.setattr(NextflowService, "nextflow_path", property(lambda self: str(executable)))
    output = cli_toy / "real manifests"
    assert main(["run", "toy", "--run-id", "subprocess", "--outdir", str(output),
                 "--set", "message=hello world"]) == 0
    manifest = json.loads((output / "subprocess" / "manifest.json").read_text())
    assert shlex.split(manifest["command"]) == json.loads(recorded.read_text())
    assert Path(manifest["log_path"]).read_text().strip() == "real subprocess output"


def test_cli_resume_without_history_fails_without_claiming_command(cli_toy, capsys):
    import json
    from omicsflow.cli import main

    output = cli_toy / "resume failures"
    assert main(["run", "toy", "--run-id", "missing-history", "--resume",
                 "--outdir", str(output)]) == 1
    manifest = json.loads((output / "missing-history" / "manifest.json").read_text())
    assert manifest["status"] == "failed" and manifest["command"] is None
    assert "history" in capsys.readouterr().err
