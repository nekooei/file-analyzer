"""Filesystem helpers that understand Windows extended paths."""

from __future__ import annotations

import errno
import os
import shutil
import stat
from collections.abc import Iterator
from typing import BinaryIO


def api_path(path: str) -> str:
    if os.name != "nt":
        return path
    from file_analyzer.core.platform.win.paths import to_extended_path

    return to_extended_path(path)


def exists(path: str) -> bool:
    return os.path.exists(api_path(path))


def is_dir(path: str) -> bool:
    return os.path.isdir(api_path(path))


def stat_path(path: str) -> os.stat_result:
    return os.stat(api_path(path))


def file_size(path: str) -> int:
    return stat_path(path).st_size


def nlink(path: str) -> int:
    return stat_path(path).st_nlink


def open_read(path: str) -> BinaryIO:
    return open(api_path(path), "rb")


def makedirs(path: str) -> None:
    os.makedirs(api_path(path), exist_ok=True)


def unlink(path: str) -> None:
    os.remove(api_path(path))


def replace_file(src: str, dst: str) -> None:
    os.replace(api_path(src), api_path(dst))


def copy_file(src: str, dst: str) -> None:
    from file_analyzer.core.actions.paths import parent_dir

    makedirs(parent_dir(dst))
    shutil.copy2(api_path(src), api_path(dst))


def nearest_existing(path: str) -> str:
    current = path
    while current and not exists(current):
        from file_analyzer.core.actions.paths import parent_dir

        parent = parent_dir(current)
        if parent == current:
            break
        current = parent
    return current


def is_writable(path: str) -> bool:
    probe = nearest_existing(path)
    if not probe or not exists(probe):
        return False
    return os.access(api_path(probe), os.W_OK)


def ensure_writable_file(path: str) -> None:
    if os.name == "nt":
        from file_analyzer.core.platform.win.paths import clear_readonly

        clear_readonly(path)
        return
    mode = stat_path(path).st_mode
    os.chmod(api_path(path), mode | stat.S_IWRITE)


def _cross_device(exc: OSError) -> bool:
    if exc.errno == errno.EXDEV:
        return True
    winerror = getattr(exc, "winerror", None)
    return winerror == 17


def relocate(
    src: str,
    dst: str,
    *,
    expected_hash: str | None = None,
    overwrite: bool = False,
) -> None:
    """Move *src* to *dst*. A cross-volume move is copied, verified, then unlinked."""
    from file_analyzer.core.actions.errors import VerifyError
    from file_analyzer.core.actions.hashing import hash_file, hashes_equal
    from file_analyzer.core.actions.paths import parent_dir

    makedirs(parent_dir(dst))
    if overwrite and exists(dst):
        unlink(dst)
    elif exists(dst):
        raise FileExistsError(dst)
    copied = False
    try:
        os.rename(api_path(src), api_path(dst))
    except OSError as exc:
        if not _cross_device(exc):
            raise
        shutil.copy2(api_path(src), api_path(dst))
        copied = True
    if copied:
        if expected_hash is not None and not hashes_equal(hash_file(dst), expected_hash):
            unlink(dst)
            raise VerifyError(f"hash mismatch while copying {src}")
        if expected_hash is None and file_size(dst) != file_size(src):
            unlink(dst)
            raise OSError(errno.EIO, f"size changed while copying {src}")
        unlink(src)
        return
    if expected_hash is not None and not hashes_equal(hash_file(dst), expected_hash):
        try:
            os.rename(api_path(dst), api_path(src))
        except OSError:
            pass
        raise VerifyError(f"hash mismatch after moving {src}")


def iter_files(root: str) -> Iterator[str]:
    for dirpath, _dirnames, filenames in os.walk(api_path(root)):
        for name in filenames:
            yield os.path.join(dirpath, name)
