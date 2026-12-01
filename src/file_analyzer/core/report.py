"""CSV and HTML renderers for a finished scan. No Qt imports."""

from __future__ import annotations

import csv
import html
import io
from collections.abc import Sequence

from .models import ScanResult, Status

_DUP_HEADER = (
    "kind",
    "reclaimable bytes",
    "keeper path",
    "member path",
    "status",
    "role",
)
_CORRUPT_HEADER = ("path", "status", "validator", "evidence")
_CORRUPT_STATUSES = frozenset({Status.SUSPECT, Status.CORRUPT, Status.ERROR})


def duplicates_csv(result: ScanResult) -> str:
    """One row per group member."""
    buffer = io.StringIO()
    writer = csv.writer(buffer, lineterminator="\n")
    writer.writerow(_DUP_HEADER)
    for group in result.groups:
        keeper = group.keeper.entry.path if group.keeper is not None else ""
        reclaimable = str(group.reclaimable)
        for member in group.members:
            writer.writerow(
                (
                    group.kind.value,
                    reclaimable,
                    keeper,
                    member.entry.path,
                    member.status.value,
                    member.role.value,
                )
            )
    return buffer.getvalue()


def corruption_csv(result: ScanResult) -> str:
    """Suspect, corrupt, and error copies."""
    buffer = io.StringIO()
    writer = csv.writer(buffer, lineterminator="\n")
    writer.writerow(_CORRUPT_HEADER)
    for path, status, validator, evidence in corruption_rows(result):
        writer.writerow((path, status, validator, evidence))
    return buffer.getvalue()


def corruption_rows(result: ScanResult) -> list[tuple[str, str, str, str]]:
    rows: list[tuple[str, str, str, str]] = []
    seen: set[str] = set()
    for group in result.groups:
        for member in group.members:
            if member.status not in _CORRUPT_STATUSES or member.entry.path in seen:
                continue
            seen.add(member.entry.path)
            validation = member.validation
            validator = validation.validator if validation is not None else ""
            if validation is None:
                evidence = ""
            elif validation.evidence:
                evidence = "; ".join(validation.evidence)
            else:
                evidence = validation.detail
            rows.append((member.entry.path, member.status.value, validator, evidence))
    rows.sort(key=lambda row: row[0].lower())
    return rows


def html_report(result: ScanResult) -> str:
    """Summary counts plus the duplicate and corruption tables."""
    files = result.stats.files_seen
    groups = len(result.groups)
    reclaimable = sum(group.reclaimable for group in result.groups)
    corrupt = sum(
        1
        for group in result.groups
        for member in group.members
        if member.status is Status.CORRUPT
    )
    parts = [
        "<!DOCTYPE html>",
        '<html lang="en">',
        "<head>",
        '<meta charset="utf-8">',
        "<title>File Analyzer report</title>",
        "<style>",
        "body{font-family:sans-serif;margin:2rem;}",
        "table{border-collapse:collapse;width:100%;margin:1rem 0 2rem;}",
        "th,td{border:1px solid #ccc;padding:0.35rem 0.5rem;text-align:left;vertical-align:top;}",
        "th{background:#f3f3f3;}",
        "</style>",
        "</head>",
        "<body>",
        "<h1>File Analyzer report</h1>",
        f"<p>Root: {_esc(result.root)}</p>",
        "<ul>",
        f"<li>Files: {files:,}</li>",
        f"<li>Groups: {groups:,}</li>",
        f"<li>Reclaimable bytes: {reclaimable:,}</li>",
        f"<li>Corrupt files: {corrupt:,}</li>",
        "</ul>",
        "<h2>Duplicate groups</h2>",
        _table(_DUP_HEADER, _duplicate_cells(result)),
        "<h2>Corruption</h2>",
        _table(_CORRUPT_HEADER, corruption_rows(result)),
        "</body>",
        "</html>",
        "",
    ]
    return "\n".join(parts)


def _duplicate_cells(result: ScanResult) -> list[tuple[str, ...]]:
    rows: list[tuple[str, ...]] = []
    for group in result.groups:
        keeper = group.keeper.entry.path if group.keeper is not None else ""
        reclaimable = str(group.reclaimable)
        for member in group.members:
            rows.append(
                (
                    group.kind.value,
                    reclaimable,
                    keeper,
                    member.entry.path,
                    member.status.value,
                    member.role.value,
                )
            )
    return rows


def _table(header: tuple[str, ...], rows: Sequence[tuple[str, ...]]) -> str:
    head = "".join(f"<th>{_esc(cell)}</th>" for cell in header)
    body = []
    for row in rows:
        cells = "".join(f"<td>{_esc(cell)}</td>" for cell in row)
        body.append(f"<tr>{cells}</tr>")
    return f"<table><thead><tr>{head}</tr></thead><tbody>{''.join(body)}</tbody></table>"


def _esc(value: object) -> str:
    return html.escape(str(value), quote=True)
