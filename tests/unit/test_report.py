from __future__ import annotations

from file_analyzer.core.models import (
    DuplicateGroup,
    FileEntry,
    GroupKind,
    GroupMember,
    GroupState,
    Role,
    ScanResult,
    ScanStats,
    Status,
    ValidationResult,
)
from file_analyzer.core.report import corruption_csv, duplicates_csv, html_report


def _result() -> ScanResult:
    keeper = GroupMember(
        FileEntry("/photos/a.jpg", 100, 1),
        ValidationResult(Status.OK, "image", "fine", evidence=("decoded",)),
        role=Role.KEEP,
    )
    damaged = GroupMember(
        FileEntry("/downloads/a (1).jpg", 80, 2),
        ValidationResult(
            Status.CORRUPT,
            "image",
            "truncated",
            evidence=("missing EOI",),
        ),
        role=Role.REMOVE,
    )
    exact = DuplicateGroup(GroupKind.EXACT, "hash", [keeper, damaged], state=GroupState.READY)
    return ScanResult(
        root="/photos",
        groups=[exact],
        stats=ScanStats(files_seen=4),
    )


def test_duplicate_and_corruption_csv() -> None:
    result = _result()
    duplicates = duplicates_csv(result)
    assert duplicates.splitlines()[0] == (
        "kind,reclaimable bytes,keeper path,member path,status,role"
    )
    assert "exact,80,/photos/a.jpg,/downloads/a (1).jpg,corrupt,remove" in duplicates
    assert "exact,80,/photos/a.jpg,/photos/a.jpg,ok,keep" in duplicates

    corruption = corruption_csv(result)
    assert corruption.splitlines() == [
        "path,status,validator,evidence",
        "/downloads/a (1).jpg,corrupt,image,missing EOI",
    ]


def test_html_report_summarizes_and_lists_both_tables() -> None:
    text = html_report(_result())
    assert "Files: 4" in text
    assert "Groups: 1" in text
    assert "Reclaimable bytes: 80" in text
    assert "Corrupt files: 1" in text
    assert "/photos/a.jpg" in text
    assert "missing EOI" in text
    assert "<script" not in text
    assert "a (1).jpg" in text
