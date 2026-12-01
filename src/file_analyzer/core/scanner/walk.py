from __future__ import annotations

import fnmatch
import os
import stat
import sys
from collections.abc import Callable, Iterator, Sequence
from dataclasses import dataclass, field

from ..cancel import CancelToken
from ..models import FileEntry

DEFAULT_EXCLUDES: tuple[str, ...] = (
    "$RECYCLE.BIN",
    "System Volume Information",
    "$Recycle.Bin",
    "RECYCLER",
    "FileAnalyzer-Quarantine",
)

_REPARSE_FLAG = getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400)


@dataclass
class WalkOptions:
    exclude_names: tuple[str, ...] = DEFAULT_EXCLUDES
    exclude_globs: tuple[str, ...] = ()
    follow_reparse_points: bool = False
    min_size: int = 0
    include_hidden: bool = True
    _lower_names: frozenset[str] = field(init=False, repr=False)

    def __post_init__(self) -> None:
        self._lower_names = frozenset(n.lower() for n in self.exclude_names)

    def excluded(self, name: str, path: str) -> bool:
        if name.lower() in self._lower_names:
            return True
        folded_name = name.lower()
        folded_path = path.replace("\\", "/").lower()
        for pattern in self.exclude_globs:
            folded = pattern.replace("\\", "/").lower().rstrip("/")
            if not folded:
                continue
            if any(char in folded for char in "*?["):
                if fnmatch.fnmatch(folded_name, folded) or fnmatch.fnmatch(folded_path, folded):
                    return True
                if fnmatch.fnmatch(folded_path, folded + "/*"):
                    return True
                continue
            if (
                folded_name == folded
                or folded_path == folded
                or folded_path.startswith(folded + "/")
            ):
                return True
        return False


def _is_reparse(entry: os.DirEntry[str]) -> bool:
    if entry.is_symlink():
        return True
    is_junction = getattr(entry, "is_junction", None)
    if is_junction is not None and is_junction():
        return True
    if os.name == "nt":
        try:
            attrs = int(getattr(entry.stat(follow_symlinks=False), "st_file_attributes", 0))
        except OSError:
            return False
        return bool(attrs & _REPARSE_FLAG)
    return False


def walk(
    root: str,
    options: WalkOptions | None = None,
    cancel: CancelToken | None = None,
    on_error: Callable[[str, OSError], None] | None = None,
    on_dir: Callable[[str], None] | None = None,
) -> Iterator[FileEntry]:
    """Yield every regular file under ``root``.

    Uses an explicit stack so deep trees cannot hit the recursion limit, and
    skips symlinks/junctions unless asked to follow them (they cause loops).
    On Windows ``DirEntry.stat`` is served from the directory listing, so this
    costs no extra syscall per file.
    """
    options = options or WalkOptions()
    stack = [os.path.abspath(root)]
    while stack:
        if cancel is not None:
            cancel.raise_if_cancelled()
        current = stack.pop()
        if on_dir is not None:
            on_dir(current)
        try:
            it = os.scandir(current)
        except OSError as exc:
            if on_error is not None:
                on_error(current, exc)
            continue
        subdirs: list[str] = []
        with it:
            for entry in it:
                try:
                    if options.excluded(entry.name, entry.path):
                        continue
                    if not options.follow_reparse_points and _is_reparse(entry):
                        continue
                    if entry.is_dir(follow_symlinks=options.follow_reparse_points):
                        subdirs.append(entry.path)
                        continue
                    if not entry.is_file(follow_symlinks=options.follow_reparse_points):
                        continue
                    st = entry.stat(follow_symlinks=options.follow_reparse_points)
                except OSError as exc:
                    if on_error is not None:
                        on_error(entry.path, exc)
                    continue
                if not options.include_hidden and _is_hidden(entry.name, st):
                    continue
                if st.st_size < options.min_size:
                    continue
                volume_id, file_ref = _cache_identity(entry.path, st)
                yield FileEntry(
                    entry.path,
                    st.st_size,
                    st.st_mtime_ns,
                    volume_id=volume_id,
                    file_ref=file_ref,
                )
        # Reverse so traversal order matches a sorted listing (nicer for HDDs and logs).
        subdirs.sort(reverse=True)
        stack.extend(subdirs)


def walk_options_from_patterns(patterns: Sequence[str]) -> WalkOptions:
    """Build walker options from the settings list.

    Plain names match the way ``DEFAULT_EXCLUDES`` does. Patterns with a slash
    or a glob character match the full path.
    """
    names: list[str] = []
    globs: list[str] = []
    for pattern in patterns:
        text = pattern.strip()
        if not text:
            continue
        if any(char in text for char in "*?[") or "/" in text or "\\" in text:
            globs.append(text)
        else:
            names.append(text)
    return WalkOptions(exclude_names=tuple(names), exclude_globs=tuple(globs))


def _cache_identity(path: str, stat_result: os.stat_result) -> tuple[int, int]:
    """NTFS ``(volume_id, file_ref)``, or ``(0, 0)`` when the platform has no file id."""
    if sys.platform != "win32":
        return 0, 0
    from ..platform.win.fileid import file_identity

    volume_id, file_ref = file_identity(path, stat_result)
    if volume_id == 0 or file_ref == 0:
        return 0, 0
    return volume_id, file_ref


def _is_hidden(name: str, st: os.stat_result) -> bool:
    attrs = getattr(st, "st_file_attributes", 0)
    if attrs:
        return bool(attrs & stat.FILE_ATTRIBUTE_HIDDEN)
    return name.startswith(".")
