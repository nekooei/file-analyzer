"""Filesystem operations the actions engine needs from the host OS."""

from __future__ import annotations

import errno
import json
import os
import shutil
import sys
import time
import uuid
from dataclasses import dataclass
from typing import Protocol


@dataclass(frozen=True, slots=True)
class RecycleTicket:
    original_path: str
    deleted_at_unix: float
    size: int
    storage_path: str | None = None


class FsOps(Protocol):
    def recycle(self, path: str) -> RecycleTicket:
        """Move *path* to the recycle bin or the local trash."""

    def restore_from_recycle(self, original_path: str, deleted_after: float) -> None:
        """Put back the file recycled at or after *deleted_after* (unix seconds)."""

    def hardlink(self, src: str, dst: str) -> None:
        """Create *dst* as a hard link to *src*."""

    def same_volume(self, left: str, right: str) -> bool:
        """True when a hard link or atomic rename between the paths can succeed."""

    def file_id(self, path: str) -> tuple[int, int]:
        """Stable ``(volume, file index)`` identity. Equal ids share one file."""

    def is_locked(self, path: str) -> bool:
        """True when another process has the file open. No-op off Windows."""


class WindowsFsOps:
    def recycle(self, path: str) -> RecycleTicket:
        from file_analyzer.core.platform.win.recycle import recycle_to_bin

        deleted_at, size, storage = recycle_to_bin(path)
        return RecycleTicket(path, deleted_at, size, storage)

    def restore_from_recycle(self, original_path: str, deleted_after: float) -> None:
        from file_analyzer.core.platform.win.recycle import restore_from_bin

        restore_from_bin(original_path, deleted_after)

    def hardlink(self, src: str, dst: str) -> None:
        from file_analyzer.core.platform.win.links import create_hardlink

        create_hardlink(src, dst)

    def same_volume(self, left: str, right: str) -> bool:
        from file_analyzer.core.platform.win.links import same_volume

        return same_volume(left, right)

    def file_id(self, path: str) -> tuple[int, int]:
        from file_analyzer.core.platform.win.links import file_id

        return file_id(path)

    def is_locked(self, path: str) -> bool:
        from file_analyzer.core.platform.win.restart_manager import is_locked

        return is_locked(path)


class PosixFsOps:
    """Local trash with the same metadata a Recycle Bin ``$I`` record carries.

    Used on POSIX and injected by tests on every platform.
    """

    def __init__(self, trash_root: str | None = None) -> None:
        if trash_root is None:
            trash_root = os.path.join(_tempdir(), "file-analyzer-trash")
        self.trash_root = trash_root

    def recycle(self, path: str) -> RecycleTicket:
        from file_analyzer.core.actions.errors import RecycleError

        src = os.path.abspath(path)
        if not os.path.isfile(src):
            raise RecycleError(f"file not found: {src}")
        info = os.stat(src)
        deleted = time.time()
        token = uuid.uuid4().hex
        folder = os.path.join(self.trash_root, token)
        os.makedirs(folder, exist_ok=True)
        storage = os.path.join(folder, "payload")
        _move_file(src, storage)
        meta = {
            "original_path": src,
            "deleted_at_unix": deleted,
            "size": info.st_size,
            "filetime": int((deleted + 11644473600) * 10_000_000),
        }
        with open(os.path.join(folder, "meta.json"), "w", encoding="utf-8") as handle:
            json.dump(meta, handle)
        return RecycleTicket(src, deleted, info.st_size, storage)

    def restore_from_recycle(self, original_path: str, deleted_after: float) -> None:
        from file_analyzer.core.actions.errors import RecycleError

        target = os.path.abspath(original_path)
        if os.path.exists(target):
            raise RecycleError(f"restore destination already exists: {target}")
        threshold = deleted_after - 5.0
        best: tuple[float, str, str] | None = None
        if not os.path.isdir(self.trash_root):
            raise RecycleError(f"no trash record for {target}")
        for entry in os.scandir(self.trash_root):
            if not entry.is_dir():
                continue
            meta_path = os.path.join(entry.path, "meta.json")
            payload = os.path.join(entry.path, "payload")
            if not os.path.isfile(meta_path) or not os.path.isfile(payload):
                continue
            try:
                with open(meta_path, encoding="utf-8") as handle:
                    meta = json.load(handle)
            except (OSError, json.JSONDecodeError):
                continue
            if not isinstance(meta, dict):
                continue
            original = meta.get("original_path")
            deleted = meta.get("deleted_at_unix")
            if not isinstance(original, str) or not isinstance(deleted, (int, float)):
                continue
            if isinstance(deleted, bool):
                continue
            if os.path.normcase(os.path.normpath(original)) != os.path.normcase(
                os.path.normpath(target)
            ):
                continue
            if float(deleted) < threshold:
                continue
            distance = abs(float(deleted) - deleted_after)
            if best is None or distance < best[0]:
                best = (distance, payload, entry.path)
        if best is None:
            raise RecycleError(f"no trash record for {target}")
        _payload, folder = best[1], best[2]
        parent = os.path.dirname(target)
        if parent:
            os.makedirs(parent, exist_ok=True)
        _move_file(best[1], target)
        shutil.rmtree(folder, ignore_errors=True)

    def hardlink(self, src: str, dst: str) -> None:
        os.link(src, dst)

    def same_volume(self, left: str, right: str) -> bool:
        return _device(left) == _device(right)

    def file_id(self, path: str) -> tuple[int, int]:
        info = os.stat(path)
        return int(info.st_dev), int(info.st_ino)

    def is_locked(self, path: str) -> bool:
        del path
        return False


def get_fsops(*, trash_root: str | None = None) -> FsOps:
    if sys.platform == "win32":
        return WindowsFsOps()
    return PosixFsOps(trash_root=trash_root)


def _tempdir() -> str:
    import tempfile

    return tempfile.gettempdir()


def _device(path: str) -> int:
    current = path
    while current and not os.path.exists(current):
        parent = os.path.dirname(current)
        if parent == current:
            break
        current = parent
    return int(os.stat(current).st_dev)


def _move_file(src: str, dst: str) -> None:
    try:
        os.rename(src, dst)
    except OSError as exc:
        if exc.errno != errno.EXDEV:
            raise
        shutil.copy2(src, dst)
        os.remove(src)
