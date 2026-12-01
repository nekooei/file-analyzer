from __future__ import annotations

import os
from pathlib import Path

import pytest

from conftest import write
from file_analyzer.core.cancel import CancelledError, CancelToken
from file_analyzer.core.scanner import hashing, variants
from file_analyzer.core.scanner.walk import (
    DEFAULT_EXCLUDES,
    WalkOptions,
    walk,
    walk_options_from_patterns,
)


def test_walk_lists_files_recursively_and_skips_excluded(tmp_path: Path) -> None:
    write(tmp_path / "a.txt", b"1")
    write(tmp_path / "d1" / "d2" / "d3" / "b.txt", b"22")
    write(tmp_path / "$RECYCLE.BIN" / "junk.txt", b"x")
    write(tmp_path / "node_modules" / "pkg.js", b"x")
    files = {
        os.path.relpath(f.path, tmp_path): f
        for f in walk(str(tmp_path), WalkOptions(exclude_globs=("node_modules",)))
    }
    assert set(files) == {"a.txt", os.path.join("d1", "d2", "d3", "b.txt")}
    assert files["a.txt"].size == 1
    assert files["a.txt"].mtime_ns > 0


def test_settings_patterns_skip_defaults_globs_and_prefixes(tmp_path: Path) -> None:
    write(tmp_path / "keep.txt", b"1")
    write(tmp_path / "$RECYCLE.BIN" / "junk.txt", b"x")
    write(tmp_path / "nested" / "skip.tmp", b"x")
    write(tmp_path / "Archive" / "old.txt", b"x")
    options = walk_options_from_patterns(
        (*DEFAULT_EXCLUDES, "*.tmp", str(tmp_path / "Archive"))
    )
    names = {os.path.basename(entry.path) for entry in walk(str(tmp_path), options)}
    assert names == {"keep.txt"}


def test_walk_handles_deep_trees(tmp_path: Path) -> None:
    p = tmp_path
    for i in range(60):
        p = p / f"d{i}"
    write(p / "deep.txt", b"x")
    assert len(list(walk(str(tmp_path)))) == 1


def test_walk_skips_symlinked_dirs(tmp_path: Path) -> None:
    write(tmp_path / "real" / "f.txt", b"x")
    try:
        os.symlink(tmp_path / "real", tmp_path / "loop", target_is_directory=True)
    except (OSError, NotImplementedError):
        pytest.skip("symlinks not available")
    assert len(list(walk(str(tmp_path)))) == 1


def test_walk_reports_unreadable_root(tmp_path: Path) -> None:
    errors: list[str] = []
    assert list(walk(str(tmp_path / "missing"), on_error=lambda p, e: errors.append(p))) == []
    assert errors


def test_walk_honours_cancel(tmp_path: Path) -> None:
    write(tmp_path / "a.txt", b"1")
    token = CancelToken()
    token.cancel()
    with pytest.raises(CancelledError):
        list(walk(str(tmp_path), cancel=token))


def test_partial_hash_distinguishes_head_and_tail(tmp_path: Path) -> None:
    size = 1024 * 1024
    a = write(tmp_path / "a", b"\x01" * size)
    b = write(tmp_path / "b", b"\x01" * (size - 1) + b"\x02")
    c = write(tmp_path / "c", b"\x01" * size)
    assert hashing.partial_hash(str(a), size) != hashing.partial_hash(str(b), size)
    assert hashing.partial_hash(str(a), size) == hashing.partial_hash(str(c), size)


def test_partial_hash_misses_middle_but_full_hash_does_not(tmp_path: Path) -> None:
    size = 1024 * 1024
    data = bytearray(b"\x05" * size)
    a = write(tmp_path / "a", bytes(data))
    data[size // 2] = 9
    b = write(tmp_path / "b", bytes(data))
    assert hashing.partial_hash(str(a), size) == hashing.partial_hash(str(b), size)
    assert hashing.full_hash(str(a)) != hashing.full_hash(str(b))


def test_full_hash_limit_matches_prefix(tmp_path: Path) -> None:
    a = write(tmp_path / "a", b"abcdef" * 1000)
    b = write(tmp_path / "b", b"abcdef" * 500)
    assert hashing.full_hash(str(a), limit=3000) == hashing.full_hash(str(b))


@pytest.mark.parametrize(
    ("name", "key"),
    [
        ("IMG_1234.JPG", ("img_1234", ".jpg")),
        ("IMG_1234 (1).jpg", ("img_1234", ".jpg")),
        ("IMG_1234 - Copy.jpg", ("img_1234", ".jpg")),
        ("IMG_1234 - Copy (2).jpg", ("img_1234", ".jpg")),
        ("Copy of IMG_1234.jpg", ("img_1234", ".jpg")),
        ("report_copy.pdf", ("report", ".pdf")),
        ("report~2.pdf", ("report", ".pdf")),
        ("(1).txt", ("(1)", ".txt")),
    ],
)
def test_name_key(name: str, key: tuple[str, str]) -> None:
    assert variants.name_key(name) == key


def test_is_copy_name() -> None:
    assert variants.is_copy_name("a (1).jpg")
    assert not variants.is_copy_name("a.jpg")


def test_compare_detects_truncation(tmp_path: Path) -> None:
    data = os.urandom(300_000)
    a = write(tmp_path / "a", data[:100_000])
    b = write(tmp_path / "b", data)
    ev = variants.compare(str(a), 100_000, str(b), 300_000)
    assert ev is not None and ev.relation is variants.Relation.TRUNCATED


def test_compare_rejects_unrelated(tmp_path: Path) -> None:
    a = write(tmp_path / "a", os.urandom(100_000))
    b = write(tmp_path / "b", os.urandom(300_000))
    c = write(tmp_path / "c", os.urandom(100_000))
    assert variants.compare(str(a), 100_000, str(b), 300_000) is None
    assert variants.compare(str(a), 100_000, str(c), 100_000) is None


def test_compare_detects_zero_filled_blocks(tmp_path: Path) -> None:
    data = bytearray(os.urandom(400_000))
    a = write(tmp_path / "a", bytes(data))
    data[100_000:300_000] = b"\x00" * 200_000  # half the file: over the diff limit
    b = write(tmp_path / "b", bytes(data))
    ev = variants.compare(str(a), len(data), str(b), len(data))
    assert ev is not None and ev.relation is variants.Relation.DAMAGED_BLOCKS
    assert ev.zeroed_b == ev.diff_blocks > 0 and ev.zeroed_a == 0
