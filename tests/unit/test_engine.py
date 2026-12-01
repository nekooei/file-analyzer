from __future__ import annotations

import os
from pathlib import Path

import pytest

from file_analyzer.core.cancel import CancelledError, CancelToken
from file_analyzer.core.engine import Progress, ScanEngine, Stage, worker_count
from file_analyzer.core.models import GroupKind, GroupState, Role, Status
from file_analyzer.core.store.catalog import Catalog


def _group_with(result, name: str):
    for g in result.groups:
        if any(os.path.basename(m.entry.path) == name for m in g.members):
            return g
    raise AssertionError(f"no group contains {name}")


def _member(group, rel: str):
    rel = rel.replace("/", os.sep)
    return next(m for m in group.members if m.entry.path.endswith(rel))


def test_scan_finds_exact_and_variant_groups(corpus: Path) -> None:
    result = ScanEngine().scan(str(corpus))

    # The exact beach.jpg copies and the truncated "beach - Copy.jpg" form one variant group.
    beach = _group_with(result, "beach - Copy.jpg")
    assert beach.kind is GroupKind.VARIANT
    assert len(beach.members) == 4
    assert beach.state is GroupState.READY
    truncated = _member(beach, "Old/beach - Copy.jpg")
    assert truncated.status is Status.CORRUPT
    assert truncated.role is Role.REMOVE
    keeper = beach.keeper
    assert keeper is not None and keeper.status is Status.OK
    assert keeper.entry.path.endswith(
        os.path.join("Photos", "beach.jpg")
    ) or keeper.entry.path.endswith(os.path.join("Backup", "beach.jpg"))
    assert sum(m.role is Role.REMOVE for m in beach.members) == 3

    # Same-size PDFs where one has zero-filled regions: the damaged one is flagged.
    pdf = _group_with(result, "report.pdf")
    assert pdf.kind is GroupKind.VARIANT
    good = _member(pdf, "Docs/report.pdf")
    bad = _member(pdf, "USB/report.pdf")
    assert good.role is Role.KEEP and good.status is Status.OK
    assert bad.role is Role.REMOVE and bad.status is Status.CORRUPT

    # All-zero exact duplicates: corrupt, but merging identical bytes is lossless.
    zeros = _group_with(result, "zeros.bin")
    assert zeros.kind is GroupKind.EXACT
    assert all(m.status is Status.CORRUPT for m in zeros.members)
    assert zeros.state is GroupState.READY
    assert "corrupt" in zeros.note

    # Same name, unrelated content: never grouped.
    for g in result.groups:
        assert not any(m.entry.path.endswith("IMG_0001.jpg") for m in g.members)

    assert len(result.zero_length) == 2
    assert len(result.groups) == 3


def test_every_exact_group_is_byte_identical(corpus: Path) -> None:
    result = ScanEngine().scan(str(corpus))
    for g in result.groups:
        if g.kind is GroupKind.EXACT:
            contents = {Path(m.entry.path).read_bytes() for m in g.members}
            assert len(contents) == 1


def test_keeper_never_corrupt_when_healthy_copy_exists(corpus: Path) -> None:
    result = ScanEngine().scan(str(corpus))
    for g in result.groups:
        healthy = [m for m in g.members if m.status.rank >= Status.UNSUPPORTED.rank]
        if healthy and g.keeper is not None:
            assert g.keeper.status.rank >= Status.UNSUPPORTED.rank


def test_rescan_uses_cache(corpus: Path, tmp_path: Path) -> None:
    db = tmp_path / "catalog.db"
    with Catalog(db) as cat:
        first = ScanEngine(cat).scan(str(corpus))
    assert first.stats.hashed_full > 0
    assert first.stats.validated > 0

    with Catalog(db) as cat:
        second = ScanEngine(cat).scan(str(corpus))
    assert second.stats.hashed_partial == 0
    assert second.stats.hashed_full == 0
    assert second.stats.validated == 0
    assert second.stats.cache_hits > 0
    assert len(second.groups) == len(first.groups)


