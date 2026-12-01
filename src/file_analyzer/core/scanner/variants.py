"""Find copies of the same file whose bytes differ because one is damaged.

Exact duplicates cannot tell us which copy is corrupt (they are identical).
A damaged copy shows up as a file with a near-identical name whose content is
a truncated prefix of a sibling, or the same size with some blocks zeroed or
changed. Grouping on name alone would merge unrelated files (every camera has
an IMG_0001.jpg), so a pair is only related when the bytes prove it.
"""

from __future__ import annotations

import enum
import os
import re
from dataclasses import dataclass

from ..cancel import CancelToken

HEAD_BYTES = 64 * 1024
BLOCK = 4096
_CHUNK = 1024 * 1024
MAX_DIFF_FRACTION = 0.25

_COPY_PATTERNS = [
    re.compile(r"^copy of\s+", re.I),
    re.compile(r"^copy \(\d+\) of\s+", re.I),
    re.compile(r"\s*-\s*copy(\s*\(\d+\))?$", re.I),
    re.compile(r"[\s_-]+copy(\s*\d+)?$", re.I),
    re.compile(r"\s*\(\d+\)$"),
    re.compile(r"\s*\[\d+\]$"),
    re.compile(r"~\d+$"),
    re.compile(r"\s*\(copy\)$", re.I),
]


def name_key(filename: str) -> tuple[str, str]:
    """Normalize ``IMG_1 (1).JPG`` / ``Copy of IMG_1.jpg`` to ``("img_1", ".jpg")``."""
    stem, ext = os.path.splitext(filename)
    key = stem.strip()
    changed = True
    while changed and key:
        changed = False
        for pat in _COPY_PATTERNS:
            new = pat.sub("", key)
            if new != key and new.strip():
                key = new.strip()
                changed = True
    return key.lower(), ext.lower()


def is_copy_name(filename: str) -> bool:
    stem = os.path.splitext(filename)[0].strip()
    return name_key(filename)[0] != stem.lower()


class Relation(enum.Enum):
    TRUNCATED = "truncated"  # smaller file is a byte prefix of the larger one
    DAMAGED_BLOCKS = "damaged_blocks"  # same size, a minority of blocks differ


@dataclass(slots=True)
class PairEvidence:
    relation: Relation
    detail: str
    diff_blocks: int = 0
    zeroed_a: int = 0
    zeroed_b: int = 0


def read_head(path: str) -> bytes:
    with open(path, "rb") as f:
        return f.read(HEAD_BYTES)


def compare(
    path_a: str,
    size_a: int,
    path_b: str,
    size_b: int,
    head_a: bytes | None = None,
    head_b: bytes | None = None,
    cancel: CancelToken | None = None,
) -> PairEvidence | None:
    """Return evidence that ``a`` and ``b`` are copies of one file, else None.

    Requires ``size_a <= size_b``.
    """
    if size_a == 0 or size_a > size_b:
        return None
    if size_a < size_b:
        head_a = head_a if head_a is not None else read_head(path_a)
        head_b = head_b if head_b is not None else read_head(path_b)
        if head_b[: len(head_a)] != head_a:
            return None
        if _is_prefix(path_a, size_a, path_b, cancel):
            pct = 100 * size_a // size_b
            return PairEvidence(
                Relation.TRUNCATED, f"is a truncated copy ({pct}% of {size_b:,} bytes)"
            )
        return None
    return _block_diff(path_a, path_b, size_a, cancel)


def _is_prefix(path_a: str, size_a: int, path_b: str, cancel: CancelToken | None) -> bool:
    with open(path_a, "rb", buffering=0) as fa, open(path_b, "rb", buffering=0) as fb:
        remaining = size_a
        while remaining > 0:
            if cancel is not None:
                cancel.raise_if_cancelled()
            n = min(_CHUNK, remaining)
            if fa.read(n) != fb.read(n):
                return False
            remaining -= n
    return True


def _zeroed_version_of(damaged: bytes, other: bytes) -> bool:
    """True if ``damaged`` equals ``other`` except for a zero run at its start or end.

    Zero-fill damage is a contiguous range that rarely lines up with our block
    size, so edge blocks are only partly zeroed.
    """
    tail = damaged.rstrip(b"\x00")
    if len(tail) < len(damaged) and other.startswith(tail):
        return True
    head = len(damaged) - len(damaged.lstrip(b"\x00"))
    return head > 0 and damaged[head:] == other[head:]


def _block_diff(
    path_a: str, path_b: str, size: int, cancel: CancelToken | None
) -> PairEvidence | None:
    blocks = (size + BLOCK - 1) // BLOCK
    max_diff = int(blocks * MAX_DIFF_FRACTION)
    diff = same_nonzero = zero_a = zero_b = 0
    with open(path_a, "rb", buffering=0) as fa, open(path_b, "rb", buffering=0) as fb:
        while True:
            if cancel is not None:
                cancel.raise_if_cancelled()
            ca = fa.read(_CHUNK)
            cb = fb.read(_CHUNK)
            if not ca:
                break
            for off in range(0, len(ca), BLOCK):
                ba = ca[off : off + BLOCK]
                bb = cb[off : off + BLOCK]
                if ba == bb:
                    if ba.count(0) != len(ba):
                        same_nonzero += 1
                    continue
                diff += 1
                if _zeroed_version_of(ba, bb):
                    zero_a += 1
                elif _zeroed_version_of(bb, ba):
                    zero_b += 1
            # Early exit once the pair can no longer qualify by either rule.
            if diff > max_diff and zero_a < diff and zero_b < diff:
                return None
    if same_nonzero == 0 or diff == 0:
        return None
    if diff <= max_diff or zero_a == diff or zero_b == diff:
        return PairEvidence(
            Relation.DAMAGED_BLOCKS,
            f"{diff} of {blocks} blocks differ",
            diff_blocks=diff,
            zeroed_a=zero_a,
            zeroed_b=zero_b,
        )
    return None
