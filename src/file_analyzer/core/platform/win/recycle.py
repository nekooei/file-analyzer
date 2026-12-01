"""Recycle Bin send and restore.

``$I`` v1 (Vista through 8.1) is a 544-byte record: version, size, FILETIME,
then a 260-wchar UTF-16LE path. ``$I`` v2 (Windows 10 and later) stores the
path length in UTF-16 code units, including the trailing NUL, at offset 24.
Restore scans ``<drive>\\$Recycle.Bin\\<SID>\\$I*`` and moves the matching
``$R*`` file back.

Short paths go through ``SHFileOperationW`` with
``FOF_ALLOWUNDO | FOF_NOCONFIRMATION | FOF_NOERRORUI | FOF_SILENT``.
``SHFileOperationW`` rejects paths at MAX_PATH, so longer paths are written
into the same ``$I``/``$R`` pair directly.
"""

from __future__ import annotations

import ctypes
import os
import secrets
import struct
import time
from ctypes import wintypes
from dataclasses import dataclass

from file_analyzer.core.actions.errors import RecycleError
from file_analyzer.core.platform.win.paths import (
    last_error,
    load_win_dll,
    normal_path,
    to_extended_path,
)

_FILETIME_EPOCH = 11644473600
_FO_DELETE = 3
_FOF_SILENT = 0x0004
_FOF_NOCONFIRMATION = 0x0010
_FOF_ALLOWUNDO = 0x0040
_FOF_NOERRORUI = 0x0400
_MOVEFILE_WRITE_THROUGH = 0x00000008
_NAME_ALPHABET = "ABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789"
_TOKEN_QUERY = 0x0008
_TOKEN_USER = 1


@dataclass(frozen=True, slots=True)
class IRecord:
    version: int
    size: int
    filetime: int
    original_path: str

    @property
    def deleted_at_unix(self) -> float:
        return filetime_to_unix(self.filetime)


def unix_to_filetime(timestamp: float) -> int:
    return int((timestamp + _FILETIME_EPOCH) * 10_000_000)


def filetime_to_unix(filetime: int) -> float:
    return (filetime / 10_000_000) - _FILETIME_EPOCH


def encode_i_file(original_path: str, size: int, filetime: int, *, version: int = 2) -> bytes:
    encoded = original_path.encode("utf-16le") + b"\x00\x00"
    if version == 1:
        if len(encoded) > 520:
            raise ValueError("path exceeds the $I v1 MAX_PATH buffer")
        padded = encoded + b"\x00" * (520 - len(encoded))
        return struct.pack("<QQQ", 1, size, filetime) + padded
    if version != 2:
        raise ValueError(f"unsupported $I version {version}")
    chars = len(encoded) // 2
    return struct.pack("<QQQI", 2, size, filetime, chars) + encoded


def parse_i_file(data: bytes) -> IRecord:
    if len(data) < 24:
        raise ValueError("truncated $I header")
    version, size, filetime = struct.unpack_from("<QQQ", data, 0)
    if version == 1:
        path = _decode_utf16_z(data[24 : 24 + 520])
    elif version == 2:
        if len(data) < 28:
            raise ValueError("truncated $I v2 header")
        count = struct.unpack_from("<I", data, 24)[0]
        rest = data[28:]
        if count > 0 and count * 2 <= len(rest):
            raw = rest[: count * 2]
        elif count > 0 and count <= len(rest):
            raw = rest[:count]
        else:
            raw = rest
        path = _decode_utf16_z(raw)
    else:
        raise ValueError(f"unsupported $I version {version}")
    if not path:
        raise ValueError("empty $I path")
    return IRecord(version=int(version), size=int(size), filetime=int(filetime), original_path=path)


def recycle_to_bin(path: str) -> tuple[float, int, str | None]:
    """Move *path* into the Recycle Bin. Returns ``(deleted_at, size, storage)``."""
    if os.name != "nt":
        raise RecycleError("the Recycle Bin is only available on Windows")
    normal = normal_path(path)
    extended = to_extended_path(normal)
    if not os.path.isfile(extended):
        raise RecycleError(f"file not found: {normal}")
    size = os.path.getsize(extended)
    started = time.time()
    if len(normal) < 260:
        try:
            _shell_recycle(normal)
        except RecycleError:
            if not os.path.exists(extended):
                return started, size, None
        else:
            if os.path.exists(extended):
                raise RecycleError("SHFileOperationW left the file in place")
            return time.time(), size, None
    return _manual_recycle(normal, size, started)


