"""File storage for uploaded datasets.

Rewritten so that construction does **not** touch the filesystem. The previous
version resolved ``settings.storage_path`` and called ``mkdir`` inside
``__init__``, and was instantiated at module import -- which made importing the
API fail on any host without that directory, and made the whole package
unusable after a plain ``pip install``.

The directory is now resolved per call from :mod:`omicsflow.paths`, so it also
follows ``OMICSFLOW_HOME`` without a restart.
"""
from __future__ import annotations

import hashlib
import os
import shutil
from datetime import datetime
from pathlib import Path
from typing import AsyncIterator, Optional

import aiofiles


class UploadTooLarge(Exception):
    """Raised when an upload body exceeds the configured ceiling."""

    def __init__(self, seen: int, limit: int) -> None:
        self.seen = seen
        self.limit = limit
        super().__init__(f"upload exceeded the {limit} byte limit (stopped at {seen})")


class StorageService:
    def __init__(self, root: Optional[Path] = None):
        self._explicit_root = Path(root) if root else None

    # ------------------------------------------------------------------ paths
    @property
    def storage_path(self) -> Path:
        """Resolved on every access; created on demand by :meth:`_ensure`."""
        if self._explicit_root is not None:
            root = self._explicit_root
        else:
            from omicsflow.config import get_settings
            from omicsflow import paths

            configured = getattr(get_settings(), "storage_path", "")
            root = Path(configured).expanduser() if configured else paths.data_dir() / "uploads"
        return root

    def _ensure(self, target: Path) -> Path:
        target.mkdir(parents=True, exist_ok=True)
        return target

    # ----------------------------------------------------------------- upload
    async def save_stream(
        self,
        stream: AsyncIterator[bytes],
        filename: str,
        user_id: str,
        *,
        max_bytes: Optional[int] = None,
        chunk_size: int = 1024 * 1024,
    ) -> dict:
        """Write an upload to disk in chunks, never holding it in memory.

        The old path was ``await file.read()`` then ``upload_file(content)``.
        With ``max_upload_size`` set to 10 GB, one BAM would be materialised in
        RAM in full and the container would be OOM-killed instead of returning
        a clear error. This streams to a ``.part`` file in the destination
        directory, hashing as it goes, and only renames to the final name once
        the whole body has been received.

        Exceeding ``max_bytes`` raises :class:`UploadTooLarge` and removes the
        partial file, so a rejected upload never appears as a dataset.
        """
        user_dir = self._ensure(self.storage_path / user_id)

        timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
        safe_filename = "".join(
            c if c.isalnum() or c in "._-" else "_" for c in (filename or "upload")
        )
        dest_path = user_dir / f"{timestamp}_{safe_filename}"
        temp_path = dest_path.with_name(dest_path.name + ".part")

        digest = hashlib.sha256()
        total = 0

        try:
            async with aiofiles.open(temp_path, "wb") as fh:
                async for chunk in stream:
                    if not chunk:
                        continue
                    total += len(chunk)
                    if max_bytes is not None and total > max_bytes:
                        raise UploadTooLarge(total, max_bytes)
                    digest.update(chunk)
                    await fh.write(chunk)
            os.replace(temp_path, dest_path)
        except BaseException:
            # Never leave a .part behind on failure or client disconnect.
            try:
                temp_path.unlink(missing_ok=True)
            except OSError:
                pass
            raise

        return {
            "path": str(dest_path),
            "size": total,
            "checksum": digest.hexdigest(),
            "filename": safe_filename,
        }

    async def upload_file(self, file_content: bytes, filename: str, user_id: str) -> dict:
        user_dir = self._ensure(self.storage_path / user_id)

        timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
        safe_filename = "".join(c if c.isalnum() or c in "._-" else "_" for c in filename)
        dest_path = user_dir / f"{timestamp}_{safe_filename}"

        async with aiofiles.open(dest_path, "wb") as fh:
            await fh.write(file_content)

        return {
            "path": str(dest_path),
            "size": len(file_content),
            "checksum": hashlib.sha256(file_content).hexdigest(),
            "filename": safe_filename,
        }

    async def download_file(self, file_path: str) -> Optional[bytes]:
        path = Path(file_path)
        if not path.exists():
            return None
        async with aiofiles.open(path, "rb") as fh:
            return await fh.read()

    async def delete_file(self, file_path: str) -> bool:
        path = Path(file_path)
        if path.exists():
            os.remove(path)
            return True
        return False

    def list_user_files(self, user_id: str) -> list:
        user_dir = self.storage_path / user_id
        if not user_dir.exists():
            return []
        files = []
        for item in user_dir.iterdir():
            if item.is_file():
                stat = item.stat()
                files.append({
                    "name": item.name,
                    "path": str(item),
                    "size": stat.st_size,
                    "modified": datetime.fromtimestamp(stat.st_mtime).isoformat(),
                })
        return files

    def get_file_info(self, file_path: str) -> Optional[dict]:
        path = Path(file_path)
        if not path.exists():
            return None
        stat = path.stat()
        return {
            "name": path.name,
            "path": str(path),
            "size": stat.st_size,
            "modified": datetime.fromtimestamp(stat.st_mtime).isoformat(),
        }


_service: Optional[StorageService] = None


def get_storage_service() -> StorageService:
    global _service
    if _service is None:
        _service = StorageService()
    return _service


def __getattr__(name: str):
    """Lazy ``storage_service`` so importing this module creates nothing."""
    if name == "storage_service":
        return get_storage_service()
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
