from __future__ import annotations

import blake3
import xxhash

from ..cancel import CancelToken

PARTIAL_BLOCK = 64 * 1024
LARGE_FILE = 1024 * 1024 * 1024
FULL_CHUNK = 1024 * 1024


def partial_hash(path: str, size: int) -> str:
    """xxHash3-64 over the head and tail (plus middle for >1 GiB files).

    Only used to split size-collision candidates cheaply; never used on its
    own to decide two files are identical.
    """
    h = xxhash.xxh3_64()
    h.update(size.to_bytes(8, "little"))
    with open(path, "rb", buffering=0) as f:
        if size <= 3 * PARTIAL_BLOCK:
            h.update(f.read())
            return h.hexdigest()
        h.update(f.read(PARTIAL_BLOCK))
        if size > LARGE_FILE:
            f.seek(size // 2)
            h.update(f.read(PARTIAL_BLOCK))
        f.seek(size - PARTIAL_BLOCK)
        h.update(f.read(PARTIAL_BLOCK))
    return h.hexdigest()


def full_hash(path: str, cancel: CancelToken | None = None, limit: int | None = None) -> str:
    """BLAKE3-256 of the file contents (or of the first ``limit`` bytes)."""
    h = blake3.blake3()
    remaining = limit
    with open(path, "rb", buffering=0) as f:
        while True:
            if cancel is not None:
                cancel.raise_if_cancelled()
            n = FULL_CHUNK if remaining is None else min(FULL_CHUNK, remaining)
            if n == 0:
                break
            chunk = f.read(n)
            if not chunk:
                break
            h.update(chunk)
            if remaining is not None:
                remaining -= len(chunk)
    return h.hexdigest()