def restore_from_bin(original_path: str, deleted_after: float) -> None:
    if os.name != "nt":
        raise RecycleError("the Recycle Bin is only available on Windows")
    normal = normal_path(original_path)
    if os.path.exists(to_extended_path(normal)):
        raise RecycleError(f"restore destination already exists: {normal}")
    bin_dir = _bin_dir(normal)
    match = _find_match(bin_dir, normal, deleted_after)
    if match is None:
        raise RecycleError(f"no Recycle Bin record for {normal}")
    i_path, r_path = match
    parent = os.path.dirname(normal)
    if parent:
        os.makedirs(to_extended_path(parent), exist_ok=True)
    if not _move_file(r_path, normal):
        err = last_error()
        raise RecycleError(f"could not restore {normal} (winerror {err})")
    try:
        os.remove(to_extended_path(i_path))
    except OSError as exc:
        raise RecycleError(f"restored {normal} but could not remove {i_path}") from exc


class SHFILEOPSTRUCTW(ctypes.Structure):
    _fields_ = [
        ("hwnd", wintypes.HWND),
        ("wFunc", wintypes.UINT),
        ("pFrom", wintypes.LPCWSTR),
        ("pTo", wintypes.LPCWSTR),
        ("fFlags", wintypes.WORD),
        ("fAnyOperationsAborted", wintypes.BOOL),
        ("hNameMappings", ctypes.c_void_p),
        ("lpszProgressTitle", wintypes.LPCWSTR),
    ]


def _decode_utf16_z(raw: bytes) -> str:
    if len(raw) % 2 == 1:
        raw = raw[:-1]
    cut = len(raw)
    for index in range(0, len(raw) - 1, 2):
        if raw[index] == 0 and raw[index + 1] == 0:
            cut = index
            break
    if cut == 0:
        return ""
    return raw[:cut].decode("utf-16le")


def _shell_recycle(path: str) -> None:
    buffer = ctypes.create_unicode_buffer(path, len(path) + 2)
    op = SHFILEOPSTRUCTW()
    op.wFunc = _FO_DELETE
    op.pFrom = ctypes.cast(buffer, wintypes.LPCWSTR)
    op.fFlags = _FOF_SILENT | _FOF_NOCONFIRMATION | _FOF_ALLOWUNDO | _FOF_NOERRORUI
    shell = load_win_dll("shell32")
    operation = shell.SHFileOperationW
    operation.argtypes = [ctypes.POINTER(SHFILEOPSTRUCTW)]
    operation.restype = ctypes.c_int
    result = int(operation(ctypes.byref(op)))
    if result != 0 or bool(op.fAnyOperationsAborted):
        raise RecycleError(f"SHFileOperationW failed with code {result}")


def _manual_recycle(path: str, size: int, started: float) -> tuple[float, int, str | None]:
    bin_dir = _bin_dir(path)
    os.makedirs(to_extended_path(bin_dir), exist_ok=True)
    i_name, r_name = _allocate_names(bin_dir, _extension(path))
    i_path = bin_dir + "\\" + i_name
    r_path = bin_dir + "\\" + r_name
    deleted = time.time()
    payload = encode_i_file(path, size, unix_to_filetime(deleted), version=2)
    i_extended = to_extended_path(i_path)
    with open(i_extended, "wb") as handle:
        handle.write(payload)
        handle.flush()
        os.fsync(handle.fileno())
    if not _move_file(path, r_path):
        err = last_error()
        try:
            os.remove(i_extended)
        except OSError:
            pass
        raise RecycleError(f"could not move {path} into the Recycle Bin (winerror {err})")
    return max(started, deleted), size, r_path


def _bin_dir(path: str) -> str:
    return _drive_root(path) + "$Recycle.Bin\\" + current_user_sid()


def _drive_root(path: str) -> str:
    normal = normal_path(path)
    if len(normal) >= 2 and normal[1] == ":":
        return normal[:2] + "\\"
    if normal.startswith("\\\\"):
        parts = [part for part in normal.split("\\") if part]
        if len(parts) >= 2:
            return "\\\\" + parts[0] + "\\" + parts[1] + "\\"
    raise RecycleError(f"no volume for {path}")


def _extension(path: str) -> str:
    base = os.path.basename(normal_path(path))
    dot = base.rfind(".")
    if dot <= 0:
        return ""
    ext = base[dot:]
    if len(ext) > 32:
        return ""
    return ext


def _allocate_names(bin_dir: str, ext: str) -> tuple[str, str]:
    for _ in range(50):
        suffix = "".join(secrets.choice(_NAME_ALPHABET) for _ in range(6))
        i_name = f"$I{suffix}{ext}"
        r_name = f"$R{suffix}{ext}"
        if not os.path.exists(to_extended_path(bin_dir + "\\" + i_name)) and not os.path.exists(
            to_extended_path(bin_dir + "\\" + r_name)
        ):
            return i_name, r_name
    raise RecycleError("could not allocate a Recycle Bin name")


