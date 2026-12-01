from __future__ import annotations

import sys
from pathlib import Path

import pytest

from file_analyzer.core.engine import ScanEngine

pytestmark = pytest.mark.skipif(sys.platform != "win32", reason="Windows only")


def test_recycle_bin_roundtrip(tmp_path: Path) -> None:
    from file_analyzer.core.platform.fsops import WindowsFsOps

    path = tmp_path / "to-recycle.txt"
    path.write_text("bye")
    fsops = WindowsFsOps()
    ticket = fsops.recycle(str(path))
    assert not path.exists()
    fsops.restore_from_recycle(str(path), ticket.deleted_at_unix)
    assert path.read_text() == "bye"


def test_unicode_and_persian_names(tmp_path: Path) -> None:
    data = b"same content " * 1000
    (tmp_path / "عکس.txt").write_bytes(data)
    (tmp_path / "sub").mkdir()
    (tmp_path / "sub" / "عکس (1).txt").write_bytes(data)
    result = ScanEngine().scan(str(tmp_path))
    assert len(result.groups) == 1
    assert len(result.groups[0].members) == 2
