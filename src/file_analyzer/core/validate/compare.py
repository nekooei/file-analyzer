"""Relative evidence between copies in a variant group."""

from __future__ import annotations

import hashlib
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path

from file_analyzer.core.validate.base import Status
from file_analyzer.core.validate.images import image_damage

_DEFAULT_BLOCK = 64 * 1024


@dataclass(frozen=True, slots=True)
class RelativeEvidence:
    """How one copy compares with the others in its group."""

    path: str
    truncated_of: str | None = None
    garbage_appended: bool = False
    zero_or_pattern_chunks: tuple[int, ...] = ()
    minority_chunks: tuple[int, ...] = ()
    image_decode_failed: bool = False
    image_band_damage: bool = False
    majority_agree: bool = False
    evidence: tuple[str, ...] = ()


@dataclass
class _FileChunks:
    path: str
    size: int
    chunks: list[tuple[str, bool]] = field(default_factory=list)


def compare_copies(
    paths: Sequence[Path | str],
    *,
    prefix_hashes: Mapping[str, Mapping[int, str]] | None = None,
    block_size: int = _DEFAULT_BLOCK,
    statuses: Mapping[str, Status] | None = None,
) -> list[RelativeEvidence]:
    """Compare copies and return one finding per input path.

    ``prefix_hashes`` maps a path string to ``{byte_length: sha256 hex}`` of
    that prefix. When both sides of a pair supply the length, those digests
    are used instead of reading the prefix again. Block diffs still read the
    files. Chunks are ``block_size`` bytes (default 64 KiB).
    """
    if block_size <= 0:
        raise ValueError("block_size must be positive")
    files = [_load(Path(path), block_size) for path in paths]
    truncated: dict[str, str] = {}
    garbage: set[str] = set()
    pattern_chunks: dict[str, set[int]] = {item.path: set() for item in files}
    minority: dict[str, set[int]] = {item.path: set() for item in files}

    for left, right in _pairs(files):
        _prefix_pair(left, right, prefix_hashes or {}, statuses or {}, truncated, garbage)
        _block_pair(left, right, block_size, pattern_chunks)

    voted = False
    if len(files) >= 3:
        voted = _majority(files, minority)

    images = {item.path: image_damage(Path(item.path)) for item in files}
    findings: list[RelativeEvidence] = []
    for item in files:
        decode_failed, band = images[item.path]
        evidence: list[str] = []
        trunc_of = truncated.get(item.path)
        if trunc_of:
            evidence.append(f"truncated prefix of {trunc_of}")
        if item.path in garbage:
            evidence.append("trailing bytes after a valid shorter copy")
        if pattern_chunks[item.path]:
            evidence.append(
                "differs in "
                f"{len(pattern_chunks[item.path])} chunk(s) that are zero-filled or repetitive"
            )
        if minority[item.path]:
            evidence.append(f"disagrees with the majority in {len(minority[item.path])} chunk(s)")
        if decode_failed:
            evidence.append("image decode failed while another copy was compared")
        if band:
            evidence.append("image has a uniform gray or black band along the bottom")
        agree = voted and not minority[item.path] and trunc_of is None
        findings.append(
            RelativeEvidence(
                path=item.path,
                truncated_of=trunc_of,
                garbage_appended=item.path in garbage,
                zero_or_pattern_chunks=tuple(sorted(pattern_chunks[item.path])),
                minority_chunks=tuple(sorted(minority[item.path])),
                image_decode_failed=decode_failed,
                image_band_damage=band,
                majority_agree=agree,
                evidence=tuple(evidence),
            )
        )
    return findings


def _load(path: Path, block_size: int) -> _FileChunks:
    chunks: list[tuple[str, bool]] = []
    size = 0
    try:
        with path.open("rb") as handle:
            while True:
                block = handle.read(block_size)
                if not block:
                    break
                size += len(block)
                digest = hashlib.sha256(block).hexdigest()
                chunks.append((digest, _repetitive(block)))
    except OSError:
        return _FileChunks(str(path), size, chunks)
    return _FileChunks(str(path), size, chunks)


