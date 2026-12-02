"""Compact folder inventory. File contents are never read."""

from __future__ import annotations

import json
import os
import stat
from collections import Counter
from collections.abc import Iterator
from dataclasses import dataclass
from datetime import datetime

from file_analyzer.core.actions.paths import path_is_protected, path_key
from file_analyzer.core.organize.errors import OrganizeError
from file_analyzer.core.organize.names import split_name

FOLDER_LIMIT = 150
EXAMPLE_LIMIT = 8
EXTENSION_LIMIT = 8
_REPARSE_FLAG = getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400)


@dataclass(frozen=True, slots=True)
class FolderSketch:
    name: str
    file_count: int
    extensions: tuple[tuple[str, int], ...]
    year_min: int | None
    year_max: int | None
    examples: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class Inventory:
    folders: tuple[FolderSketch, ...]
    omitted_folders: int


def iter_regular_files(
    root: str,
    *,
    allow_appdata: bool = False,
    protected_paths: tuple[str, ...] = (),
) -> Iterator[tuple[str, os.stat_result]]:
    """Yield regular files under *root*. Symlinks and protected paths are skipped."""
    stack = [root]
    seen: set[str] = set()
    while stack:
        current = stack.pop()
        key = path_key(current)
        if key in seen:
            continue
        seen.add(key)
        try:
            entries = list(os.scandir(current))
        except OSError:
            continue
        for entry in entries:
            kind = _kind(entry)
            if kind is None:
                continue
            path = entry.path
            if path_is_protected(path, allow_appdata=allow_appdata, extra_prefixes=protected_paths):
                continue
            if kind == "dir":
                stack.append(path)
                continue
            try:
                info = entry.stat(follow_symlinks=False)
            except OSError:
                continue
            if not stat.S_ISREG(info.st_mode):
                continue
            yield path, info


def build_inventory(
    root: str,
    *,
    allow_appdata: bool = False,
    protected_paths: tuple[str, ...] = (),
    folder_limit: int = FOLDER_LIMIT,
) -> Inventory:
    """Summarize the root's own files and up to *folder_limit* immediate subfolders."""
    folder = _require_folder(root, allow_appdata=allow_appdata, protected_paths=protected_paths)
    root_files: list[tuple[str, os.stat_result]] = []
    children: list[str] = []
    try:
        entries = list(os.scandir(folder))
    except OSError as exc:
        raise OrganizeError(f"could not read {folder}") from exc
    for entry in entries:
        kind = _kind(entry)
        if kind is None:
            continue
        path = entry.path
        if path_is_protected(path, allow_appdata=allow_appdata, extra_prefixes=protected_paths):
            continue
        if kind == "dir":
            children.append(entry.name)
            continue
        try:
            info = entry.stat(follow_symlinks=False)
        except OSError:
            continue
        if stat.S_ISREG(info.st_mode):
            root_files.append((entry.name, info))
    children.sort(key=str.casefold)
    limit = max(0, folder_limit)
    kept = children[:limit]
    omitted = len(children) - len(kept)
    sketches: list[FolderSketch] = []
    if root_files:
        sketches.append(_sketch(".", root_files))
    for name in kept:
        files = [
            (os.path.basename(path), info)
            for path, info in iter_regular_files(
                os.path.join(folder, name),
                allow_appdata=allow_appdata,
                protected_paths=protected_paths,
            )
        ]
        sketches.append(_sketch(name, files))
    return Inventory(tuple(sketches), omitted)


def format_inventory(inventory: Inventory) -> str:
    """Text sent to the model. Paths of the chosen folder are not included."""
    lines = [
        "Inventory of the chosen folder. '.' is files that sit directly in it.",
        "Each other line is one immediate subfolder, including files nested inside it.",
        "files is a count. years is the modification-year range. ext is the most common",
        "extensions without a dot. examples are file names only.",
    ]
    if inventory.omitted_folders:
        lines.append(
            f"{inventory.omitted_folders} immediate folders were omitted from this inventory."
        )
    lines.extend(_line(folder) for folder in inventory.folders)
    return "\n".join(lines)


def _require_folder(
    root: str,
    *,
    allow_appdata: bool,
    protected_paths: tuple[str, ...],
) -> str:
    folder = os.path.abspath(root)
    if not os.path.isdir(folder):
        raise OrganizeError(f"folder does not exist: {folder}")
    if path_is_protected(folder, allow_appdata=allow_appdata, extra_prefixes=protected_paths):
        raise OrganizeError("that folder is protected")
    return folder


def _sketch(name: str, files: list[tuple[str, os.stat_result]]) -> FolderSketch:
    extensions: Counter[str] = Counter()
    examples: list[str] = []
    year_min: int | None = None
    year_max: int | None = None
    for filename, info in files:
        _ext = split_name(filename)[1]
        extensions[_ext or "(none)"] += 1
        _keep_example(examples, filename)
        year = _year(info.st_mtime)
        if year is None:
            continue
        year_min = year if year_min is None else min(year_min, year)
        year_max = year if year_max is None else max(year_max, year)
    ranked = sorted(extensions.items(), key=lambda item: (-item[1], item[0]))
    return FolderSketch(
        name=name,
        file_count=len(files),
        extensions=tuple(ranked[:EXTENSION_LIMIT]),
        year_min=year_min,
        year_max=year_max,
        examples=tuple(examples),
    )


def _keep_example(examples: list[str], name: str) -> None:
    if name in examples:
        return
    if len(examples) < EXAMPLE_LIMIT:
        examples.append(name)
        examples.sort()
        return
    if name >= examples[-1]:
        return
    examples.append(name)
    examples.sort()
    del examples[-1]


def _year(mtime: float) -> int | None:
    try:
        return datetime.fromtimestamp(mtime).year
    except (OverflowError, OSError, ValueError):
        return None


def _line(folder: FolderSketch) -> str:
    if folder.year_min is None or folder.year_max is None:
        years = "unknown"
    elif folder.year_min == folder.year_max:
        years = str(folder.year_min)
    else:
        years = f"{folder.year_min}-{folder.year_max}"
    ext = ",".join(f"{name}:{count}" for name, count in folder.extensions) or "-"
    examples = json.dumps(list(folder.examples), ensure_ascii=False)
    return f"[{folder.name}] files={folder.file_count} years={years} ext={ext} examples={examples}"


def _kind(entry: os.DirEntry[str]) -> str | None:
    if _is_reparse(entry):
        return None
    try:
        if entry.is_dir(follow_symlinks=False):
            return "dir"
        if entry.is_file(follow_symlinks=False):
            return "file"
    except OSError:
        return None
    return None


def _is_reparse(entry: os.DirEntry[str]) -> bool:
    try:
        if entry.is_symlink():
            return True
    except OSError:
        return True
    is_junction = getattr(entry, "is_junction", None)
    if callable(is_junction):
        try:
            if bool(is_junction()):
                return True
        except OSError:
            return True
    if os.name == "nt":
        try:
            info = entry.stat(follow_symlinks=False)
            attrs = int(getattr(info, "st_file_attributes", 0))
        except OSError:
            return False
        return bool(attrs & _REPARSE_FLAG)
    return False