def test_rescan_rehashes_modified_file(corpus: Path, tmp_path: Path) -> None:
    db = tmp_path / "catalog.db"
    with Catalog(db) as cat:
        ScanEngine(cat).scan(str(corpus))
    target = corpus / "b" / "zeros.bin"
    target.write_bytes(b"\x01" * 5000)
    with Catalog(db) as cat:
        result = ScanEngine(cat).scan(str(corpus))
    assert result.stats.hashed_partial == 1
    assert not any(m.entry.path.endswith("zeros.bin") for g in result.groups for m in g.members)


def test_cancel_stops_scan(corpus: Path) -> None:
    token = CancelToken()
    token.cancel()
    with pytest.raises(CancelledError):
        ScanEngine().scan(str(corpus), cancel=token)


def test_cancel_during_progress(corpus: Path) -> None:
    token = CancelToken()

    def on_progress(p: Progress) -> None:
        token.cancel()

    with pytest.raises(CancelledError):
        ScanEngine().scan(str(corpus), cancel=token, progress=on_progress)


def test_worker_count_override() -> None:
    assert worker_count(0, background=True, cpu=8) == 1
    assert worker_count(4, background=True, cpu=8) == 1
    assert worker_count(3, background=False, cpu=8) == 3
    assert worker_count(0, background=False, cpu=8) == 8
    assert worker_count(0, background=False, cpu=32) == 8


def test_renamed_file_keeps_its_cached_hash(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "tree"
    root.mkdir()
    (root / "a.bin").write_bytes(b"a" * 8000)
    (root / "b.bin").write_bytes(b"a" * 8000)

    def ident(path: str, _stat: object) -> tuple[int, int]:
        name = os.path.basename(path)
        if name in {"a.bin", "a-moved.bin"}:
            return 11, 1001
        if name == "b.bin":
            return 11, 1002
        return 0, 0

    monkeypatch.setattr("file_analyzer.core.scanner.walk._cache_identity", ident)
    db = tmp_path / "catalog.db"
    with Catalog(db) as cat:
        first = ScanEngine(cat).scan(str(root))
    assert first.stats.hashed_full == 2
    assert first.stats.hashed_partial == 2

    (root / "a.bin").rename(root / "a-moved.bin")
    with Catalog(db) as cat:
        second = ScanEngine(cat).scan(str(root))
    assert second.stats.hashed_partial == 0
    assert second.stats.hashed_full == 0
    assert second.stats.cache_hits > 0


def test_resume_does_not_rehash_files_saved_before_cancel(corpus: Path, tmp_path: Path) -> None:
    db = tmp_path / "catalog.db"
    token = CancelToken()

    def on_progress(progress: Progress) -> None:
        if progress.stage == Stage.FULL and progress.done >= 1:
            token.cancel()

    with Catalog(db) as cat:
        with pytest.raises(CancelledError):
            ScanEngine(cat).scan(str(corpus), cancel=token, progress=on_progress)
        session = cat.resumable_session()
        assert session is not None and session.status == "cancelled"
        saved = cat.connection.execute(
            "SELECT COUNT(*) FROM file_cache WHERE full_hash IS NOT NULL"
        ).fetchone()
        assert saved is not None and int(saved[0]) >= 1
    with Catalog(db) as cat:
        second = ScanEngine(cat).scan(str(corpus))
        assert second.stats.cache_hits >= 1
        assert cat.resumable_session() is None


def test_hardlinks_are_not_duplicates(tmp_path: Path) -> None:
    a = tmp_path / "a.bin"
    a.write_bytes(b"x" * 10000)
    try:
        os.link(a, tmp_path / "b.bin")
    except OSError:
        pytest.skip("hardlinks not supported here")
    result = ScanEngine().scan(str(tmp_path))
    assert result.groups == []
    assert result.stats.hardlinks_skipped == 1
