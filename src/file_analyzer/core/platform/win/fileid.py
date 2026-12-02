"""NTFS file identity and the ``\\\\?\\`` long-path prefix.

Python maps the volume serial to ``st_dev`` and the file index to ``st_ino``.
On Windows, ``GetFileInformationByHandle`` is only used when ``st_ino`` is 0
(some non-NTFS volumes). Opening every file during the walk would double the
metadata traffic, so the stat result is the fast path.
"""

from __future__ import annotations

import ctypes
import os
import sys
from ctypes import wintypes
from typing import cast

_FILE_ATTRIBUTE_REPARSE_POINT = 0x400
_FILE_SHARE_ALL = 0x00000001 | 0x00000002 | 0x00000004
_OPEN_EXISTING = 3
_GENERIC_READ = 0x80000000
_FILE_FLAG_BACKUP_SEMANTICS = 0x02000000


class _FileTime(ctypes.Structure):
    _fields_ = (
        ("dwLowDateTime", wintypes.DWORD),
        ("dwHighDateTime", wintypes.DWORD),
    )


class _ByHandleFileInformation(ctypes.Structure):
    _fields_ = (
        ("dwFileAttributes", wintypes.DWORD),
        ("ftCreationTime", _FileTime),
        ("ftLastAccessTime", _FileTime),
        ("ftLastWriteTime", _FileTime),
        ("dwVolumeSerialNumber", wintypes.DWORD),
        ("nFileSizeHigh", wintypes.DWORD),
        ("nFileSizeLow", wintypes.DWORD),
        ("nNumberOfLinks", wintypes.DWORD),
        ("nFileIndexHigh", wintypes.DWORD),
        ("nFileIndexLow", wintypes.DWORD),
    )


def file_ref_from_index(high: int, low: int) -> int:
    """Pack the NTFS file index from the high and low 32-bit halves."""
    return ((high & 0xFFFFFFFF) << 32) | (low & 0xFFFFFFFF)


def to_extended_unc(path: str) -> str:
    """Map an absolute Windows path to the ``\\\\?\\`` form. Pure string function."""
    if path.startswith("\\\\?\\"):
        return path
    normalized = path.replace("/", "\\")
    if normalized.startswith("\\\\"):
        return "\\\\?\\UNC\\" + normalized[2:].lstrip("\\")
    return "\\\\?\\" + normalized


def to_display_path(path: str) -> str:
    """Strip a ``\\\\?\\`` prefix so stored paths stay user-visible."""
    if path.startswith("\\\\?\\UNC\\"):
        return "\\\\" + path[8:]
    if path.startswith("\\\\?\\"):
        return path[4:]
    return path


def extended_path(path: str) -> str:
    """Return the path to pass to Win32 open/stat. Identity off Windows."""
    if sys.platform != "win32":
        return path
    return to_extended_unc(os.path.abspath(path))


def file_attrs(stat_result: os.stat_result) -> int:
    """Win32 file attributes when available, otherwise the POSIX mode bits."""
    if sys.platform == "win32":
        attributes = getattr(stat_result, "st_file_attributes", None)
        if isinstance(attributes, int):
            return attributes
    return int(stat_result.st_mode)


def is_reparse_attributes(stat_result: os.stat_result) -> bool:
    attributes = getattr(stat_result, "st_file_attributes", 0)
    return isinstance(attributes, int) and bool(attributes & _FILE_ATTRIBUTE_REPARSE_POINT)


def file_identity(path: str, stat_result: os.stat_result | None = None) -> tuple[int, int]:
    """Return ``(volume_id, file_ref)`` for ``path``.

    Hardlinks share this pair. A copied file does not, even when the bytes match.
    """
    if stat_result is None:
        stat_result = os.stat(extended_path(path), follow_symlinks=False)
    volume_id = int(stat_result.st_dev)
    file_ref = int(stat_result.st_ino)
    if sys.platform == "win32" and file_ref == 0:
        try:
            resolved = _win_file_id(path)
        except OSError:
            resolved = None
        if resolved is not None:
            return resolved
    return volume_id, file_ref


def _load_kernel32() -> ctypes.CDLL:
    """Load kernel32.

    PyInstaller replaces ``ctypes.CDLL`` with a subclass and leaves ``WinDLL``
    inheriting the original ``CDLL``. An ``isinstance`` check against the
    replaced ``CDLL`` is therefore false for a successfully loaded library,
    so the returned object is used as-is.
    """
    loader = getattr(ctypes, "WinDLL", None)
    if loader is None:
        raise OSError("kernel32 is not available")
    return cast(ctypes.CDLL, loader("kernel32", use_last_error=True))


def _win_file_id(path: str) -> tuple[int, int] | None:
    kernel32 = _load_kernel32()
    kernel32.CreateFileW.argtypes = (
        wintypes.LPCWSTR,
        wintypes.DWORD,
        wintypes.DWORD,
        ctypes.c_void_p,
        wintypes.DWORD,
        wintypes.DWORD,
        wintypes.HANDLE,
    )
    kernel32.CreateFileW.restype = wintypes.HANDLE
    kernel32.GetFileInformationByHandle.argtypes = (
        wintypes.HANDLE,
        ctypes.POINTER(_ByHandleFileInformation),
    )
    kernel32.GetFileInformationByHandle.restype = wintypes.BOOL
    kernel32.CloseHandle.argtypes = (wintypes.HANDLE,)
    kernel32.CloseHandle.restype = wintypes.BOOL
    handle = kernel32.CreateFileW(
        extended_path(path),
        _GENERIC_READ,
        _FILE_SHARE_ALL,
        None,
        _OPEN_EXISTING,
        _FILE_FLAG_BACKUP_SEMANTICS,
        None,
    )
    invalid = ctypes.c_void_p(-1).value
    if not handle or handle == invalid:
        return None
    try:
        info = _ByHandleFileInformation()
        if not kernel32.GetFileInformationByHandle(handle, ctypes.byref(info)):
            return None
        return (
            int(info.dwVolumeSerialNumber),
            file_ref_from_index(int(info.nFileIndexHigh), int(info.nFileIndexLow)),
        )
    finally:
        kernel32.CloseHandle(handle)
