"""Disk media detection and the matching reader count.

Windows: ``IOCTL_STORAGE_QUERY_PROPERTY`` / ``StorageDeviceSeekPenaltyProperty``.
A seek penalty means spinning media. Everywhere else the result is ``unknown``
and the caller should pass an override.
"""

from __future__ import annotations

import ctypes
import os
import sys
from ctypes import wintypes
from typing import Literal

MediaKind = Literal["hdd", "ssd", "unknown"]

HDD_WORKERS = 1
SSD_WORKERS_MIN = 4
SSD_WORKERS_MAX = 16
UNKNOWN_WORKERS = 2

# CTL_CODE(IOCTL_STORAGE_BASE, 0x0500, METHOD_BUFFERED, FILE_ANY_ACCESS)
_IOCTL_STORAGE_QUERY_PROPERTY = 0x002D1408
_STORAGE_DEVICE_SEEK_PENALTY = 7
_PROPERTY_STANDARD_QUERY = 0
_GENERIC_READ = 0x80000000
_FILE_SHARE_READ_WRITE = 0x00000001 | 0x00000002
_OPEN_EXISTING = 3


class _StoragePropertyQuery(ctypes.Structure):
    _fields_ = (
        ("PropertyId", ctypes.c_int),
        ("QueryType", ctypes.c_int),
        ("AdditionalParameters", ctypes.c_byte * 1),
    )


class _DeviceSeekPenaltyDescriptor(ctypes.Structure):
    _fields_ = (
        ("Version", wintypes.DWORD),
        ("Size", wintypes.DWORD),
        ("IncursSeekPenalty", wintypes.BOOLEAN),
    )


def media_from_seek_penalty(incurs_seek_penalty: bool | None) -> MediaKind:
    if incurs_seek_penalty is None:
        return "unknown"
    return "hdd" if incurs_seek_penalty else "ssd"


def default_workers(media: str, *, cpu_count: int | None = None) -> int:
    """HDD stays at one reader. SSD scales with CPUs, clamped to 4..16."""
    if media == "hdd":
        return HDD_WORKERS
    if media == "ssd":
        cpus = cpu_count if cpu_count is not None else (os.cpu_count() or SSD_WORKERS_MIN)
        return min(SSD_WORKERS_MAX, max(SSD_WORKERS_MIN, cpus))
    return UNKNOWN_WORKERS


def detect_media_type(path: str) -> MediaKind:
    """Return ``hdd``, ``ssd``, or ``unknown`` for the volume that holds ``path``."""
    if sys.platform != "win32":
        return "unknown"
    try:
        penalty = _windows_seek_penalty(os.path.abspath(path))
    except OSError:
        return "unknown"
    return media_from_seek_penalty(penalty)


def _load_kernel32() -> ctypes.CDLL:
    # WinDLL exists only in the Windows ctypes build; the Linux stub omits it.
    loader = getattr(ctypes, "WinDLL")  # noqa: B009
    loaded = loader("kernel32", use_last_error=True)
    if not isinstance(loaded, ctypes.CDLL):
        raise OSError("kernel32 is not available")
    return loaded


def _last_error() -> int:
    getter = getattr(ctypes, "get_last_error")  # noqa: B009
    code = getter()
    if isinstance(code, bool) or not isinstance(code, int):
        return 0
    return code


def _windows_seek_penalty(path: str) -> bool | None:
    kernel32 = _load_kernel32()
    kernel32.GetVolumePathNameW.argtypes = (
        wintypes.LPCWSTR,
        wintypes.LPWSTR,
        wintypes.DWORD,
    )
    kernel32.GetVolumePathNameW.restype = wintypes.BOOL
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
    kernel32.DeviceIoControl.argtypes = (
        wintypes.HANDLE,
        wintypes.DWORD,
        ctypes.c_void_p,
        wintypes.DWORD,
        ctypes.c_void_p,
        wintypes.DWORD,
        ctypes.POINTER(wintypes.DWORD),
        ctypes.c_void_p,
    )
    kernel32.DeviceIoControl.restype = wintypes.BOOL
    kernel32.CloseHandle.argtypes = (wintypes.HANDLE,)
    kernel32.CloseHandle.restype = wintypes.BOOL

    root = ctypes.create_unicode_buffer(32768)
    if not kernel32.GetVolumePathNameW(path, root, len(root)):
        raise OSError(_last_error(), "GetVolumePathNameW failed")
    device = "\\\\.\\" + root.value.rstrip("\\")
    handle = kernel32.CreateFileW(
        device,
        _GENERIC_READ,
        _FILE_SHARE_READ_WRITE,
        None,
        _OPEN_EXISTING,
        0,
        None,
    )
    invalid = ctypes.c_void_p(-1).value
    if not handle or handle == invalid:
        raise OSError(_last_error(), f"CreateFileW failed for {device}")
    try:
        query = _StoragePropertyQuery()
        query.PropertyId = _STORAGE_DEVICE_SEEK_PENALTY
        query.QueryType = _PROPERTY_STANDARD_QUERY
        descriptor = _DeviceSeekPenaltyDescriptor()
        returned = wintypes.DWORD(0)
        ok = kernel32.DeviceIoControl(
            handle,
            _IOCTL_STORAGE_QUERY_PROPERTY,
            ctypes.byref(query),
            ctypes.sizeof(query),
            ctypes.byref(descriptor),
            ctypes.sizeof(descriptor),
            ctypes.byref(returned),
            None,
        )
        if not ok:
            raise OSError(_last_error(), "IOCTL_STORAGE_QUERY_PROPERTY failed")
        return bool(descriptor.IncursSeekPenalty)
    finally:
        kernel32.CloseHandle(handle)
