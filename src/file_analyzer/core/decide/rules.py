"""Keeper preferences: folder order, protected paths, and name patterns."""

from __future__ import annotations

import enum
import fnmatch
import json
import re
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import PurePath

_COPY_RE = re.compile(
    r"(?:\(\s*\d+\s*\))|(?:^copy\s+of\s+)|(?:(?:^|[\s_\-])copy(?:$|[\s_\-.]))",
    re.IGNORECASE,
)


class RuleKind(enum.StrEnum):
    PREFER_FOLDER = "prefer_folder"
    NEVER_REMOVE = "never_remove"
    PREFER_SHORTEST = "prefer_shortest"
    PREFER_OLDEST = "prefer_oldest"
    PREFER_NEWEST = "prefer_newest"


@dataclass(frozen=True, slots=True)
class KeeperRule:
    """One user-ordered keeper preference. ``pattern`` is a folder prefix or glob."""

    kind: RuleKind
    pattern: str = ""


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
    # Explicit order from Settings. Empty keeps the historical tie-break.
    ordered: tuple[KeeperRule, ...] = ()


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


def rules_from_list(items: Sequence[KeeperRule]) -> KeeperRules:
    """Map an ordered settings list onto ``KeeperRules``.

    An empty list is ``KeeperRules()``, so keeper choice stays unchanged.
    Folder-only lists use ``preferred_folders`` and the historical tie-break.
    Shortest-path or mtime rules keep the user's order.
    """
    folders = tuple(
        item.pattern.strip()
        for item in items
        if item.kind is RuleKind.PREFER_FOLDER and item.pattern.strip()
    )
    never = tuple(
        item.pattern.strip()
        for item in items
        if item.kind is RuleKind.NEVER_REMOVE and item.pattern.strip()
    )
    ranking = tuple(
        item
        for item in items
        if item.kind
        in (
            RuleKind.PREFER_FOLDER,
            RuleKind.PREFER_SHORTEST,
            RuleKind.PREFER_OLDEST,
            RuleKind.PREFER_NEWEST,
        )
        and (item.kind is not RuleKind.PREFER_FOLDER or item.pattern.strip())
    )
    if not any(item.kind is not RuleKind.PREFER_FOLDER for item in ranking):
        return KeeperRules(preferred_folders=folders, never_remove_from=never)
    return KeeperRules(
        preferred_folders=folders,
        never_remove_from=never,
        ordered=ranking,
        prefer_older=not any(item.kind is RuleKind.PREFER_NEWEST for item in ranking),
        prefer_shallower=any(item.kind is RuleKind.PREFER_SHORTEST for item in ranking),
    )


def rules_to_json(rules: Sequence[KeeperRule]) -> str:
    payload = [{"kind": rule.kind.value, "pattern": rule.pattern} for rule in rules]
    return json.dumps(payload, separators=(",", ":"))


def rules_from_json(text: str) -> tuple[KeeperRule, ...]:
    try:
        data = json.loads(text) if text else []
    except json.JSONDecodeError:
        return ()
    if not isinstance(data, list):
        return ()
    known = {kind.value: kind for kind in RuleKind}
    out: list[KeeperRule] = []
    for item in data:
        if not isinstance(item, dict):
            continue
        kind = known.get(str(item.get("kind", "")))
        if kind is None:
            continue
        pattern = item.get("pattern", "")
        out.append(KeeperRule(kind, pattern if isinstance(pattern, str) else ""))
    return tuple(out)


def _matches(norm_path: str, pattern: str) -> bool:
    pat = pattern.replace("\\", "/").lower().rstrip("/")
    if not pat:
        return False
    if any(char in pat for char in "*?["):
        return fnmatch.fnmatch(norm_path, pat) or fnmatch.fnmatch(norm_path, pat + "/*")
    return norm_path == pat or norm_path.startswith(pat + "/")
