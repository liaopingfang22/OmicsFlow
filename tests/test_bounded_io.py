"""Guards for the memory-bounded I/O paths.

Two real defects motivated these:

1. ``upload_dataset`` did ``await file.read()`` and handed the bytes to the
   storage layer. ``max_upload_size`` defaults to 10 GB, so a single BAM would
   have been materialised in RAM — the process is OOM-killed, not returning a
   413. ``max_upload_size`` was also never checked anywhere.
2. ``nextflow._tail`` used ``readlines()``, loading a multi-GB log in full just
   to return its last 200 lines.

Each test asserts an observable property of the bounded implementation, and each
was verified to fail when the old implementation is restored.
"""
from __future__ import annotations

import tracemalloc

import pytest

from omicsflow.services.nextflow import NextflowService
from omicsflow.services.storage import StorageService, UploadTooLarge


async def _chunks(total: int, chunk: int = 1 << 20):
    sent = 0
    while sent < total:
        size = min(chunk, total - sent)
        yield b"x" * size
        sent += size


# --------------------------------------------------------------- streaming
class TestStreamedUpload:
    async def test_writes_whole_body_and_reports_true_size(self, tmp_path):
        svc = StorageService(root=tmp_path)
        result = await svc.save_stream(_chunks(3 * 1024 * 1024), "sample.fastq.gz", "u1")
        written = (tmp_path / "u1").glob("*sample.fastq.gz")
        files = list(written)
        assert len(files) == 1
        assert result["size"] == 3 * 1024 * 1024
        assert files[0].stat().st_size == 3 * 1024 * 1024
        assert len(result["checksum"]) == 64

    async def test_peak_memory_does_not_track_file_size(self, tmp_path):
        """The whole point: 64 MB of body must not cost 64 MB of RSS."""
        svc = StorageService(root=tmp_path)
        tracemalloc.start()
        await svc.save_stream(_chunks(64 * 1024 * 1024), "big.bin", "u1")
        _, peak = tracemalloc.get_traced_memory()
        tracemalloc.stop()
        # Chunked copies peak at a few MB; reading it all would exceed 60 MB.
        assert peak < 16 * 1024 * 1024, f"peak {peak/1024/1024:.1f} MB looks unstreamed"

    async def test_ceiling_is_enforced_and_partial_file_removed(self, tmp_path):
        svc = StorageService(root=tmp_path)
        with pytest.raises(UploadTooLarge):
            await svc.save_stream(_chunks(8 * 1024 * 1024), "too.bin", "u1", max_bytes=1024 * 1024)
        # A rejected upload must not appear as a dataset, in any form.
        assert list((tmp_path / "u1").glob("*.part")) == []
        assert list((tmp_path / "u1").glob("*too.bin")) == []

    async def test_checksum_matches_the_bytes_on_disk(self, tmp_path):
        import hashlib

        svc = StorageService(root=tmp_path)
        body = [b"alpha", b"beta", b"gamma"]
        result = await svc.save_stream(_iter(body), "f.txt", "u1")
        expected = hashlib.sha256(b"".join(body)).hexdigest()
        assert result["checksum"] == expected


async def _iter(items):
    for item in items:
        yield item


# ------------------------------------------------------------------- log tail
class TestLogTailIsBounded:
    def _make_log(self, path, lines: int) -> None:
        with open(path, "w") as fh:
            for i in range(lines):
                fh.write(f"[task {i}] process=RUNNING elapsed={i}s\n")

    def test_returns_last_n_lines_in_order(self, tmp_path):
        log = tmp_path / "run.log"
        self._make_log(log, 5000)
        tail = NextflowService._tail(log, 100)
        rows = tail.splitlines()
        assert len(rows) == 100
        assert rows[-1].endswith("elapsed=4999s")
        assert rows[0].endswith("elapsed=4900s")

    def test_memory_stays_bounded_on_a_large_log(self, tmp_path):
        log = tmp_path / "run.log"
        self._make_log(log, 300_000)  # ~17 MB
        tracemalloc.start()
        NextflowService._tail(log, 200)
        _, peak = tracemalloc.get_traced_memory()
        tracemalloc.stop()
        assert peak < 2 * 1024 * 1024, f"peak {peak/1024:.0f} KB looks like a full read"

    def test_short_file_is_returned_whole(self, tmp_path):
        log = tmp_path / "run.log"
        self._make_log(log, 3)
        rows = NextflowService._tail(log, 200).splitlines()
        assert len(rows) == 3

    def test_empty_and_missing_files_are_safe(self, tmp_path):
        empty = tmp_path / "empty.log"
        empty.write_text("")
        assert NextflowService._tail(empty, 10) == ""
        assert NextflowService._tail(tmp_path / "nope.log", 10) == ""


# --------------------------------------------------------------- pagination
class TestListEndpointsArePaged:
    def test_task_list_declares_a_ceiling(self):
        """A page size the caller cannot raise past 500."""
        import inspect

        from omicsflow.api import tasks as tasks_api

        src = inspect.getsource(tasks_api.list_tasks)
        assert "limit" in src and "offset" in src
        assert ".limit(limit)" in src, "task list must push LIMIT into SQL"

        # FastAPI wraps the annotation in Query(...); bounds live in `metadata`
        # as Ge/Le constraint objects rather than as attributes on Query.
        annotation = inspect.signature(tasks_api.list_tasks).parameters["limit"].default
        bounds = {type(m).__name__: getattr(m, "le", getattr(m, "ge", None)) for m in annotation.metadata}
        assert bounds.get("Le") == 500, f"page size ceiling is {bounds.get('Le')}, expected 500"
