from __future__ import annotations

import os
from pathlib import Path

from file_analyzer.core.platform.win.fileid import (
    extended_path,
    file_identity,
    file_ref_from_index,
    to_display_path,
    to_extended_unc,
)
from file_analyzer.core.platform.win.media_type import (
    default_workers,
    detect_media_type,
    media_from_seek_penalty,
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
    os.link(original, linked)
    copy = tmp_path / "c.txt"
    copy.write_text("same")
    assert file_identity(str(original)) == file_identity(str(linked))
    assert file_identity(str(original)) != file_identity(str(copy))


def test_media_type_mapping() -> None:
    assert media_from_seek_penalty(True) == "hdd"
    assert media_from_seek_penalty(False) == "ssd"
    assert media_from_seek_penalty(None) == "unknown"
    assert default_workers("hdd") == 1
    assert default_workers("unknown") == 2
    assert default_workers("ssd", cpu_count=2) == 4
    assert default_workers("ssd", cpu_count=8) == 8
    assert default_workers("ssd", cpu_count=64) == 16
    if os.name != "nt":
        assert detect_media_type("/tmp") == "unknown"
