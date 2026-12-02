"""Windows Credential Manager for the AI gateway key.

Import-safe on other platforms. ``CredWriteW`` / ``CredReadW`` / ``CredDeleteW``
run only when a method is called.
"""

from __future__ import annotations

import ctypes
import os
from ctypes import wintypes

from file_analyzer.core.platform.win.paths import last_error, load_win_dll

_CRED_TYPE_GENERIC = 1
_CRED_PERSIST_LOCAL_MACHINE = 2
_ERROR_NOT_FOUND = 1168
_USERNAME = "FileAnalyzer"


class _FILETIME(ctypes.Structure):
    _fields_ = [
        ("dwLowDateTime", wintypes.DWORD),
        ("dwHighDateTime", wintypes.DWORD),
    ]


class _CREDENTIALW(ctypes.Structure):
    _fields_ = [
        ("Flags", wintypes.DWORD),
        ("Type", wintypes.DWORD),
        ("TargetName", wintypes.LPWSTR),
        ("Comment", wintypes.LPWSTR),
        ("LastWritten", _FILETIME),
        ("CredentialBlobSize", wintypes.DWORD),
        ("CredentialBlob", ctypes.POINTER(ctypes.c_char)),
        ("Persist", wintypes.DWORD),
        ("AttributeCount", wintypes.DWORD),
        ("Attributes", ctypes.c_void_p),
        ("TargetAlias", wintypes.LPWSTR),
        ("UserName", wintypes.LPWSTR),
    ]


class CredentialError(OSError):
    def __init__(self, action: str, code: int) -> None:
        super().__init__(f"could not {action} the saved API key (winerror {code})")
        self.winerror = code


class WindowsCredentialStore:
    def load(self, target: str) -> str | None:
        if os.name != "nt":
            raise CredentialError("read", 0)
        api = _advapi32()
        found = ctypes.POINTER(_CREDENTIALW)()
        ok = bool(api.CredReadW(target, _CRED_TYPE_GENERIC, 0, ctypes.byref(found)))
        if not ok:
            code = last_error()
            if code == _ERROR_NOT_FOUND:
                return None
            raise CredentialError("read", code)
        try:
            cred = found.contents
            size = int(cred.CredentialBlobSize)
            if size <= 0 or not cred.CredentialBlob:
                return None
            raw = ctypes.string_at(cred.CredentialBlob, size)
        finally:
            api.CredFree(ctypes.cast(found, ctypes.c_void_p))
        return _decode_secret(raw)

    def save(self, target: str, secret: str) -> None:
        if os.name != "nt":
            raise CredentialError("save", 0)
        if secret == "":
            raise ValueError("refusing to store an empty API key")
        encoded = secret.encode("utf-16-le")
        blob = ctypes.create_string_buffer(encoded)
        cred = _CREDENTIALW()
        cred.Type = _CRED_TYPE_GENERIC
        cred.TargetName = target
        cred.CredentialBlobSize = len(encoded)
        cred.CredentialBlob = ctypes.cast(blob, ctypes.POINTER(ctypes.c_char))
        cred.Persist = _CRED_PERSIST_LOCAL_MACHINE
        cred.UserName = _USERNAME
        cred.AttributeCount = 0
        api = _advapi32()
        if not bool(api.CredWriteW(ctypes.byref(cred), 0)):
            raise CredentialError("save", last_error())

    def delete(self, target: str) -> None:
        if os.name != "nt":
            raise CredentialError("delete", 0)
        api = _advapi32()
        if bool(api.CredDeleteW(target, _CRED_TYPE_GENERIC, 0)):
            return
        code = last_error()
        if code == _ERROR_NOT_FOUND:
            return
        raise CredentialError("delete", code)


def _decode_secret(raw: bytes) -> str | None:
    if not raw:
        return None
    if len(raw) % 2 == 0:
        try:
            text = raw.decode("utf-16-le")
        except UnicodeDecodeError:
            text = ""
        if text:
            return text
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError:
        return None
    return text or None


def _advapi32() -> ctypes.CDLL:
    library = load_win_dll("advapi32")
    library.CredWriteW.argtypes = [ctypes.POINTER(_CREDENTIALW), wintypes.DWORD]
    library.CredWriteW.restype = wintypes.BOOL
    library.CredReadW.argtypes = [
        wintypes.LPCWSTR,
        wintypes.DWORD,
        wintypes.DWORD,
        ctypes.POINTER(ctypes.POINTER(_CREDENTIALW)),
    ]
    library.CredReadW.restype = wintypes.BOOL
    library.CredDeleteW.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD]
    library.CredDeleteW.restype = wintypes.BOOL
    library.CredFree.argtypes = [ctypes.c_void_p]
    library.CredFree.restype = None
    return library
