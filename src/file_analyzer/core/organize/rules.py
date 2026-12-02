"""Turn model rules into moves that stay inside the chosen folder."""

from __future__ import annotations

import json
import os
import re
from collections import Counter
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime

from file_analyzer.core.actions.fsutil import exists, is_dir
from file_analyzer.core.actions.paths import (
    is_within,
    join_dir,
    path_is_protected,
    path_key,
    same_path,
)
from file_analyzer.core.organize.errors import OrganizeError
from file_analyzer.core.organize.inventory import iter_regular_files
from file_analyzer.core.organize.names import split_name

_TOKENS = re.compile(r"\{(year|month|ext|stem)\}")
_TOKEN_NAMES = frozenset({"year", "month", "ext", "stem"})


@dataclass(frozen=True, slots=True)
class OrganizeRule:
    extensions: tuple[str, ...]
    destination: str
    reason: str


@dataclass(frozen=True, slots=True)
class RejectedRule:
    destination: str
    detail: str


@dataclass(frozen=True, slots=True)
class Proposal:
    summary: str
    rules: tuple[OrganizeRule, ...]
    rejected: tuple[RejectedRule, ...]


@dataclass(frozen=True, slots=True)
class FileMove:
    src: str
    dst: str
    folder: str
    size: int
    mtime_ns: int
    reason: str


@dataclass(frozen=True, slots=True)
class Collision:
    destination: str
    sources: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class RuleApplication:
    moves: tuple[FileMove, ...]
    collisions: tuple[Collision, ...]
    skipped_in_place: int
    skipped_protected: int
    skipped_unsafe: int

    def counts(self) -> tuple[tuple[str, int], ...]:
        counter: Counter[str] = Counter(move.folder for move in self.moves)
        return tuple(sorted(counter.items(), key=lambda item: (-item[1], item[0])))


def destination_allowed(template: str) -> bool:
    """Relative folder, forward slashes, and only the four known placeholders."""
    if not isinstance(template, str):
        return False
    text = template.strip()
    if not text or text.startswith(("/", "\\")) or "\\" in text or ":" in text:
        return False
    stripped = text.rstrip("/")
    if not stripped:
        return False
    without = _TOKENS.sub("", stripped)
    if "{" in without or "}" in without:
        return False
    return all(part not in ("", "..") for part in stripped.split("/"))


def parse_proposal(content: str) -> Proposal:
    """Parse the model's JSON object. Unsafe destinations are rejected, not applied."""
    text = _strip_fence(content.strip())
    try:
        loaded: object = json.loads(text)
    except json.JSONDecodeError as exc:
        raise OrganizeError("the model did not return JSON") from exc
    if not isinstance(loaded, dict):
        raise OrganizeError("the model did not return a JSON object")
    summary = loaded.get("summary")
    if not isinstance(summary, str):
        raise OrganizeError("the model did not return a summary")
    raw_rules = loaded.get("rules")
    if not isinstance(raw_rules, list):
        raise OrganizeError("the model did not return rules")
    rules: list[OrganizeRule] = []
    rejected: list[RejectedRule] = []
    for item in raw_rules:
        rule, problem = _one_rule(item)
        if problem is not None:
            rejected.append(problem)
            continue
        if rule is not None:
            rules.append(rule)
    return Proposal(summary.strip(), tuple(rules), tuple(rejected))


