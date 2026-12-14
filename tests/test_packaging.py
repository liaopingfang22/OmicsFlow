"""Tests for the packaging layer: paths, first-run assets, and the CLI.

These guard the properties that make the difference between "a repository" and
"an installable package":

* importing does not touch the filesystem or require configuration,
* the default mode works with no PostgreSQL/Redis,
* the asset fetcher verifies before it installs and refuses tampered bytes,
* the CLI subcommands actually work on a bare install.
"""
from __future__ import annotations

import json
import tarfile
from pathlib import Path

import pytest


# --------------------------------------------------------------------------
# paths
# --------------------------------------------------------------------------


class TestPaths:
    def test_home_honours_env(self, tmp_path, monkeypatch):
        from omicsflow import paths

        monkeypatch.setenv("OMICSFLOW_HOME", str(tmp_path / "h"))
        assert paths.home() == (tmp_path / "h").resolve()

    def test_freezing_does_not_create_directories(self, tmp_path, monkeypatch):
        """Resolving paths must be side-effect free; ensure() is the opt-in."""
        from omicsflow import paths

        home = tmp_path / "fresh_home"
        monkeypatch.setenv("OMICSFLOW_HOME", str(home))
        monkeypatch.delenv("OMICSFLOW_SKILLS_DIR", raising=False)

        paths.home()
        paths.db_path()
        paths.runs_dir()
        paths.skills_dir()

        assert not home.exists(), "path resolution must not create directories"

    def test_ensure_creates_runtime_dirs(self, tmp_path, monkeypatch):
        from omicsflow import paths

        monkeypatch.setenv("OMICSFLOW_HOME", str(tmp_path / "h2"))
        created = paths.ensure_runtime_dirs()
        assert created
        assert paths.runs_dir().is_dir()
        assert paths.logs_dir().is_dir()

    def test_skills_dir_prefers_explicit_override(self, tmp_path, monkeypatch):
        from omicsflow import paths

        custom = tmp_path / "my_skills"
        custom.mkdir()
        (custom / "a.md").write_text("---\nname: a\n---\nbody", encoding="utf-8")
        monkeypatch.setenv("OMICSFLOW_SKILLS_DIR", str(custom))
        assert paths.skills_dir() == custom.resolve()

    def test_bundled_workflows_are_present(self):
        """The wheel must carry workflows and modules, or pipelines cannot run."""
        from omicsflow import paths

        wf = list(paths.workflows_dir().glob("*.nf"))
        mods = list(paths.modules_dir().rglob("*.nf"))
        assert wf, "no workflows bundled"
        assert mods, "no modules bundled"

    def test_bundled_contracts_are_present(self):
        """The wheel must carry the JSON schemas for the same reason.

        These are published specifications, so they ship with the package. A
        wheel that omits them makes ``pipeline validate`` answer UNVALIDATED for
        every assay on a clean install while the source tree still passes — the
        exact gap that unit tests passing ``contracts_dir=`` never caught.
        """
        from omicsflow import paths

        schemas = list((paths.bundled_assets() / "contracts").glob("*.json"))
        assert schemas, "no contract schemas bundled"

        # Count against what actually ships, not a hard-coded number: every
        # assay with a workflow on disk must have a params schema.
        from omicsflow.services.pipeline_catalog import list_pipelines

        available = [e["assay"] for e in list_pipelines()["pipelines"] if e["available"]]
        names = {p.name for p in schemas}
        absent = [a for a in available if f"{a}.params.schema.json" not in names]
        assert not absent, f"available pipelines with no bundled schema: {absent}"

        # And they must be reachable through the loader's own default path.
        from omicsflow.contracts import PipelineContract

        contract = PipelineContract.load("rnaseq")
        assert contract is not None, "shipped rnaseq contract not on the default path"


# --------------------------------------------------------------------------
# config
# --------------------------------------------------------------------------


class TestConfig:
    def test_local_mode_defaults_to_sqlite(self, tmp_path, monkeypatch):
        from omicsflow.config import Settings

        monkeypatch.setenv("OMICSFLOW_HOME", str(tmp_path / "h"))
        settings = Settings()
        assert settings.mode == "local"
        assert settings.resolved_database_url().startswith("sqlite")
        assert settings.uses_celery() is False

    def test_server_mode_uses_postgres_and_celery(self, tmp_path, monkeypatch):
        from omicsflow.config import Settings

        monkeypatch.delenv("OMICSFLOW_DATABASE_URL", raising=False)
        settings = Settings(mode="server")
        assert settings.resolved_database_url().startswith("postgresql")
        assert settings.uses_celery() is True

    def test_explicit_url_beats_mode(self):
        from omicsflow.config import Settings

        settings = Settings(mode="server", database_url="sqlite+aiosqlite:///x.db")
        assert settings.resolved_database_url() == "sqlite+aiosqlite:///x.db"


