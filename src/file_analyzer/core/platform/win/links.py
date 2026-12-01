"""Hardlinks, volume identity, and NTFS detection."""

from __future__ import annotations

import ctypes
import os
from ctypes import wintypes

from file_analyzer.core.platform.win.paths import (
    last_error,
    load_win_dll,
    normal_path,
    to_extended_path,
)


def _stat(path: str) -> os.stat_result:
    target = to_extended_path(path) if os.name == "nt" else path
    if os.path.exists(target):
        return os.stat(target)
    parent = os.path.dirname(normal_path(path) if os.name == "nt" else path) or target
    parent_api = to_extended_path(parent) if os.name == "nt" else parent
    return os.stat(parent_api)


def file_id(path: str) -> tuple[int, int]:
    target = to_extended_path(path) if os.name == "nt" else path
    info = os.stat(target)
    return int(info.st_dev), int(info.st_ino)


def same_volume(left: str, right: str) -> bool:
    left_norm = normal_path(left) if os.name == "nt" else os.path.abspath(left)
    right_norm = normal_path(right) if os.name == "nt" else os.path.abspath(right)
    left_drive = os.path.splitdrive(left_norm)[0]
    right_drive = os.path.splitdrive(right_norm)[0]
    if left_drive and right_drive and left_drive.casefold() != right_drive.casefold():
        return False
    return _stat(left).st_dev == _stat(right).st_dev


def create_hardlink(src: str, dst: str) -> None:
    """Create *dst* as another name for the existing file *src*."""
    if os.name != "nt":
        os.link(src, dst)
        return
    kernel = load_win_dll("kernel32")
    link = kernel.CreateHardLinkW
    link.argtypes = [wintypes.LPCWSTR, wintypes.LPCWSTR, ctypes.c_void_p]
    link.restype = wintypes.BOOL
    ok = link(to_extended_path(dst), to_extended_path(src), None)
    if not ok:
        err = last_error()
        raise OSError(err, f"CreateHardLinkW failed ({err})")


def volume_is_ntfs(path: str) -> bool:
    if os.name != "nt":
        return True
    kernel = load_win_dll("kernel32")
    get_root = kernel.GetVolumePathNameW
    get_root.argtypes = [wintypes.LPCWSTR, wintypes.LPWSTR, wintypes.DWORD]
    get_root.restype = wintypes.BOOL
    root = ctypes.create_unicode_buffer(260)
    probe = normal_path(path)
    if not get_root(probe, root, 260):
        err = last_error()
        raise OSError(err, f"GetVolumePathNameW failed ({err})")
    get_info = kernel.GetVolumeInformationW
    get_info.argtypes = [
        wintypes.LPCWSTR,
        wintypes.LPWSTR,
        wintypes.DWORD,
        ctypes.POINTER(wintypes.DWORD),
        ctypes.POINTER(wintypes.DWORD),
        ctypes.POINTER(wintypes.DWORD),
        wintypes.LPWSTR,
        wintypes.DWORD,
    ]
    get_info.restype = wintypes.BOOL
    fs_name = ctypes.create_unicode_buffer(64)
    ok = get_info(root, None, 0, None, None, None, fs_name, 64)
    if not ok:
        err = last_error()
        raise OSError(err, f"GetVolumeInformationW failed ({err})")
    return fs_name.value.upper() == "NTFS"
