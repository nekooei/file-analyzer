"""BLAKE3 helpers used before a destructive operation."""

from __future__ import annotations

import blake3

from file_analyzer.core.actions.errors import VerifyError
from file_analyzer.core.actions.fsutil import open_read


def normalize_hash(value: str | None) -> str | None:
    if value is None:
        return None
    text = value.strip().lower()
    return text or None


def hash_file(path: str) -> str:
    hasher = blake3.blake3()
    with open_read(path) as handle:
        while True:
            chunk = handle.read(1024 * 1024)
            if not chunk:
                break
            hasher.update(chunk)
    digest = hasher.hexdigest()
    if not isinstance(digest, str) or not digest:
        raise VerifyError(f"BLAKE3 digest missing for {path}")
    return digest


def hashes_equal(actual: str | None, expected: str | None) -> bool:
    left = normalize_hash(actual)
    right = normalize_hash(expected)
    return left is not None and left == right
