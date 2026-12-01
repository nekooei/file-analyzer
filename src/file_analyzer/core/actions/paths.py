"""Path classification for guardrails and quarantine layout.

Windows paths are recognized by drive letter or UNC prefix on every platform
so plan construction can be tested without a Windows host.
"""

from __future__ import annotations

import os
from dataclasses import dataclass

_ROOT_EXACT = frozenset({"windows", "programdata"})
_SEGMENT_BLOCK = frozenset({"$recycle.bin", "system volume information"})

# Shown read-only in Settings. The engine already refuses these; they are not
# extra prefixes.
BUILTIN_PROTECTED: tuple[str, ...] = (
    "Windows",
    "Program Files and Program Files (x86)",
    "ProgramData",
    "AppData (unless Settings allows it)",
    "$RECYCLE.BIN",
    "System Volume Information",
)


@dataclass(frozen=True, slots=True)
class PathParts:
    drive: str
    components: tuple[str, ...]
    windows: bool

    def render(self) -> str:
        if self.windows:
            tail = "\\".join(self.components)
            if self.drive.startswith("\\\\"):
                return self.drive + ("\\" + tail if tail else "")
            if self.drive:
                return self.drive + "\\" + tail if tail else self.drive + "\\"
            return tail
        return "/" + "/".join(self.components)


def _collapse(parts: list[str]) -> tuple[str, ...]:
    out: list[str] = []
    for part in parts:
        if part in ("", "."):
            continue
        if part == "..":
            if out:
                out.pop()
            continue
        out.append(part)
    return tuple(out)


def analyze(path: str) -> PathParts:
    """Split *path* into a drive and components without touching the filesystem."""
    text = path.strip().replace("/", "\\")
    if text.startswith("\\\\?\\UNC\\"):
        text = "\\\\" + text[8:]
    elif text.startswith("\\\\?\\"):
        text = text[4:]
    if len(text) >= 2 and text[1] == ":":
        drive = text[:2]
        return PathParts(drive, _collapse(text[2:].split("\\")), True)
    if text.startswith("\\\\"):
        bits = [part for part in text.split("\\") if part]
        if len(bits) >= 2:
            drive = "\\\\" + bits[0] + "\\" + bits[1]
            return PathParts(drive, _collapse(bits[2:]), True)
        return PathParts(text, (), True)
    if path.startswith("/"):
        return PathParts("", _collapse(path.split("/")), False)
    absolute = os.path.abspath(path)
    if absolute.startswith("/"):
        return PathParts("", _collapse(absolute.split("/")), False)
    return analyze(absolute)


def is_absolute(path: str) -> bool:
    if path.startswith(("/", "\\", "//")):
        return True
    return len(path) >= 3 and path[1] == ":" and path[2] in "\\/"


def canonical(path: str) -> str:
    target = path if is_absolute(path) else os.path.abspath(path)
    return analyze(target).render()


def path_key(path: str) -> str:
    rendered = canonical(path)
    parts = analyze(rendered)
    if parts.windows or os.name == "nt":
        return rendered.casefold()
    return rendered


def same_path(left: str, right: str) -> bool:
    return path_key(left) == path_key(right)


def _folded(parts: PathParts) -> tuple[str, ...]:
    if parts.windows or os.name == "nt":
        return tuple(part.casefold() for part in parts.components)
    return parts.components


def is_within(path: str, folder: str) -> bool:
    """True when *path* is *folder* or a file inside it."""
    left = analyze(canonical(path))
    right = analyze(canonical(folder))
    if left.windows != right.windows:
        return False
    if left.windows:
        if left.drive.casefold() != right.drive.casefold():
            return False
    elif left.drive != right.drive:
        return False
    file_parts = _folded(left)
    folder_parts = _folded(right)
    if len(file_parts) < len(folder_parts):
        return False
    return file_parts[: len(folder_parts)] == folder_parts


def parent_dir(path: str) -> str:
    parts = analyze(canonical(path))
    if not parts.components:
        return parts.render()
    return PathParts(parts.drive, parts.components[:-1], parts.windows).render()


def base_name(path: str) -> str:
    parts = analyze(canonical(path))
    if not parts.components:
        return ""
    return parts.components[-1]


def join_dir(folder: str, name: str) -> str:
    if name in ("", ".", "..") or "/" in name or "\\" in name:
        raise ValueError(f"invalid path segment: {name}")
    parts = analyze(canonical(folder))
    return PathParts(parts.drive, parts.components + (name,), parts.windows).render()


def drives_conflict(left: str, right: str) -> bool:
    """True when two Windows paths are on different drive letters or UNC shares."""
    a = analyze(canonical(left))
    b = analyze(canonical(right))
    if not a.drive or not b.drive:
        return False
    return a.drive.casefold() != b.drive.casefold()


def _is_user_appdata(folded: tuple[str, ...]) -> bool:
    """True for profile AppData, except ``AppData\\Local\\Temp`` (the process temp dir)."""
    if "appdata" not in folded:
        return False
    tail = folded[folded.index("appdata") + 1 :]
    return not (len(tail) >= 2 and tail[0] == "local" and tail[1] == "temp")


def path_is_protected(
    path: str,
    *,
    allow_appdata: bool = False,
    extra_prefixes: tuple[str, ...] = (),
) -> bool:
    """System and configured locations the engine must never modify."""
    parts = analyze(canonical(path))
    folded = tuple(part.casefold() for part in parts.components)
    if folded:
        head = folded[0]
        if head in _ROOT_EXACT or head.startswith("program files"):
            return True
    if any(part in _SEGMENT_BLOCK for part in folded):
        return True
    if not allow_appdata and _is_user_appdata(folded):
        return True
    return any(is_within(path, prefix) for prefix in extra_prefixes)


def safe_segment(name: str) -> bool:
    if not name:
        return False
    return all(ch.isalnum() or ch in "-_" for ch in name)


def quarantine_destination(src: str, plan_id: str, root: str | None) -> str:
    """``<drive>/FileAnalyzer-Quarantine/<plan-id>/<mirrored original path>``."""
    if not safe_segment(plan_id):
        raise ValueError("plan id must be a single path segment")
    src_parts = analyze(canonical(src))
    if root is None:
        root_parts = PathParts(src_parts.drive, ("FileAnalyzer-Quarantine",), src_parts.windows)
    else:
        root_parts = analyze(canonical(root))
    comps = root_parts.components + (plan_id,) + src_parts.components
    return PathParts(root_parts.drive, comps, root_parts.windows).render()
