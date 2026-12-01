"""Skip Windows platform tests on every other operating system."""

from __future__ import annotations

import sys

import pytest


def pytest_collection_modifyitems(items: list[pytest.Item]) -> None:
    skip = pytest.mark.skip(reason="Windows-only platform tests")
    for item in items:
        path = str(getattr(item, "path", ""))
        if f"{os_sep()}platform_win{os_sep()}" not in path:
            continue
        item.add_marker(pytest.mark.windows)
        if sys.platform != "win32":
            item.add_marker(skip)


def os_sep() -> str:
    import os

    return os.sep
