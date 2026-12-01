"""Keeper preferences: folder order, protected paths, and name patterns."""

from __future__ import annotations

import fnmatch
import re
from dataclasses import dataclass
from pathlib import PurePath

_COPY_RE = re.compile(
    r"(?:\(\s*\d+\s*\))|(?:^copy\s+of\s+)|(?:(?:^|[\s_\-])copy(?:$|[\s_\-.]))",
    re.IGNORECASE,
)


@dataclass(frozen=True, slots=True)
class KeeperRules:
    """How to break ties once validation has ranked the copies.

    ``preferred_folders`` is most-preferred first. Each entry is a path prefix
    or a glob (``*`` / ``?``). ``protected_folders`` get a strong keep bonus
    when the copy is otherwise healthy. ``margin`` is the score gap below
    which a group needs review.
    """

    preferred_folders: tuple[str, ...] = ()
    protected_folders: tuple[str, ...] = ()
    # Same effect as ``protected_folders``: those copies are never recycled.
    never_remove_from: tuple[str, ...] = ()
    margin: int = 25
    prefer_older: bool = True
    prefer_shallower: bool = True


def normalize_path(path: str) -> str:
    """Compare paths independent of slash direction and drive-letter case."""
    return path.replace("\\", "/").lower()


def folder_rank(path: str, patterns: tuple[str, ...]) -> int | None:
    """Index of the first matching pattern, or None."""
    norm = normalize_path(path)
    for index, pattern in enumerate(patterns):
        if _matches(norm, pattern):
            return index
    return None


def name_points(path: str) -> int:
    """Score the file name. `` (1)`` and ``Copy`` names score lower."""
    name = PurePath(normalize_path(path)).name
    points = 40
    if _COPY_RE.search(name):
        points -= 30
    return max(0, points)


def copy_like_name(path: str) -> bool:
    """True when the file name looks like a duplicate made by a copy."""
    return name_points(path) < 40


def depth_points(path: str) -> int:
    """Shallower paths score a little higher."""
    parts = [part for part in normalize_path(path).split("/") if part and part != "."]
    return max(0, 16 - len(parts))


def _matches(norm_path: str, pattern: str) -> bool:
    pat = pattern.replace("\\", "/").lower().rstrip("/")
    if not pat:
        return False
    if any(char in pat for char in "*?["):
        return fnmatch.fnmatch(norm_path, pat) or fnmatch.fnmatch(norm_path, pat + "/*")
    return norm_path == pat or norm_path.startswith(pat + "/")
