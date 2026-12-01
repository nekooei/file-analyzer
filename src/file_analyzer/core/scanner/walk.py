"""Iterative ``os.scandir`` walk.

The stack is explicit so a deep tree cannot hit ``RecursionError``. Reparse
points (symlinks and junctions) are skipped by default so a junction loop
cannot rescan the same tree. Permission errors are yielded and the walk
continues. Progress callbacks receive aggregated counters, throttled to about
10 Hz by default — never once per file unless the interval is 0.
"""

from __future__ import annotations

import os
import stat
import sys
import threading
import time
from collections.abc import Callable, Iterator, Sequence
from dataclasses import dataclass
from fnmatch import fnmatch
from pathlib import PurePath

from file_analyzer.core.platform.win.fileid import (
    extended_path,
    file_attrs,
    file_identity,
    is_reparse_attributes,
    to_display_path,
)

DEFAULT_EXCLUSIONS: tuple[str, ...] = ("$RECYCLE.BIN", "System Volume Information")


class CancelToken:
    """Cooperative cancel flag. Safe to set from another thread."""

    def __init__(self) -> None:
        self._event = threading.Event()

    def cancel(self) -> None:
        self._event.set()

    @property
    def cancelled(self) -> bool:
        return self._event.is_set()


@dataclass(frozen=True)
class FileEntry:
    path: str
    name: str
    size: int
    mtime_ns: int
    attrs: int
    volume_id: int
    file_ref: int


@dataclass(frozen=True)
class WalkError:
    path: str
    message: str


@dataclass
class WalkStats:
    files: int = 0
    dirs: int = 0
    bytes: int = 0
    errors: int = 0
    completed: bool = False

    def snapshot(self) -> WalkProgress:
        return WalkProgress(self.files, self.dirs, self.bytes, self.errors, self.completed)


@dataclass(frozen=True)
class WalkProgress:
    files: int
    dirs: int
    bytes: int
    errors: int
    completed: bool


@dataclass(frozen=True)
class ExclusionSet:
    names: frozenset[str]
    globs: tuple[str, ...]
    insensitive: bool


def resolve_exclusions(extra: Sequence[str] | None = None) -> tuple[str, ...]:
    """Default recycle/system names plus the caller list, de-duplicated."""
    seen: dict[str, None] = {}
    for item in (*DEFAULT_EXCLUSIONS, *(extra or ())):
        if item and item not in seen:
            seen[item] = None
    return tuple(seen)


def compile_exclusions(
    patterns: Sequence[str],
    *,
    insensitive: bool | None = None,
) -> ExclusionSet:
    if insensitive is None:
        insensitive = sys.platform == "win32"
    names: list[str] = []
    globs: list[str] = []
    for pattern in patterns:
        text = pattern.strip()
        if not text:
            continue
        folded = text.casefold() if insensitive else text
        if any(char in text for char in "*?["):
            globs.append(folded)
        else:
            names.append(folded)
    return ExclusionSet(frozenset(names), tuple(globs), insensitive)


def is_excluded(exclusions: ExclusionSet, *, root: str, path: str, name: str) -> bool:
    compare_name = name.casefold() if exclusions.insensitive else name
    if compare_name in exclusions.names:
        return True
    for part in PurePath(path).parts:
        compared = part.casefold() if exclusions.insensitive else part
        if compared in exclusions.names:
            return True
    try:
        relative = os.path.relpath(path, root)
    except ValueError:
        relative = path
    relative_cmp = relative.casefold() if exclusions.insensitive else relative
    relative_posix = relative_cmp.replace("\\", "/")
    for glob in exclusions.globs:
        if (
            fnmatch(compare_name, glob)
            or fnmatch(relative_cmp, glob)
            or fnmatch(relative_posix, glob)
        ):
            return True
    for excluded_name in exclusions.names:
        if "/" not in excluded_name and "\\" not in excluded_name:
            continue
        normalized = excluded_name.replace("\\", "/").strip("/")
        if relative_posix == normalized or relative_posix.startswith(normalized + "/"):
            return True
    return False


def _format_os_error(exc: OSError) -> str:
    detail = exc.strerror or str(exc)
    text = f"{exc.__class__.__name__}: {detail}"
    return text if len(text) <= 500 else text[:500]


def _stopped(cancel: CancelToken | None, stop: Callable[[], bool] | None) -> bool:
    if cancel is not None and cancel.cancelled:
        return True
    return bool(stop is not None and stop())


def _is_reparse(entry: os.DirEntry[str], stat_result: os.stat_result) -> bool:
    try:
        if entry.is_symlink():
            return True
    except OSError:
        return True
    is_junction = getattr(entry, "is_junction", None)
    if callable(is_junction):
        try:
            if is_junction():
                return True
        except OSError:
            return True
    return is_reparse_attributes(stat_result)


