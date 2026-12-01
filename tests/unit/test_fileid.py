from __future__ import annotations

import os
from pathlib import Path

import pytest

from file_analyzer.core.platform.win.fileid import (
    extended_path,
    file_identity,
    file_ref_from_index,
    to_display_path,
    to_extended_unc,
)


def test_extended_unc_round_trip() -> None:
    assert to_extended_unc(r"C:\Photos\a.txt") == r"\\?\C:\Photos\a.txt"
    assert to_extended_unc(r"\\server\share\a.txt") == r"\\?\UNC\server\share\a.txt"
    assert to_extended_unc(r"\\?\C:\Photos\a.txt") == r"\\?\C:\Photos\a.txt"
    assert to_display_path(r"\\?\C:\Photos\a.txt") == r"C:\Photos\a.txt"
    assert to_display_path(r"\\?\UNC\server\share\a.txt") == r"\\server\share\a.txt"
    assert to_display_path("/tmp/a") == "/tmp/a"


def test_extended_path_is_identity_off_windows(tmp_path: Path) -> None:
    path = str(tmp_path / "a")
    if os.name != "nt":
        assert extended_path(path) == path


def test_file_ref_packing() -> None:
    assert file_ref_from_index(0, 5) == 5
    assert file_ref_from_index(1, 2) == (1 << 32) | 2
    assert file_ref_from_index(0xFFFFFFFF, 0xFFFFFFFF) == (1 << 64) - 1


def test_hardlink_identity(tmp_path: Path) -> None:
    original = tmp_path / "a.txt"
    original.write_text("same")
    linked = tmp_path / "b.txt"
    try:
        os.link(original, linked)
    except (OSError, NotImplementedError):
        pytest.skip("hardlinks not supported here")
    copy = tmp_path / "c.txt"
    copy.write_text("same")
    assert file_identity(str(original)) == file_identity(str(linked))
    assert file_identity(str(original)) != file_identity(str(copy))