# --------------------------------------------------------------------------
# first-run assets
# --------------------------------------------------------------------------


def _make_corpus(root: Path, docs: dict) -> Path:
    root.mkdir(parents=True, exist_ok=True)
    for name, body in docs.items():
        (root / name).write_text(body, encoding="utf-8")
    return root


def _make_archive(tmp_path: Path, docs: dict) -> Path:
    src = _make_corpus(tmp_path / "src", docs)
    archive = tmp_path / "corpus.tar.gz"
    with tarfile.open(archive, "w:gz") as tar:
        tar.add(src, arcname="skills")
    return archive


class TestAssets:
    def test_freeze_then_verify_roundtrip(self, tmp_path):
        from omicsflow import assets

        root = _make_corpus(tmp_path / "c", {"a.md": "body a", "b.md": "body b"})
        manifest = assets.freeze_manifest(root, version="test")
        assert manifest["file_count"] == 2

        result = assets.verify(root)
        assert result.ok
        assert result.checked == 2

    def test_tampered_file_is_detected(self, tmp_path):
        from omicsflow import assets

        root = _make_corpus(tmp_path / "c", {"a.md": "original"})
        assets.freeze_manifest(root)
        (root / "a.md").write_text("tampered", encoding="utf-8")

        result = assets.verify(root)
        assert not result.ok
        assert result.mismatched == ["a.md"]

    def test_missing_file_is_detected(self, tmp_path):
        from omicsflow import assets

        root = _make_corpus(tmp_path / "c", {"a.md": "x", "b.md": "y"})
        assets.freeze_manifest(root)
        (root / "b.md").unlink()

        result = assets.verify(root)
        assert not result.ok
        assert result.missing == ["b.md"]

    def test_verify_without_manifest_only_checks_nonempty(self, tmp_path):
        from omicsflow import assets

        root = _make_corpus(tmp_path / "c", {"a.md": "x"})
        result = assets.verify(root)
        assert result.ok and result.checked == 1

        empty = tmp_path / "empty"
        empty.mkdir()
        assert not assets.verify(empty).ok

    def test_fetch_installs_and_verifies(self, tmp_path, monkeypatch):
        from omicsflow import assets

        archive = _make_archive(tmp_path, {"a.md": "body a", "b.md": "body b"})
        # Freeze the expected manifest from the same content.
        src = _make_corpus(tmp_path / "expect", {"a.md": "body a", "b.md": "body b"})
        expected = assets.freeze_manifest(src)

        dest = tmp_path / "installed"
        info = assets.fetch_corpus(archive.as_uri(), dest, expected_manifest=expected)
        assert info["checked"] == 2
        assert (dest / "a.md").is_file()

    def test_fetch_refuses_when_verification_fails(self, tmp_path):
        from omicsflow import assets

        archive = _make_archive(tmp_path, {"a.md": "actual"})
        src = _make_corpus(tmp_path / "expect", {"a.md": "different"})
        expected = assets.freeze_manifest(src)

        dest = tmp_path / "should_not_exist"
        with pytest.raises(assets.AssetError):
            assets.fetch_corpus(archive.as_uri(), dest, expected_manifest=expected)
        assert not (dest / "a.md").exists()

    def test_missing_corpus_without_url_is_actionable(self, tmp_path, monkeypatch):
        from omicsflow import assets

        # Point at an explicitly empty location: with no override, skills_dir()
        # intentionally falls back to a source checkout during development, so
        # the "absent" case must be stated rather than inferred.
        monkeypatch.setenv("OMICSFLOW_HOME", str(tmp_path / "h"))
        monkeypatch.setenv("OMICSFLOW_SKILLS_DIR", str(tmp_path / "absent"))
        with pytest.raises(assets.AssetError) as exc:
            assets.ensure_corpus(url=None)
        message = str(exc.value)
        assert "skills" in message
        assert "verify" in message  # offers the manual path


# --------------------------------------------------------------------------
# CLI
# --------------------------------------------------------------------------