def walk(
    roots: Sequence[str],
    *,
    exclusions: Sequence[str] | None = None,
    skip_reparse: bool = True,
    cancel: CancelToken | None = None,
    stop: Callable[[], bool] | None = None,
    on_progress: Callable[[WalkProgress], None] | None = None,
    progress_interval_s: float = 0.1,
    clock: Callable[[], float] | None = None,
) -> Iterator[FileEntry | WalkError]:
    """Yield files under ``roots``. Stops cooperatively when cancelled.

    ``WalkStats.completed`` is true only when every root was finished. A cancel
    or ``stop`` callback leaves it false so the caller can resume the walk.
    """
    compiled = compile_exclusions(resolve_exclusions(exclusions))
    now = clock or time.monotonic
    stats = WalkStats()
    last_emit = now()
    visited: set[tuple[int, int]] = set()

    def emit(force: bool = False) -> None:
        nonlocal last_emit
        if on_progress is None:
            return
        current = now()
        if force or progress_interval_s <= 0 or (current - last_emit) >= progress_interval_s:
            on_progress(stats.snapshot())
            last_emit = current

    def excluded(root: str, path: str, name: str) -> bool:
        return is_excluded(compiled, root=root, path=path, name=name)

    def remember_dir(path: str) -> bool:
        try:
            stat_result = os.stat(extended_path(path), follow_symlinks=True)
        except OSError:
            return True
        if not stat.S_ISDIR(stat_result.st_mode):
            return False
        identity = (int(stat_result.st_dev), int(stat_result.st_ino))
        if identity in visited:
            return False
        visited.add(identity)
        return True

    try:
        for root in roots:
            if _stopped(cancel, stop):
                return
            root_abs = os.path.normpath(os.path.abspath(root))
            if excluded(root_abs, root_abs, os.path.basename(root_abs)):
                continue
            if not os.path.lexists(extended_path(root_abs)):
                stats.errors += 1
                yield WalkError(root_abs, "path does not exist")
                continue
            try:
                root_stat = os.stat(extended_path(root_abs), follow_symlinks=False)
            except OSError as exc:
                stats.errors += 1
                yield WalkError(root_abs, _format_os_error(exc))
                continue
            if stat.S_ISREG(root_stat.st_mode):
                yield _file_entry(root_abs, root_stat, stats)
                emit()
                continue
            if not stat.S_ISDIR(root_stat.st_mode):
                continue
            stack = [root_abs]
            while stack:
                if _stopped(cancel, stop):
                    return
                current = stack.pop()
                if not remember_dir(current):
                    continue
                stats.dirs += 1
                try:
                    iterator = os.scandir(extended_path(current))
                except OSError as exc:
                    stats.errors += 1
                    yield WalkError(current, _format_os_error(exc))
                    continue
                with iterator:
                    for entry in iterator:
                        if _stopped(cancel, stop):
                            return
                        display = os.path.normpath(to_display_path(entry.path))
                        if excluded(root_abs, display, entry.name):
                            continue
                        try:
                            child_stat = entry.stat(follow_symlinks=False)
                        except OSError as exc:
                            stats.errors += 1
                            yield WalkError(display, _format_os_error(exc))
                            continue
                        if _is_reparse(entry, child_stat):
                            if skip_reparse:
                                continue
                            followed_file = False
                            for item in _follow_reparse(
                                entry_path=display,
                                root=root_abs,
                                exclusions=compiled,
                                stats=stats,
                                stack=stack,
                            ):
                                yield item
                                followed_file = True
                            if followed_file:
                                emit()
                            continue
                        if stat.S_ISDIR(child_stat.st_mode):
                            stack.append(display)
                            continue
                        if stat.S_ISREG(child_stat.st_mode):
                            yield _file_entry(display, child_stat, stats, name=entry.name)
                            emit()
        stats.completed = True
    finally:
        emit(True)


def _file_entry(
    path: str,
    stat_result: os.stat_result,
    stats: WalkStats,
    *,
    name: str | None = None,
) -> FileEntry:
    volume_id, file_ref = file_identity(path, stat_result)
    entry = FileEntry(
        path=path,
        name=name if name is not None else os.path.basename(path),
        size=int(stat_result.st_size),
        mtime_ns=int(stat_result.st_mtime_ns),
        attrs=file_attrs(stat_result),
        volume_id=volume_id,
        file_ref=file_ref,
    )
    stats.files += 1
    stats.bytes += entry.size
    return entry


def _follow_reparse(
    *,
    entry_path: str,
    root: str,
    exclusions: ExclusionSet,
    stats: WalkStats,
    stack: list[str],
) -> Iterator[FileEntry | WalkError]:
    try:
        followed = os.stat(extended_path(entry_path), follow_symlinks=True)
    except OSError as exc:
        stats.errors += 1
        yield WalkError(entry_path, _format_os_error(exc))
        return
    if is_excluded(exclusions, root=root, path=entry_path, name=os.path.basename(entry_path)):
        return
    if stat.S_ISDIR(followed.st_mode):
        stack.append(entry_path)
        return
    if stat.S_ISREG(followed.st_mode):
        yield _file_entry(entry_path, followed, stats)