def apply_rules(
    root: str,
    rules: Sequence[OrganizeRule],
    *,
    allow_appdata: bool = False,
    protected_paths: tuple[str, ...] = (),
) -> RuleApplication:
    """Plan a move for every file under *root*. Nothing is moved."""
    folder = os.path.abspath(root)
    if not os.path.isdir(folder):
        raise OrganizeError(f"folder does not exist: {folder}")
    if path_is_protected(folder, allow_appdata=allow_appdata, extra_prefixes=protected_paths):
        raise OrganizeError("that folder is protected")
    usable = [
        rule
        for rule in rules
        if destination_allowed(rule.destination) and _normalized_extensions(rule.extensions)
    ]
    candidates: list[FileMove] = []
    skipped_in_place = 0
    skipped_protected = 0
    skipped_unsafe = 0
    for path, info in iter_regular_files(
        folder, allow_appdata=allow_appdata, protected_paths=protected_paths
    ):
        filename = os.path.basename(path)
        stem, ext = split_name(filename)
        rule = _match(usable, ext)
        if rule is None:
            continue
        year, month = _local_parts(info.st_mtime)
        if year is None or month is None:
            skipped_unsafe += 1
            continue
        relative = render_destination(rule.destination, year=year, month=month, ext=ext, stem=stem)
        if relative is None:
            skipped_unsafe += 1
            continue
        dest = _place(folder, relative, filename)
        if dest is None or not is_within(dest, folder):
            skipped_unsafe += 1
            continue
        if path_is_protected(dest, allow_appdata=allow_appdata, extra_prefixes=protected_paths):
            skipped_protected += 1
            continue
        if same_path(dest, path):
            skipped_in_place += 1
            continue
        candidates.append(
            FileMove(
                src=path,
                dst=dest,
                folder=relative,
                size=int(info.st_size),
                mtime_ns=int(info.st_mtime_ns),
                reason=rule.reason,
            )
        )
    moves, collisions = _resolve(candidates)
    return RuleApplication(
        moves=tuple(moves),
        collisions=tuple(collisions),
        skipped_in_place=skipped_in_place,
        skipped_protected=skipped_protected,
        skipped_unsafe=skipped_unsafe,
    )


def render_destination(
    template: str,
    *,
    year: str,
    month: str,
    ext: str,
    stem: str,
) -> str | None:
    if not destination_allowed(template):
        return None
    values = {"year": year, "month": month, "ext": ext, "stem": stem}

    def repl(match: re.Match[str]) -> str:
        key = match.group(1)
        if key not in _TOKEN_NAMES:
            return "\0"
        value = values[key]
        if key in {"ext", "stem"} and not _segment_ok(value):
            return "\0"
        return value

    rendered = _TOKENS.sub(repl, template.strip().rstrip("/"))
    if "\0" in rendered:
        return None
    parts = [part for part in rendered.split("/") if part != "."]
    if not parts:
        return "."
    if any(not _segment_ok(part) for part in parts):
        return None
    return "/".join(parts)


def _resolve(candidates: list[FileMove]) -> tuple[list[FileMove], list[Collision]]:
    collisions: list[Collision] = []
    current = candidates
    while current:
        current, same = _split_duplicate_destinations(current)
        collisions.extend(same)
        current, blocked = _split_blocked(current)
        collisions.extend(blocked)
        ordered, cyclic = _topo(current)
        if cyclic:
            collisions.extend(Collision(move.dst, (move.src,)) for move in cyclic)
            cyclic_keys = {path_key(move.src) for move in cyclic}
            current = [move for move in current if path_key(move.src) not in cyclic_keys]
            continue
        if same or blocked:
            continue
        return ordered, collisions
    return [], collisions


def _split_duplicate_destinations(
    moves: list[FileMove],
) -> tuple[list[FileMove], list[Collision]]:
    groups: dict[str, list[FileMove]] = {}
    for move in moves:
        groups.setdefault(path_key(move.dst), []).append(move)
    kept: list[FileMove] = []
    collisions: list[Collision] = []
    for group in groups.values():
        if len(group) == 1:
            kept.append(group[0])
            continue
        collisions.append(Collision(group[0].dst, tuple(move.src for move in group)))
    return kept, collisions


def _split_blocked(moves: list[FileMove]) -> tuple[list[FileMove], list[Collision]]:
    moving = {path_key(move.src) for move in moves}
    kept: list[FileMove] = []
    collisions: list[Collision] = []
    for move in moves:
        if not exists(move.dst):
            kept.append(move)
            continue
        if path_key(move.dst) in moving and not is_dir(move.dst):
            kept.append(move)
            continue
        collisions.append(Collision(move.dst, (move.src,)))
    return kept, collisions


