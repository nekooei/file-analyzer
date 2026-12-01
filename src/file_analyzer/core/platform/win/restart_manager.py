"""Locked-file check through the Restart Manager API.

``RM_PROCESS_INFO`` is 668 bytes on Windows (pid at 0, application name at 12).
``is_locked`` only probes ``RmGetList`` with a null application buffer, so a
layout mismatch cannot overrun the process. Name lookup is skipped when the
local struct size is not 668.
"""

from __future__ import annotations

import ctypes
import os
from ctypes import wintypes

from file_analyzer.core.platform.win.paths import load_win_dll, normal_path, to_extended_path

_ERROR_MORE_DATA = 234
_CCH_RM_SESSION_KEY = 32
_CCH_RM_MAX_APP_NAME = 255
_CCH_RM_MAX_SVC_NAME = 63
_EXPECTED_INFO_SIZE = 668


class _Filetime(ctypes.Structure):
    _fields_ = [
        ("dwLowDateTime", wintypes.DWORD),
        ("dwHighDateTime", wintypes.DWORD),
    ]


class RM_UNIQUE_PROCESS(ctypes.Structure):  # noqa: N801
    _fields_ = [
        ("dwProcessId", wintypes.DWORD),
        ("ProcessStartTime", _Filetime),
    ]


class RM_PROCESS_INFO(ctypes.Structure):  # noqa: N801
    _fields_ = [
        ("Process", RM_UNIQUE_PROCESS),
        ("strAppName", wintypes.WCHAR * (_CCH_RM_MAX_APP_NAME + 1)),
        ("strServiceShortName", wintypes.WCHAR * (_CCH_RM_MAX_SVC_NAME + 1)),
        ("ApplicationType", wintypes.DWORD),
        ("AppStatus", wintypes.DWORD),
        ("TSSessionId", wintypes.DWORD),
        ("bRestartable", wintypes.BOOL),
    ]


def is_locked(path: str) -> bool:
    if os.name != "nt":
        return False
    try:
        return _lock_count(path) > 0
    except OSError:
        return False


def locking_processes(path: str) -> list[str]:
    """Application names Restart Manager reports for *path*."""
    if os.name != "nt":
        return []
    count = _lock_count(path)
    if count <= 0:
        return []
    if ctypes.sizeof(RM_PROCESS_INFO) != _EXPECTED_INFO_SIZE:
        return ["locked"]
    return _read_names(path, count) or ["locked"]


def _rm_path(path: str) -> str:
    """Restart Manager rejects some ``\\\\?\\`` paths that are otherwise short."""
    normal = normal_path(path)
    if len(normal) < 260:
        return normal
    return to_extended_path(normal)


class _LiveSession:
    def __init__(self, dll: ctypes.CDLL, session: int, kept: object) -> None:
        self.dll = dll
        self.session = session
        self.kept = kept


def _session(path: str) -> _LiveSession:
    dll = load_win_dll("rstrtmgr")
    start = dll.RmStartSession
    start.argtypes = [ctypes.POINTER(wintypes.DWORD), wintypes.DWORD, wintypes.LPWSTR]
    start.restype = wintypes.DWORD
    end = dll.RmEndSession
    end.argtypes = [wintypes.DWORD]
    end.restype = wintypes.DWORD
    register = dll.RmRegisterResources
    register.argtypes = [
        wintypes.DWORD,
        wintypes.UINT,
        ctypes.POINTER(wintypes.LPCWSTR),
        wintypes.UINT,
        ctypes.c_void_p,
        wintypes.UINT,
        ctypes.c_void_p,
    ]
    register.restype = wintypes.DWORD
    session = wintypes.DWORD()
    key = ctypes.create_unicode_buffer(_CCH_RM_SESSION_KEY + 1)
    err = int(start(ctypes.byref(session), 0, ctypes.cast(key, wintypes.LPWSTR)))
    if err != 0:
        raise OSError(err, f"RmStartSession failed ({err})")
    path_buf = ctypes.create_unicode_buffer(_rm_path(path))
    files = (wintypes.LPCWSTR * 1)()
    files[0] = ctypes.cast(path_buf, wintypes.LPCWSTR)
    try:
        reg_err = int(register(session.value, 1, files, 0, None, 0, None))
    except OSError:
        end(session.value)
        raise
    if reg_err != 0:
        end(session.value)
        raise OSError(reg_err, f"RmRegisterResources failed ({reg_err})")
    return _LiveSession(dll, int(session.value), (path_buf, files, key))


def _lock_count(path: str) -> int:
    live = _session(path)
    dll = live.dll
    session = live.session
    try:
        needed = wintypes.UINT(0)
        count = wintypes.UINT(0)
        reasons = wintypes.DWORD(0)
        probe = dll.RmGetList
        probe.argtypes = [
            wintypes.DWORD,
            ctypes.POINTER(wintypes.UINT),
            ctypes.POINTER(wintypes.UINT),
            ctypes.c_void_p,
            ctypes.POINTER(wintypes.DWORD),
        ]
        probe.restype = wintypes.DWORD
        err = int(
            probe(session, ctypes.byref(needed), ctypes.byref(count), None, ctypes.byref(reasons))
        )
        if err not in (0, _ERROR_MORE_DATA):
            raise OSError(err, f"RmGetList failed ({err})")
        return int(needed.value)
    finally:
        dll.RmEndSession(session)


def _read_names(path: str, needed_count: int) -> list[str]:
    live = _session(path)
    dll = live.dll
    session = live.session
    try:
        needed = wintypes.UINT(needed_count)
        count = wintypes.UINT(needed_count)
        reasons = wintypes.DWORD(0)
        infos = (RM_PROCESS_INFO * needed_count)()
        query = dll.RmGetList
        query.argtypes = [
            wintypes.DWORD,
            ctypes.POINTER(wintypes.UINT),
            ctypes.POINTER(wintypes.UINT),
            ctypes.POINTER(RM_PROCESS_INFO),
            ctypes.POINTER(wintypes.DWORD),
        ]
        query.restype = wintypes.DWORD
        err = int(
            query(session, ctypes.byref(needed), ctypes.byref(count), infos, ctypes.byref(reasons))
        )
        if err != 0:
            raise OSError(err, f"RmGetList failed ({err})")
        names: list[str] = []
        for index in range(int(count.value)):
            name = str(infos[index].strAppName).split("\x00", 1)[0]
            if name:
                names.append(name)
        return names
    finally:
        dll.RmEndSession(session)