def _move_file(src: str, dst: str) -> bool:
    kernel = load_win_dll("kernel32")
    move = kernel.MoveFileExW
    move.argtypes = [wintypes.LPCWSTR, wintypes.LPCWSTR, wintypes.DWORD]
    move.restype = wintypes.BOOL
    return bool(move(to_extended_path(src), to_extended_path(dst), _MOVEFILE_WRITE_THROUGH))


def _find_match(bin_dir: str, original: str, deleted_after: float) -> tuple[str, str] | None:
    threshold = deleted_after - 5.0
    best: tuple[float, str, str] | None = None
    try:
        entries = list(os.scandir(to_extended_path(bin_dir)))
    except FileNotFoundError:
        return None
    except OSError as exc:
        raise RecycleError(f"cannot read the Recycle Bin: {exc}") from exc
    for entry in entries:
        if not entry.name.startswith("$I"):
            continue
        i_path = bin_dir + "\\" + entry.name
        try:
            with open(to_extended_path(i_path), "rb") as handle:
                record = parse_i_file(handle.read())
        except (OSError, ValueError):
            continue
        if not _same_path(record.original_path, original):
            continue
        deleted = record.deleted_at_unix
        if deleted < threshold:
            continue
        r_path = bin_dir + "\\$R" + entry.name[2:]
        if not os.path.exists(to_extended_path(r_path)):
            continue
        distance = abs(deleted - deleted_after)
        if best is None or distance < best[0]:
            best = (distance, i_path, r_path)
    if best is None:
        return None
    return best[1], best[2]


def _same_path(left: str, right: str) -> bool:
    return os.path.normcase(os.path.normpath(left)) == os.path.normcase(os.path.normpath(right))


def current_user_sid() -> str:
    kernel = load_win_dll("kernel32")
    advapi = load_win_dll("advapi32")
    kernel.GetCurrentProcess.restype = wintypes.HANDLE
    kernel.CloseHandle.argtypes = [wintypes.HANDLE]
    kernel.CloseHandle.restype = wintypes.BOOL
    kernel.LocalFree.argtypes = [ctypes.c_void_p]
    kernel.LocalFree.restype = ctypes.c_void_p
    advapi.OpenProcessToken.argtypes = [
        wintypes.HANDLE,
        wintypes.DWORD,
        ctypes.POINTER(wintypes.HANDLE),
    ]
    advapi.OpenProcessToken.restype = wintypes.BOOL
    token = wintypes.HANDLE()
    if not advapi.OpenProcessToken(kernel.GetCurrentProcess(), _TOKEN_QUERY, ctypes.byref(token)):
        err = last_error()
        raise RecycleError(f"OpenProcessToken failed ({err})")
    try:
        advapi.GetTokenInformation.argtypes = [
            wintypes.HANDLE,
            wintypes.DWORD,
            ctypes.c_void_p,
            wintypes.DWORD,
            ctypes.POINTER(wintypes.DWORD),
        ]
        advapi.GetTokenInformation.restype = wintypes.BOOL
        needed = wintypes.DWORD(0)
        advapi.GetTokenInformation(token, _TOKEN_USER, None, 0, ctypes.byref(needed))
        if needed.value <= 0:
            raise RecycleError("GetTokenInformation returned an empty buffer")
        buf = ctypes.create_string_buffer(needed.value)
        if not advapi.GetTokenInformation(
            token, _TOKEN_USER, buf, needed.value, ctypes.byref(needed)
        ):
            err = last_error()
            raise RecycleError(f"GetTokenInformation failed ({err})")
        sid_ptr = ctypes.cast(buf, ctypes.POINTER(ctypes.c_void_p))[0]
        advapi.ConvertSidToStringSidW.argtypes = [
            ctypes.c_void_p,
            ctypes.POINTER(ctypes.c_wchar_p),
        ]
        advapi.ConvertSidToStringSidW.restype = wintypes.BOOL
        rendered = ctypes.c_wchar_p()
        if not advapi.ConvertSidToStringSidW(sid_ptr, ctypes.byref(rendered)):
            err = last_error()
            raise RecycleError(f"ConvertSidToStringSidW failed ({err})")
        try:
            value = rendered.value
        finally:
            if rendered:
                kernel.LocalFree(rendered)
        if not value:
            raise RecycleError("the current user SID was empty")
        return value
    finally:
        kernel.CloseHandle(token)