def _pairs(files: list[_FileChunks]) -> list[tuple[_FileChunks, _FileChunks]]:
    found: list[tuple[_FileChunks, _FileChunks]] = []
    for index, left in enumerate(files):
        for right in files[index + 1 :]:
            found.append((left, right))
    return found


def _prefix_pair(
    left: _FileChunks,
    right: _FileChunks,
    prefix_hashes: Mapping[str, Mapping[int, str]],
    statuses: Mapping[str, Status],
    truncated: dict[str, str],
    garbage: set[str],
) -> None:
    if left.size == right.size or left.size == 0 or right.size == 0:
        return
    shorter, longer = (left, right) if left.size < right.size else (right, left)
    if not _is_prefix(shorter, longer, prefix_hashes):
        return
    short_status = statuses.get(shorter.path)
    long_status = statuses.get(longer.path)
    if short_status is Status.OK and long_status in {Status.CORRUPT, Status.SUSPECT}:
        garbage.add(longer.path)
        return
    previous = truncated.get(shorter.path)
    if previous is None or _size_of(previous, longer, shorter) < longer.size:
        truncated[shorter.path] = longer.path


def _size_of(path: str, candidate: _FileChunks, other: _FileChunks) -> int:
    if candidate.path == path:
        return candidate.size
    return other.size


def _is_prefix(
    shorter: _FileChunks,
    longer: _FileChunks,
    prefix_hashes: Mapping[str, Mapping[int, str]],
) -> bool:
    length = shorter.size
    return _prefix_digest(shorter.path, length, prefix_hashes) == _prefix_digest(
        longer.path, length, prefix_hashes
    )


def _prefix_digest(path: str, length: int, prefix_hashes: Mapping[str, Mapping[int, str]]) -> str:
    supplied = prefix_hashes.get(path)
    if supplied is not None and length in supplied:
        return supplied[length].lower()
    digest = hashlib.sha256()
    remaining = length
    with Path(path).open("rb") as handle:
        while remaining > 0:
            chunk = handle.read(min(remaining, 1 << 20))
            if not chunk:
                break
            digest.update(chunk)
            remaining -= len(chunk)
    return digest.hexdigest()


def _block_pair(
    left: _FileChunks,
    right: _FileChunks,
    block_size: int,
    pattern_chunks: dict[str, set[int]],
) -> None:
    if left.size == right.size:
        count = min(len(left.chunks), len(right.chunks))
    else:
        overlap = min(left.size, right.size)
        count = overlap // block_size
    differing = [index for index in range(count) if left.chunks[index][0] != right.chunks[index][0]]
    if not differing or not _localized(len(differing), count):
        return
    left_bad = all(left.chunks[index][1] for index in differing)
    right_bad = all(right.chunks[index][1] for index in differing)
    if left_bad and not right_bad:
        pattern_chunks[left.path].update(differing)
    elif right_bad and not left_bad:
        pattern_chunks[right.path].update(differing)


def _localized(diff_count: int, total: int) -> bool:
    if total <= 0 or diff_count <= 0:
        return False
    return diff_count <= max(2, total // 4)


def _majority(files: list[_FileChunks], minority: dict[str, set[int]]) -> bool:
    width = max(len(item.chunks) for item in files)
    voted = False
    for index in range(width):
        groups: dict[str, list[_FileChunks]] = {}
        for item in files:
            if index >= len(item.chunks):
                continue
            groups.setdefault(item.chunks[index][0], []).append(item)
        if len(groups) < 2:
            continue
        ranked = sorted(groups.values(), key=len, reverse=True)
        if len(ranked[0]) < 2 or len(ranked[0]) <= len(ranked[1]):
            continue
        voted = True
        winners = {item.path for item in ranked[0]}
        for group in ranked[1:]:
            for item in group:
                if item.path not in winners:
                    minority[item.path].add(index)
    return voted


def _repetitive(block: bytes) -> bool:
    if not block:
        return False
    for size in (1, 2, 4):
        pattern = block[:size]
        if block == (pattern * (len(block) // size + 1))[: len(block)]:
            return True
    return False
