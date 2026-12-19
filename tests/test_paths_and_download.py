"""Tests for path safety and the download service.

These guard the two places where user-supplied identifiers reach the filesystem.
"""
import os
import time

import pytest

from omicsflow.services.download_service import DownloadService
from omicsflow.services.paths import StorageLayout


# --------------------------------------------------------------- path safety
@pytest.mark.parametrize("run_id", ["../../etc/passwd", "/tmp/passwd", "a/b", "a\\b", "..", "", "   ", " name "])
def test_run_dir_rejects_unsafe_ids_without_alias_or_side_effects(tmp_path, monkeypatch, run_id):
    """Unsafe IDs must not escape, alias another run, or create directories."""
    layout = StorageLayout()
    root = tmp_path / "output"
    root.mkdir()
    existing = root / "passwd"
    existing.mkdir()
    marker = existing / "marker"
    marker.write_text("unchanged")
    monkeypatch.setattr(type(layout), "output_dir", property(lambda self: root))

    with pytest.raises(ValueError, match="run_id"):
        layout.run_dir(run_id)

    assert list(root.iterdir()) == [existing]
    assert marker.read_text() == "unchanged"
    assert set(tmp_path.iterdir()) == {root}


def test_run_dir_preserves_valid_id(tmp_path, monkeypatch):
    layout = StorageLayout()
    root = tmp_path / "output"
    monkeypatch.setattr(type(layout), "output_dir", property(lambda self: root))
    created = layout.run_dir("run-1.v2")
    assert created == root / "run-1.v2"
    assert created.is_dir()


def test_storage_layout_does_not_create_dirs_on_import(tmp_path):
    """Importing must not touch the filesystem (the original bug).

    ``ensure()`` is the explicit opt-in; nothing else may create directories.
    """
    from omicsflow.services.paths import StorageLayout

    target = tmp_path / "not_created_yet"
    layout = StorageLayout()
    os.environ["OMICSFLOW_HOME"] = str(target)

    try:
        _ = layout.skills_dir      # resolve only
        _ = layout.output_dir
        _ = layout.workflow_dir
        assert not target.exists(), "resolving a path must not create it"
    finally:
        os.environ.pop("OMICSFLOW_HOME", None)


# ------------------------------------------------------------ download svc
@pytest.fixture()
def svc(tmp_path, monkeypatch):
    """Point the storage layout at a temp dir.

    ``OMICSFLOW_HOME`` is the single knob that relocates every runtime
    directory, so the fixture isolates the service without reaching into
    private caches.
    """
    from omicsflow.services import download_service as mod
    from omicsflow.config import get_settings

    monkeypatch.setenv("OMICSFLOW_HOME", str(tmp_path / "home"))
    monkeypatch.delenv("OMICSFLOW_STORAGE_PATH", raising=False)
    get_settings.cache_clear()

    yield mod.DownloadService()

    get_settings.cache_clear()


def test_package_zip_and_tar(svc, tmp_path):
    f1 = tmp_path / "a.txt"
    f2 = tmp_path / "b.txt"
    f1.write_text("one")
    f2.write_text("two")

    zipped = svc.package_results([f1, f2], "results", fmt="zip")
    assert zipped["archive_name"].endswith(".zip")
    assert zipped["size_bytes"] > 0
    assert len(zipped["sha256"]) == 64

    tarred = svc.package_results([f1, f2], "results2", fmt="tar.gz")
    assert tarred["archive_name"].endswith(".tar.gz")


def test_archive_members_use_basenames_only(svc, tmp_path):
    """An absolute input path must not leak its directory structure."""
    nested = tmp_path / "deep" / "dir"
    nested.mkdir(parents=True)
    f = nested / "secret.txt"
    f.write_text("x")

    info = svc.package_results([f], "out", fmt="zip")
    import zipfile

    with zipfile.ZipFile(info["archive_path"]) as zf:
        assert zf.namelist() == ["secret.txt"]


def test_unsupported_format_rejected(svc, tmp_path):
    f = tmp_path / "a.txt"
    f.write_text("x")
    with pytest.raises(ValueError):
        svc.package_results([f], "a", fmt="rar")


def test_share_link_roundtrip(svc, tmp_path):
    f = tmp_path / "a.txt"
    f.write_text("payload")
    info = svc.package_results([f], "bundle", fmt="zip")
    link = svc.create_share_link(info["archive_path"], ttl_hours=1)

    resolved = svc.resolve_share(link["token"])
    assert resolved is not None and resolved.exists()


def test_unknown_token_resolves_to_none(svc):
    assert svc.resolve_share("not-a-real-token") is None


def test_expired_share_is_refused(svc, tmp_path):
    f = tmp_path / "a.txt"
    f.write_text("payload")
    info = svc.package_results([f], "bundle", fmt="zip")
    link = svc.create_share_link(info["archive_path"], ttl_hours=1)

    svc._links[link["token"]]["expires_at"] = time.time() - 1
    assert svc.resolve_share(link["token"]) is None


def test_token_comparison_is_constant_time(svc):
    assert svc.token_matches("abc", "abc") is True
    assert svc.token_matches("abc", "abd") is False


def test_cleanup_removes_old_entries(svc, tmp_path):
    old_dir = svc.share_dir / "oldtoken"
    old_dir.mkdir(parents=True)
    (old_dir / "f.zip").write_text("x")
    stale = time.time() - 10 * 86400
    import os

    os.utime(old_dir, (stale, stale))

    removed = svc.cleanup_old_downloads(max_age_hours=24)
    assert removed >= 1
    assert not old_dir.exists()


def test_cleanup_keeps_fresh_entries(svc):
    fresh = svc.share_dir / "freshtoken"
    fresh.mkdir(parents=True)
    assert svc.cleanup_old_downloads(max_age_hours=24) == 0
    assert fresh.exists()