class TestCLI:
    def test_version_exits_zero(self, capsys):
        from omicsflow.cli import main

        with pytest.raises(SystemExit) as exc:
            main(["--version"])
        assert exc.value.code == 0

    def test_init_writes_config_and_dirs(self, tmp_path, monkeypatch, capsys):
        from omicsflow.cli import main

        monkeypatch.setenv("OMICSFLOW_HOME", str(tmp_path / "home"))
        assert main(["init"]) == 0

        home = tmp_path / "home"
        assert (home / "config.toml").is_file()
        assert (home / "data" / "runs").is_dir()
        config = (home / "config.toml").read_text(encoding="utf-8")
        assert 'mode = "local"' in config

    def test_init_is_idempotent(self, tmp_path, monkeypatch, capsys):
        from omicsflow.cli import main

        monkeypatch.setenv("OMICSFLOW_HOME", str(tmp_path / "home"))
        main(["init"])
        before = (tmp_path / "home" / "config.toml").read_text(encoding="utf-8")
        main(["init"])
        after = (tmp_path / "home" / "config.toml").read_text(encoding="utf-8")
        assert before == after

    def test_pipeline_list_reports_availability(self, tmp_path, monkeypatch, capsys):
        from omicsflow.cli import main

        monkeypatch.setenv("OMICSFLOW_HOME", str(tmp_path / "home"))
        assert main(["pipeline", "list"]) == 0
        out = capsys.readouterr().out
        assert "pipelines available" in out

    def test_pipeline_show_unknown_assay_fails(self, tmp_path, monkeypatch):
        from omicsflow.cli import main

        monkeypatch.setenv("OMICSFLOW_HOME", str(tmp_path / "home"))
        assert main(["pipeline", "show", "not_a_real_assay"]) == 2

    def test_skill_stats_runs_without_corpus(self, tmp_path, monkeypatch, capsys):
        """A missing corpus must not crash the CLI; it reports zero."""
        from omicsflow.cli import main

        monkeypatch.setenv("OMICSFLOW_HOME", str(tmp_path / "home"))
        monkeypatch.setenv("OMICSFLOW_SKILLS_DIR", str(tmp_path / "nope"))
        assert main(["skill", "stats"]) == 0
        payload = json.loads(capsys.readouterr().out)
        assert "skills_indexed" in payload

    def test_doctor_does_not_crash_without_anything(self, tmp_path, monkeypatch, capsys):
        """doctor must run on a bare machine and explain, not explode."""
        from omicsflow.cli import main

        monkeypatch.setenv("OMICSFLOW_HOME", str(tmp_path / "home"))
        monkeypatch.setenv("OMICSFLOW_SKILLS_DIR", str(tmp_path / "nope"))
        code = main(["doctor", "--port", "0"])
        # 0 = all good, 1 = blocking issues; both are valid answers, a crash is not.
        assert code in (0, 1)
        out = capsys.readouterr().out
        assert "PASS" in out or "FAIL" in out


class TestWebBundle:
    """The UI must ship inside the wheel.

    For a long time `web/` was an empty directory, so `omicsflow serve` was
    API-only and the UI existed only for people running `npm run dev` from a
    checkout. These guards fail when the bundle regresses to empty.
    """

    def test_web_bundle_is_present(self):
        from omicsflow import paths

        web = paths.web_dist()
        assert web.is_dir(), f"web bundle directory missing: {web}"
        index = web / "index.html"
        assert index.is_file(), "web/index.html missing — UI would be unreachable"
        assert index.stat().st_size > 0, "web/index.html is empty"

    def test_web_bundle_has_assets_and_css(self):
        from omicsflow import paths

        assets = list((paths.web_dist() / "assets").glob("**/*"))
        assert assets, "no built assets — run scripts/build_frontend.sh"

        css = [p for p in assets if p.suffix == ".css"]
        assert css, "no CSS emitted"

        # A tailwind build emits kilobytes; a few hundred bytes means the
        # `@apply` directives were never compiled (the missing postcss config
        # bug), which silently stripped the whole design system.
        biggest = max(p.stat().st_size for p in css)
        assert biggest > 8000, (
            f"largest CSS is only {biggest} bytes; the stylesheet looks "
            f"uncompiled (check frontend/postcss.config.js)"
        )

    def test_built_css_contains_no_raw_apply(self):
        """`@apply` must be compiled away; leftovers mean Tailwind never ran."""
        from omicsflow import paths

        css_files = list((paths.web_dist() / "assets").glob("**/*.css"))
        for path in css_files:
            text = path.read_text(encoding="utf-8", errors="replace")
            assert "@apply" not in text, (
                f"{path.name} still contains raw @apply — postcss/tailwind did "
                f"not run during the build"
            )
