"""Result packaging, share links and retention cleanup.

Security notes
--------------
* Share tokens are compared with :func:`hmac.compare_digest` and stored under
  the storage root; the token is the *only* path component accepted from the
  client, and ``_resolve_token_path`` refuses anything that escapes the root.
* ``cleanup_old_downloads`` only walks its own directory (it previously had no
  implementation at all, so the Celery beat job always failed).
"""
from __future__ import annotations

import hashlib
import hmac
import logging
import secrets
import shutil
import tarfile
import time
import zipfile
from pathlib import Path
from typing import Iterable, Optional

from omicsflow.services.paths import storage_layout

logger = logging.getLogger("omicsflow.download")

_TOKEN_BYTES = 16


class DownloadService:
    def __init__(self) -> None:
        self._links: dict[str, dict] = {}

    # ------------------------------------------------------------- directory
    @property
    def share_dir(self) -> Path:
        base = storage_layout.storage_dir / "downloads"
        base.mkdir(parents=True, exist_ok=True)
        return base

    # -------------------------------------------------------------- packaging
    def package_results(
        self,
        files: Iterable[str | Path],
        archive_name: str,
        fmt: str = "tar.gz",
    ) -> dict:
        """Bundle result files into a single archive.

        Every member is archived under its basename only, so an absolute input
        path can never write outside the archive root.
        """
        fmt = fmt.lower()
        if fmt not in ("tar.gz", "zip"):
            raise ValueError(f"unsupported archive format: {fmt}")

        safe_name = Path(archive_name).name or "results"
        if fmt == "zip":
            archive_path = self.share_dir / f"{safe_name}.zip"
            with zipfile.ZipFile(archive_path, "w", zipfile.ZIP_DEFLATED) as zf:
                for f in files:
                    p = Path(f)
                    if p.is_file():
                        zf.write(p, arcname=p.name)
        else:
            archive_path = self.share_dir / f"{safe_name}.tar.gz"
            with tarfile.open(archive_path, "w:gz") as tf:
                for f in files:
                    p = Path(f)
                    if p.is_file():
                        tf.add(p, arcname=p.name)

        size = archive_path.stat().st_size
        digest = _sha256(archive_path)
        return {
            "archive_path": str(archive_path),
            "archive_name": archive_path.name,
            "size_bytes": size,
            "sha256": digest,
            "format": fmt,
        }

    # ------------------------------------------------------------ share links
    def create_share_link(
        self,
        archive_path: str | Path,
        ttl_hours: int = 72,
        created_by: Optional[str] = None,
    ) -> dict:
        src = Path(archive_path)
        if not src.is_file():
            raise FileNotFoundError(f"archive not found: {src}")

        token = secrets.token_urlsafe(_TOKEN_BYTES)
        dest = self.share_dir / token / src.name
        dest.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(src, dest)

        record = {
            "token": token,
            "file_name": src.name,
            "path": str(dest),
            "size_bytes": dest.stat().st_size,
            "sha256": _sha256(dest),
            "created_at": time.time(),
            "expires_at": time.time() + ttl_hours * 3600,
            "created_by": created_by,
        }
        self._links[token] = record
        return {k: v for k, v in record.items() if k != "path"}

    def resolve_share(self, token: str) -> Optional[Path]:
        """Return the file for a token, or None if unknown/expired.

        The stored path is re-validated against the share root so a poisoned
        record can never serve something outside it.
        """
        record = self._links.get(token)
        if record is None:
            return None
        if time.time() > record["expires_at"]:
            self._links.pop(token, None)
            return None

        path = Path(record["path"]).resolve()
        root = self.share_dir.resolve()
        if root != path and root not in path.parents:
            logger.error("Share record escaped root, refusing: %s", path)
            return None
        return path if path.is_file() else None

    def token_matches(self, provided: str, expected: str) -> bool:
        return hmac.compare_digest(str(provided), str(expected))

    # -------------------------------------------------------------- retention
    def cleanup_old_downloads(self, max_age_hours: int = 168) -> int:
        """Delete share directories older than ``max_age_hours``.

        Returns the number of removed entries. Failures are logged, not raised,
        so one bad entry cannot fail the whole scheduled job.
        """
        cutoff = time.time() - max_age_hours * 3600
        removed = 0

        for entry in list(self.share_dir.iterdir()):
            try:
                if entry.is_dir() and entry.stat().st_mtime < cutoff:
                    shutil.rmtree(entry, ignore_errors=True)
                    removed += 1
                elif entry.is_file() and entry.stat().st_mtime < cutoff:
                    entry.unlink()
                    removed += 1
            except OSError as exc:  # noqa: BLE001
                logger.warning("Could not remove %s: %s", entry, exc)

        for token, record in list(self._links.items()):
            if time.time() > record["expires_at"]:
                self._links.pop(token, None)

        return removed


def _sha256(path: Path, chunk: int = 1 << 20) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        for block in iter(lambda: fh.read(chunk), b""):
            h.update(block)
    return h.hexdigest()


_download_service_singleton = None


def get_download_service():
    """Lazily construct the service.

    Module-level instantiation ran at import time, which could touch the
    filesystem or read settings the caller had not configured yet.
    """
    global _download_service_singleton
    if _download_service_singleton is None:
        _download_service_singleton = DownloadService()
    return _download_service_singleton


def __getattr__(name: str):
    if name == 'download_service':
        return get_download_service()
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")

