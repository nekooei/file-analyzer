"""Normalized copy-names, variant clusters, truncation, and zero-fill.

``name_key`` is the casefolded stem with Explorer/Windows copy markers removed
and the extension kept separate. Variant groups are files that are not
byte-identical: same ``(name_key, ext)`` within a size tolerance, or the same
size with different full hashes. Prefix checks run only inside a name cluster.
"""

from __future__ import annotations

import os
import re
from collections import defaultdict
from collections.abc import Callable, Sequence
from dataclasses import dataclass

from file_analyzer.core.platform.win.fileid import extended_path
from file_analyzer.core.store.db import FileRow

# Bounded so a pathological name cannot loop. Each successful strip shortens the stem.
_MAX_STRIPS = 16
_PREFIX = re.compile(r"^copy\s+of\s+")
_SUFFIX = re.compile(
    r"(?:"
    r"\s+-\s*copy(?:\s*\(\s*\d+\s*\)|\s+\d+)?"
    r"|\s*\(\s*\d+\s*\)"
    r"|[_\s]+copy(?:\s*\(\s*\d+\s*\)|\(\s*\d+\s*\)|\s+\d+)?"
    r"|~\d{1,3}"
    r")$"
)


@dataclass(frozen=True)
class VariantCluster:
    key: str
    reason: str
    members: tuple[FileRow, ...]


@dataclass(frozen=True)
class ZeroRunReport:
    size: int
    whole_file: bool
    zero_block_count: int
    longest_run_bytes: int


def normalize_filename(filename: str) -> tuple[str, str]:
    """Return ``(name_key, extension)``. Extension includes the dot and is casefolded."""
    base = os.path.basename(filename.replace("\\", "/"))
    stem, ext = os.path.splitext(base)
    stem = stem.casefold()
    ext = ext.casefold()
    # Keep a whitespace-only stem. Stripping it would rebuild a leading-dot
    # name (".txt"), which splitext treats as a different file.
    stripped = stem.strip()
    if stripped:
        stem = stripped
    for _ in range(_MAX_STRIPS):
        updated = _strip_once(stem)
        if updated is None:
            break
        stem = updated
    return stem, ext


def name_key(filename: str) -> str:
    return normalize_filename(filename)[0]


def _strip_once(stem: str) -> str | None:
    prefixed = _PREFIX.sub("", stem, count=1).strip()
    if prefixed != stem and prefixed:
        return prefixed
    match = _SUFFIX.search(stem)
    if match is not None and match.start() > 0:
        candidate = stem[: match.start()].rstrip()
        if candidate and candidate != stem:
            return candidate
    return None


def within_size_tolerance(size: int, reference: int, tolerance: float) -> bool:
    """True when ``size`` is within ``tolerance`` of ``reference`` (0..1 of the larger)."""
    if size < 0 or reference < 0:
        return False
    larger = max(size, reference)
    smaller = min(size, reference)
    if larger == 0:
        return True
    return (larger - smaller) / larger <= tolerance


def cluster_name_variants(files: Sequence[FileRow], *, tolerance: float) -> list[VariantCluster]:
    """Same normalized name, more than one distinct content, sizes within tolerance.

    Tolerance is relative to the largest file in the name group. ``1.0`` keeps
    every non-empty size, which is what lets a short truncated copy stay grouped
    with the original. Files with no hash yet count as their own content so the
    caller can hash them and cluster again.
    """
    if not 0.0 <= tolerance <= 1.0:
        raise ValueError("tolerance must be between 0 and 1")
    buckets: dict[tuple[str, str], list[FileRow]] = defaultdict(list)
    for item in files:
        if item.size <= 0:
            continue
        buckets[(item.name_key, item.ext)].append(item)
    clusters: list[VariantCluster] = []
    for (key, ext), members in buckets.items():
        largest = max(member.size for member in members)
        kept = [
            member for member in members if within_size_tolerance(member.size, largest, tolerance)
        ]
        if len(kept) < 2:
            continue
        contents: set[bytes | int] = set()
        for member in kept:
            if member.full_hash is None:
                contents.add(member.id)
            else:
                contents.add(member.full_hash)
        if len(contents) < 2:
            continue
        ordered = tuple(sorted(kept, key=lambda member: member.id))
        ids = [member.id for member in ordered]
        clusters.append(
            VariantCluster(
                key=f"name:{key}{ext}:{min(ids)}-{max(ids)}",
                reason="name",
                members=ordered,
            )
        )
    clusters.sort(key=lambda cluster: cluster.key)
    return clusters


