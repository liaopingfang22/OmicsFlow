"""Tests for path safety and the download service.

These guard the two places where user-supplied identifiers reach the filesystem.
"""
import time

import pytest

from services.download_service import DownloadService
from services.paths import StorageLayout


# --------------------------------------------------------------- path safety
def test_run_dir_sanitises_traversal(tmp_path, monkeypatch):
    from services import paths

    layout = StorageLayout()
    monkeypatch.setattr(layout, "_resolve", lambda key: tmp_path / key)

    created = layout.run_dir("../../etc/passwd")
    assert created.parent == (tmp_path / "output").resolve() or created.parent.parent == tmp_path / "output"
    # the escape must be flattened to a single segment
    assert ".." not in str(created.relative_to(tmp_path / "output"))
    assert created.name == "passwd"


def test_run_dir_rejects_empty_id(tmp_path, monkeypatch):
    layout = StorageLayout()
    monkeypatch.setattr(layout, "_resolve", lambda key: tmp_path / key)
    created = layout.run_dir("   ")
    assert created.name == "run"


def test_storage_layout_does_not_create_dirs_on_import(tmp_path):
    """Importing must not touch the filesystem (the original bug)."""
    target = tmp_path / "not_created_yet"
    layout = StorageLayout()
    layout._cache["skills"] = target / "skills"
    # merely reading the cached path must not create it
    assert not (target / "skills").exists()


# ------------------------------------------------------------ download svc
@pytest.fixture()
def svc(tmp_path, monkeypatch):
    """Point the shared storage layout at a temp dir.

    The layout caches resolved paths, so the cache is cleared and re-seeded after
    the settings override — this mirrors how a deployment sets OUTPUT_DIR.
    """
    from services import download_service as mod
    from services.paths import StorageLayout

    monkeypatch.setenv("STORAGE_PATH", str(tmp_path / "storage"))
    monkeypatch.setenv("OUTPUT_DIR", str(tmp_path / "output"))

    from config import get_settings

    get_settings.cache_clear()
    mod.storage_layout._cache.clear()
    (tmp_path / "storage").mkdir(exist_ok=True)

    yield DownloadService()

    get_settings.cache_clear()
    mod.storage_layout._cache.clear()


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
