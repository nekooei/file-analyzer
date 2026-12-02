"""API-key storage. Windows uses Credential Manager; other hosts keep a session copy."""

from __future__ import annotations

import sys
from typing import Protocol

AI_GATEWAY_TARGET = "FileAnalyzer/ai-gateway"


class CredentialStore(Protocol):
    def load(self, target: str) -> str | None: ...

    def save(self, target: str, secret: str) -> None: ...

    def delete(self, target: str) -> None: ...


class MemoryCredentialStore:
    """Process-local stand-in for tests and non-Windows hosts."""

    def __init__(self) -> None:
        self._items: dict[str, str] = {}

    def load(self, target: str) -> str | None:
        return self._items.get(target)

    def save(self, target: str, secret: str) -> None:
        self._items[target] = secret

    def delete(self, target: str) -> None:
        self._items.pop(target, None)


_SESSION = MemoryCredentialStore()


def open_credential_store() -> CredentialStore:
    if sys.platform == "win32":
        from file_analyzer.core.platform.win.credentials import WindowsCredentialStore

        return WindowsCredentialStore()
    return _SESSION


def store_secret(store: CredentialStore, target: str, secret: str) -> None:
    """Save *secret*, or delete *target* when *secret* is empty."""
    if secret == "":
        store.delete(target)
        return
    store.save(target, secret)
