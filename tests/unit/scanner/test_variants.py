from __future__ import annotations

from pathlib import Path

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st

from file_analyzer.core.scanner.hashing import full_hash, prefix_hash
from file_analyzer.core.scanner.variants import (
    cluster_name_variants,
    cluster_size_variants,
    find_truncated_ids,
    name_key,
    normalize_filename,
    scan_zero_runs,
    within_size_tolerance,
    zero_runs_in_buffer,
)
from file_analyzer.core.store.db import FileRow


@pytest.mark.parametrize(
    ("filename", "key", "ext"),
    [
        ("IMG_1234.JPG", "img_1234", ".jpg"),
        ("IMG_1234 (1).jpg", "img_1234", ".jpg"),
        ("IMG_1234 (2).jpg", "img_1234", ".jpg"),
        ("IMG_1234 - Copy.jpg", "img_1234", ".jpg"),
        ("IMG_1234 - Copy (2).jpg", "img_1234", ".jpg"),
        ("IMG_1234 - copy 2.jpg", "img_1234", ".jpg"),
        ("IMG_1234_copy.jpg", "img_1234", ".jpg"),
        ("IMG_1234_copy(3).jpg", "img_1234", ".jpg"),
        ("Copy of IMG_1234.jpg", "img_1234", ".jpg"),
        ("copy of copy of IMG_1234 (1) - Copy.jpg", "img_1234", ".jpg"),
        ("report~1.txt", "report", ".txt"),
        ("report~12.txt", "report", ".txt"),
        ("report~123.txt", "report", ".txt"),
        ("report~1234.txt", "report~1234", ".txt"),
        ("copyright.txt", "copyright", ".txt"),
        ("filecopy.txt", "filecopy", ".txt"),
        ("گزارش (1).docx", "گزارش", ".docx"),
        ("Copy of گزارش.jpg", "گزارش", ".jpg"),
        (".gitignore", ".gitignore", ""),
        ("archive.tar.gz", "archive.tar", ".gz"),
        ("archive.tar (1).gz", "archive.tar", ".gz"),
        ("noext", "noext", ""),
        ("NoExt (1)", "noext", ""),
        ("dir/IMG_1234 - Copy (2).PNG", "img_1234", ".png"),
    ],
)
def test_normalize_table(filename: str, key: str, ext: str) -> None:
    assert normalize_filename(filename) == (key, ext)
    assert name_key(filename) == key


@settings(max_examples=80)
@given(
    st.text(
        alphabet=st.characters(blacklist_categories=["Cs"], blacklist_characters="\x00/\\"),
        min_size=0,
        max_size=40,
    )
)
def test_name_key_is_idempotent(text: str) -> None:
    once = normalize_filename(f"{text}.txt")
    assert normalize_filename(once[0] + once[1]) == once


@given(st.from_regex(r"[A-Za-z][A-Za-z0-9]{0,12}", fullmatch=True))
def test_copy_markers_do_not_change_key(stem: str) -> None:
    original = f"{stem}.dat"
    marked = [
        f"{stem} (1).dat",
        f"{stem} - Copy.dat",
        f"{stem} - Copy (2).dat",
        f"{stem}_copy.dat",
        f"Copy of {stem}.dat",
        f"{stem}~1.dat",
    ]
    assert all(name_key(name) == name_key(original) for name in marked)


def _row(
    file_id: int,
    *,
    name_key_value: str = "a",
    ext: str = ".bin",
    size: int = 10,
    full: bytes | None = None,
    partial: bytes | None = None,
    file_ref: int | None = None,
) -> FileRow:
    return FileRow(
        id=file_id,
        volume_id=1,
        file_ref=file_id if file_ref is None else file_ref,
        path=f"/p/{file_id}",
        name=f"{name_key_value}{ext}",
        name_key=name_key_value,
        ext=ext,
        size=size,
        mtime_ns=1,
        attrs=0,
        stage=1,
        partial_hash=partial,
        full_hash=full,
    )


def test_name_clusters_respect_tolerance_and_identical_hashes() -> None:
    same = b"h" * 32
    rows = [
        _row(1, size=100, full=same),
        _row(2, size=100, full=same),
        _row(3, size=40, full=b"o" * 32),
    ]
    assert cluster_name_variants(rows, tolerance=0.0) == []
    wide = cluster_name_variants(rows, tolerance=1.0)
    assert len(wide) == 1
    assert {member.id for member in wide[0].members} == {1, 2, 3}
    assert within_size_tolerance(40, 100, 0.5) is False
    assert within_size_tolerance(40, 100, 0.6) is True


def test_size_clusters_use_partial_when_full_is_absent() -> None:
    rows = [
        _row(1, size=8, partial=b"aa"),
        _row(2, size=8, partial=b"bb"),
        _row(3, size=8, full=b"c" * 32, file_ref=3),
        _row(4, size=9, partial=b"aa"),
    ]
    clusters = cluster_size_variants(rows)
    assert [cluster.key for cluster in clusters] == ["size:8"]
    assert {member.id for member in clusters[0].members} == {1, 2, 3}


def test_truncated_prefix_and_zero_runs(tmp_path: Path) -> None:
    payload = b"abcdefghijklmnopqrstuvwxyz" * 80
    short = tmp_path / "short.bin"
    long = tmp_path / "long.bin"
    short.write_bytes(payload[:50])
    long.write_bytes(payload)
    short_hash = full_hash(str(short))[0]
    long_hash = full_hash(str(long))[0]
    rows = [
        _row(1, size=50, full=short_hash),
        _row(2, size=len(payload), full=long_hash),
    ]
    rows[0] = FileRow(**{**rows[0].__dict__, "path": str(short)})
    rows[1] = FileRow(**{**rows[1].__dict__, "path": str(long)})
    found = find_truncated_ids(rows, prefix_digest=lambda path, n: prefix_hash(path, n)[0])
    assert found == {1}
    mutated = bytearray(payload[:50])
    mutated[0] ^= 0xFF
    short.write_bytes(bytes(mutated))
    rows[0] = FileRow(**{**rows[0].__dict__, "full_hash": full_hash(str(short))[0]})
    assert find_truncated_ids(rows, prefix_digest=lambda path, n: prefix_hash(path, n)[0]) == set()

    zeros = b"\x00" * 4096 + b"\x00" * 4096
    report = zero_runs_in_buffer(zeros)
    assert report.whole_file is True
    assert report.zero_block_count == 2
    assert report.longest_run_bytes == 8192
    mixed = b"\x01" * 4096 + b"\x00" * 8192 + b"\x02"
    mixed_report = zero_runs_in_buffer(mixed)
    assert mixed_report.whole_file is False
    assert mixed_report.zero_block_count == 2
    assert mixed_report.longest_run_bytes == 8192
    tiny = zero_runs_in_buffer(b"\x00" * 100)
    assert tiny.whole_file is True
    assert tiny.zero_block_count == 0
    path = tmp_path / "z.bin"
    path.write_bytes(b"\x00" * 5000)
    scanned = scan_zero_runs(str(path))
    assert scanned.whole_file is True
    assert scanned.zero_block_count == 1