def content_token(row: FileRow) -> bytes | None:
    """Identity for 'different bytes'. Full BLAKE3 wins; otherwise the partial hash."""
    if row.full_hash is not None:
        return b"\x01" + row.full_hash
    if row.partial_hash is not None:
        return b"\x00" + row.partial_hash
    return None


def cluster_size_variants(files: Sequence[FileRow]) -> list[VariantCluster]:
    """Same size, at least two distinct contents and two physical files.

    Content is the full hash when we have it. A distinct partial hash is enough
    to know the bytes differ: the full hash is only computed when partials collide.
    """
    by_size: dict[int, list[FileRow]] = defaultdict(list)
    for item in files:
        if item.size > 0 and content_token(item) is not None:
            by_size[item.size].append(item)
    clusters: list[VariantCluster] = []
    for size, members in by_size.items():
        tokens: set[bytes] = set()
        for member in members:
            token = content_token(member)
            if token is not None:
                tokens.add(token)
        refs = {(member.volume_id, member.file_ref) for member in members}
        if len(tokens) < 2 or len(refs) < 2:
            continue
        ordered = tuple(sorted(members, key=lambda member: member.id))
        clusters.append(VariantCluster(key=f"size:{size}", reason="same-size", members=ordered))
    clusters.sort(key=lambda cluster: cluster.key)
    return clusters


def find_truncated_ids(
    members: Sequence[FileRow],
    *,
    prefix_digest: Callable[[str, int], bytes],
) -> set[int]:
    """Ids whose bytes are a strict prefix of a longer member.

    Compared only within ``members``. Groups larger than 24 are checked against
    the single largest file so a wide bucket cannot become quadratic disk I/O.
    """
    usable = [member for member in members if member.size > 0 and member.full_hash is not None]
    if len(usable) < 2:
        return set()
    ordered = sorted(usable, key=lambda member: member.size)
    targets = ordered
    if len(ordered) > 24:
        targets = [ordered[-1]]
    truncated: set[int] = set()
    for shorter in ordered:
        short_hash = shorter.full_hash
        if short_hash is None:
            continue
        for longer in targets:
            if longer.size <= shorter.size or longer.id == shorter.id:
                continue
            if longer.read_error or shorter.read_error:
                continue
            try:
                digest = prefix_digest(longer.path, shorter.size)
            except OSError:
                continue
            if digest == short_hash:
                truncated.add(shorter.id)
                break
    return truncated


def zero_runs_in_buffer(data: bytes, *, block_size: int = 4096) -> ZeroRunReport:
    """Aligned all-zero blocks of ``block_size`` (default 4 KiB) and whole-file zero."""
    view = memoryview(data)

    def read(size: int) -> bytes:
        nonlocal view
        chunk = view[:size]
        view = view[size:]
        return bytes(chunk)

    return _scan_reads(read, block_size=block_size)


def scan_zero_runs(path: str, *, block_size: int = 4096) -> ZeroRunReport:
    if block_size < 1:
        raise ValueError("block_size must be >= 1")
    with open(extended_path(path), "rb", buffering=block_size * 4) as handle:
        return _scan_reads(handle.read, block_size=block_size)


def _scan_reads(read: Callable[[int], bytes], *, block_size: int) -> ZeroRunReport:
    if block_size < 1:
        raise ValueError("block_size must be >= 1")
    zero_block = b"\x00" * block_size
    size = 0
    whole = True
    zero_blocks = 0
    current = 0
    longest = 0
    while True:
        chunk = read(block_size)
        if not chunk:
            break
        size += len(chunk)
        if chunk == zero_block[: len(chunk)]:
            if len(chunk) == block_size:
                zero_blocks += 1
                current += block_size
                if current > longest:
                    longest = current
            continue
        whole = False
        current = 0
    if size == 0:
        whole = True
    return ZeroRunReport(
        size=size,
        whole_file=whole,
        zero_block_count=zero_blocks,
        longest_run_bytes=longest,
    )
