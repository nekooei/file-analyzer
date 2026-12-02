"""Windows Credential Manager round-trip. The target name is unique and deleted."""

from __future__ import annotations

import sys
import uuid

import pytest

pytestmark = pytest.mark.windows

if sys.platform != "win32":
    pytest.skip("Windows-only platform tests", allow_module_level=True)

from file_analyzer.core.platform.win.credentials import WindowsCredentialStore  # noqa: E402


def test_credential_manager_roundtrip() -> None:
    target = f"FileAnalyzer/ai-gateway-test-{uuid.uuid4().hex}"
    store = WindowsCredentialStore()
    secret = "test-secret-value"
    try:
        store.delete(target)
        assert store.load(target) is None
        store.save(target, secret)
        assert store.load(target) == secret
        store.delete(target)
        assert store.load(target) is None
    finally:
        store.delete(target)
