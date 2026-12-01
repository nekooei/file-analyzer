"""Windows path prefixes and attributes. Import-safe on other platforms."""

from __future__ import annotations

import ctypes
import os
from ctypes import wintypes
from typing import cast

_INVALID_ATTRIBUTES = 0xFFFFFFFF
_FILE_ATTRIBUTE_READONLY = 0x1


def load_win_dll(name: str) -> ctypes.CDLL:
    if os.name != "nt":
        raise OSError(f"{name} is only available on Windows")
    library = getattr(ctypes, "WinDLL")(name, use_last_error=True)  # noqa: B009
    return cast(ctypes.CDLL, library)


def last_error() -> int:
    value = getattr(ctypes, "get_last_error")()  # noqa: B009
    if isinstance(value, int):
        return value
    return 0


def to_extended_path(path: str) -> str:
    """``\\\\?\\`` form so Win32 and Python accept paths past MAX_PATH."""
    if os.name != "nt":
        return path
    raw = os.fspath(path)
    if raw.startswith("\\\\?\\"):
        return raw
    normalized = raw.replace("/", "\\")
    if normalized.startswith("\\\\"):
        return "\\\\?\\UNC\\" + normalized[2:]
    if not (len(normalized) >= 2 and normalized[1] == ":" and normalized[2:3] == "\\"):
        normalized = os.path.abspath(normalized)
    return "\\\\?\\" + normalized


def normal_path(path: str) -> str:
    """Absolute path without the ``\\\\?\\`` prefix."""
    raw = os.fspath(path).replace("/", "\\")
    if raw.startswith("\\\\?\\UNC\\"):
        raw = "\\\\" + raw[8:]
    elif raw.startswith("\\\\?\\"):
        raw = raw[4:]
    if len(raw) >= 2 and raw[1] == ":" and raw[2:3] == "\\":
        return raw
    if raw.startswith("\\\\"):
        return raw
    return os.path.abspath(raw)


def clear_readonly(path: str) -> None:
    if os.name != "nt":
        return
    kernel = load_win_dll("kernel32")
    get_attr = kernel.GetFileAttributesW
    get_attr.argtypes = [wintypes.LPCWSTR]
    get_attr.restype = wintypes.DWORD
    set_attr = kernel.SetFileAttributesW
    set_attr.argtypes = [wintypes.LPCWSTR, wintypes.DWORD]
    set_attr.restype = wintypes.BOOL
    extended = to_extended_path(path)
    attrs = int(get_attr(extended))
    if attrs == _INVALID_ATTRIBUTES or not attrs & _FILE_ATTRIBUTE_READONLY:
        return
    if not set_attr(extended, attrs & ~_FILE_ATTRIBUTE_READONLY):
        err = last_error()
        raise OSError(err, f"SetFileAttributesW failed ({err})")
