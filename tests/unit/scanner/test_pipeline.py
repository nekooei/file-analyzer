from __future__ import annotations

import os
import tempfile
from collections import defaultdict
from pathlib import Path

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st

from file_analyzer.core.scanner import hashing
from file_analyzer.core.scanner.hashing import PARTIAL_BYTES
from file_analyzer.core.scanner.pipeline import ScanOptions, ScanPipeline
from file_analyzer.core.store.db import connect


def _options(root: Path, database: Path, **kwargs: object) -> ScanOptions:
    return ScanOptions(roots=(str(root),), db_path=str(database), progress_interval_s=0, **kwargs)  # type: ignore[arg-type]


def test_core_source_does_not_import_qt_or_ui() -> None:
    import ast

    import file_analyzer.core as core

    root = Path(core.__file__).resolve().parent
    forbidden = ("PySide6", "file_analyzer.ui", "file_analyzer.services")
    for path in root.rglob("*.py"):
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            modules: list[str] = []
            if isinstance(node, ast.Import):
                modules.extend(alias.name for alias in node.names)
            elif isinstance(node, ast.ImportFrom) and node.module:
                modules.append(node.module)
            for module in modules:
                assert not module.startswith(forbidden), f"{path} imports {module}"


def test_duplicate_partial_and_full_pipeline(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "tree"
    root.mkdir()
    (root / "a.txt").write_bytes(b"aaaa")
    (root / "b.txt").write_bytes(b"aaaa")
    (root / "c.txt").write_bytes(b"bbbb")
    (root / "empty").write_bytes(b"")
    full_calls: list[str] = []
    real_full = hashing.full_hash

    def spy_full(path: str, *, chunk_size: int = hashing.DEFAULT_FULL_CHUNK) -> tuple[bytes, int]:
        full_calls.append(Path(path).name)
        return real_full(path, chunk_size=chunk_size)

    monkeypatch.setattr(hashing, "full_hash", spy_full)
    result = ScanPipeline(_options(root, tmp_path / "c.db")).run()
    assert result.status == "completed"
    assert result.files == 4
    assert result.zero_byte_files == 1
    assert result.exact_groups == 1
    assert set(full_calls) == {"a.txt", "b.txt"}
    conn = connect(tmp_path / "c.db")
    try:
        zeros = conn.execute("SELECT partial_hash, full_hash FROM file WHERE size = 0").fetchall()
        assert [(row[0], row[1]) for row in zeros] == [(None, None)]
        mixed: dict[int, set[bytes | None]] = defaultdict(set)
        for group_id, digest in conn.execute(
            """
            SELECT g.id, f.full_hash
            FROM dup_group AS g
            JOIN dup_member AS m ON m.group_id = g.id
            JOIN file AS f ON f.id = m.file_id
            WHERE g.kind = 'exact'
            """
        ):
            mixed[int(group_id)].add(digest)
        assert mixed
        assert all(len(hashes) == 1 for hashes in mixed.values())
    finally:
        conn.close()


def test_hardlinks_are_not_grouped_until_a_real_copy_exists(tmp_path: Path) -> None:
    root = tmp_path / "tree"
    root.mkdir()
    original = root / "a.txt"
    original.write_bytes(b"same-content")
    os.link(original, root / "a-link.txt")
    database = tmp_path / "c.db"
    alone = ScanPipeline(_options(root, database)).run()
    assert alone.exact_groups == 0
    (root / "copy.txt").write_bytes(b"same-content")
    grouped = ScanPipeline(_options(root, tmp_path / "c2.db")).run()
    assert grouped.exact_groups == 1
    conn = connect(tmp_path / "c2.db")
    try:
        row = conn.execute(
            "SELECT total_size, reclaimable FROM dup_group WHERE kind = 'exact'"
        ).fetchone()
        assert row is not None
        assert row[0] == 2 * len(b"same-content")
        assert row[1] == len(b"same-content")
    finally:
        conn.close()


def test_warm_cache_and_changed_file(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    root = tmp_path / "tree"
    root.mkdir()
    payload = b"0123456789abcdef"
    (root / "a.bin").write_bytes(payload)
    (root / "b.bin").write_bytes(payload)
    database = tmp_path / "c.db"
    first = ScanPipeline(_options(root, database)).run()
    assert first.files_hashed >= 2
    second = ScanPipeline(_options(root, database)).run()
    assert second.status == "completed"
    assert second.files_hashed == 0
    assert second.bytes_hashed == 0
    assert second.bytes_inspected == 0
    assert second.hashes_reused >= 2
    assert second.exact_groups == first.exact_groups

    (root / "a.bin").write_bytes(b"0123456789ABCDEF")
    calls: list[str] = []
    real_partial = hashing.partial_hash
    real_full = hashing.full_hash

    def spy_partial(
        path: str,
        *,
        size: int | None = None,
        chunk: int = PARTIAL_BYTES,
        middle_after: int = hashing.MIDDLE_THRESHOLD,
    ) -> tuple[bytes, int]:
        calls.append(Path(path).name)
        return real_partial(path, size=size, chunk=chunk, middle_after=middle_after)

    def spy_full(path: str, *, chunk_size: int = hashing.DEFAULT_FULL_CHUNK) -> tuple[bytes, int]:
        calls.append(Path(path).name)
        return real_full(path, chunk_size=chunk_size)

    monkeypatch.setattr(hashing, "partial_hash", spy_partial)
    monkeypatch.setattr(hashing, "full_hash", spy_full)
    third = ScanPipeline(_options(root, database)).run()
    assert third.files_hashed >= 1
    assert calls
    assert set(calls) == {"a.bin"}


def test_cancel_then_resume_matches_full_scan(tmp_path: Path) -> None:
    root = tmp_path / "tree"
    root.mkdir()
    body = b"resume-body"
    for index in range(20):
        (root / f"f{index}.txt").write_bytes(body + bytes([index]))
    (root / "dup.txt").write_bytes(body + bytes([0]))
    full = ScanPipeline(_options(root, tmp_path / "full.db")).run()
    partial_db = tmp_path / "partial.db"
    pipe = ScanPipeline(_options(root, partial_db))

    def stop(progress: object) -> None:
        seen = getattr(progress, "files_seen", 0)
        stage = getattr(progress, "stage", "")
        if stage == "enumerate" and isinstance(seen, int) and seen >= 5:
            pipe.cancel()

    mid = pipe.run(stop)
    assert mid.status == "cancelled"
    assert mid.files < full.files
    done = ScanPipeline(_options(root, partial_db)).resume()
    assert done.status == "completed"
    assert done.files == full.files
    assert done.exact_groups == full.exact_groups


def test_pause_persists_and_resume_finishes(tmp_path: Path) -> None:
    root = tmp_path / "tree"
    root.mkdir()
    for index in range(8):
        (root / f"p{index}.txt").write_text(f"v{index}")
    pipe = ScanPipeline(_options(root, tmp_path / "c.db"))

    def pause(progress: object) -> None:
        seen = getattr(progress, "files_seen", 0)
        if getattr(progress, "stage", "") == "enumerate" and isinstance(seen, int) and seen >= 3:
            pipe.pause()

    paused = pipe.run(pause)
    assert paused.status == "paused"
    finished = ScanPipeline(_options(root, tmp_path / "c.db")).resume()
    assert finished.status == "completed"
    assert finished.files == 8


def test_missing_root_completes_with_an_error(tmp_path: Path) -> None:
    result = ScanPipeline(_options(tmp_path / "missing", tmp_path / "c.db")).run()
    assert result.status == "completed"
    assert result.files == 0
    assert result.errors >= 1


def test_read_error_is_stored(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    root = tmp_path / "tree"
    root.mkdir()
    (root / "a.txt").write_bytes(b"zzzz")
    (root / "b.txt").write_bytes(b"zzzz")

    def boom(
        path: str,
        *,
        size: int | None = None,
        chunk: int = PARTIAL_BYTES,
        middle_after: int = hashing.MIDDLE_THRESHOLD,
    ) -> tuple[bytes, int]:
        del path, size, chunk, middle_after
        raise OSError(5, "Input/output error")

    monkeypatch.setattr(hashing, "partial_hash", boom)
    result = ScanPipeline(_options(root, tmp_path / "c.db")).run()
    assert result.errors >= 1
    conn = connect(tmp_path / "c.db")
    try:
        rows = conn.execute("SELECT read_error, full_hash FROM file").fetchall()
        assert rows
        assert all(row[0] and row[1] is None for row in rows)
    finally:
        conn.close()


@settings(max_examples=6, deadline=None)
@given(st.lists(st.integers(min_value=0, max_value=4), min_size=1, max_size=4))
def test_zero_byte_files_are_never_hashed(sizes: list[int]) -> None:
    with tempfile.TemporaryDirectory() as raw:
        root = Path(raw)
        calls: list[str] = []
        real_partial = hashing.partial_hash
        real_full = hashing.full_hash

        def spy_partial(
            path: str,
            *,
            size: int | None = None,
            chunk: int = PARTIAL_BYTES,
            middle_after: int = hashing.MIDDLE_THRESHOLD,
        ) -> tuple[bytes, int]:
            calls.append(Path(path).name)
            return real_partial(path, size=size, chunk=chunk, middle_after=middle_after)

        def spy_full(
            path: str, *, chunk_size: int = hashing.DEFAULT_FULL_CHUNK
        ) -> tuple[bytes, int]:
            calls.append(Path(path).name)
            return real_full(path, chunk_size=chunk_size)

        hashing.partial_hash = spy_partial  # type: ignore[method-assign]
        hashing.full_hash = spy_full  # type: ignore[method-assign]
        try:
            for index, size in enumerate(sizes):
                (root / f"n{index}.bin").write_bytes(b"q" * size)
                if size:
                    (root / f"d{index}.bin").write_bytes(b"q" * size)
            (root / "zero.bin").write_bytes(b"")
            database = root.parent / f"{root.name}.catalog.db"
            result = ScanPipeline(
                ScanOptions(roots=(str(root),), db_path=str(database), progress_interval_s=0)
            ).run()
            assert result.status == "completed"
            assert "zero.bin" not in calls
            for index, size in enumerate(sizes):
                if size == 0:
                    assert f"n{index}.bin" not in calls
            conn = connect(database)
            try:
                stored = conn.execute(
                    "SELECT partial_hash, full_hash FROM file WHERE size = 0"
                ).fetchall()
                assert stored
                assert all(row[0] is None and row[1] is None for row in stored)
            finally:
                conn.close()
        finally:
            hashing.partial_hash = real_partial
            hashing.full_hash = real_full