def _topo(moves: list[FileMove]) -> tuple[list[FileMove], list[FileMove]]:
    by_src = {path_key(move.src): move for move in moves}
    dependents: dict[str, list[str]] = {key: [] for key in by_src}
    indegree = {key: 0 for key in by_src}
    for move in moves:
        blocker = by_src.get(path_key(move.dst))
        if blocker is None:
            continue
        src_key = path_key(blocker.src)
        dst_key = path_key(move.src)
        if src_key == dst_key:
            continue
        dependents[src_key].append(dst_key)
        indegree[dst_key] += 1
    ready = [path_key(move.src) for move in moves if indegree[path_key(move.src)] == 0]
    ordered: list[FileMove] = []
    seen: set[str] = set()
    index = 0
    while index < len(ready):
        key = ready[index]
        index += 1
        if key in seen:
            continue
        seen.add(key)
        ordered.append(by_src[key])
        for nxt in dependents[key]:
            indegree[nxt] -= 1
            if indegree[nxt] == 0:
                ready.append(nxt)
    cyclic = [move for move in moves if path_key(move.src) not in seen]
    return ordered, cyclic


def _place(root: str, relative: str, filename: str) -> str | None:
    if not _segment_ok(filename):
        return None
    current = root
    parts = [] if relative == "." else relative.split("/")
    try:
        for part in parts:
            current = join_dir(current, part)
        return join_dir(current, filename)
    except ValueError:
        return None


def _segment_ok(part: str) -> bool:
    if not part or part in {".", ".."}:
        return False
    return not any(ch in part for ch in "/\\:\0")


def _match(rules: Sequence[OrganizeRule], ext: str) -> OrganizeRule | None:
    folded = ext.casefold().lstrip(".")
    for rule in rules:
        if folded in _normalized_extensions(rule.extensions):
            return rule
    return None


def _normalized_extensions(values: Sequence[str]) -> tuple[str, ...]:
    found: list[str] = []
    for value in values:
        text = value.strip().lstrip(".").casefold()
        if text and text not in found:
            found.append(text)
    return tuple(found)


def _local_parts(mtime: float) -> tuple[str | None, str | None]:
    try:
        stamp = datetime.fromtimestamp(mtime)
    except (OverflowError, OSError, ValueError):
        return None, None
    return f"{stamp.year:04d}", f"{stamp.month:02d}"


def _strip_fence(text: str) -> str:
    if not text.startswith("```"):
        return text
    lines = text.splitlines()
    if lines and lines[0].startswith("```"):
        lines = lines[1:]
    if lines and lines[-1].strip() == "```":
        lines = lines[:-1]
    return "\n".join(lines).strip()


def _one_rule(item: object) -> tuple[OrganizeRule | None, RejectedRule | None]:
    if not isinstance(item, dict):
        return None, RejectedRule("", "rule was not an object")
    destination = item.get("destination")
    if not isinstance(destination, str) or not destination.strip():
        return None, RejectedRule("", "destination was missing")
    if not destination_allowed(destination):
        return None, RejectedRule(destination.strip(), "destination is not a relative folder")
    raw_ext = item.get("extensions")
    if not isinstance(raw_ext, list):
        return None, RejectedRule(destination.strip(), "extensions were missing")
    extensions = _extensions(raw_ext)
    if not extensions:
        return None, RejectedRule(destination.strip(), "rule has no extensions")
    reason = item.get("reason")
    text = reason.strip() if isinstance(reason, str) else ""
    return OrganizeRule(extensions, destination.strip().rstrip("/"), text), None


def _extensions(values: list[object]) -> tuple[str, ...]:
    return _normalized_extensions([value for value in values if isinstance(value, str)])
