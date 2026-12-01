"""Real Recycle Bin, hardlink undo, long paths, Unicode names, and read-only files."""

from __future__ import annotations

import ctypes
import os
import sqlite3
import stat
import subprocess
import sys
import time
from pathlib import Path

import pytest

from file_analyzer.core.actions.executor import execute
from file_analyzer.core.actions.hashing import hash_file
from file_analyzer.core.actions.models import Member, MergeGroup, MergeOptions, OthersDisposition
from file_analyzer.core.actions.plan import build_merge_plan
from file_analyzer.core.actions.undo import undo_plan
from file_analyzer.core.platform.fsops import WindowsFsOps
from file_analyzer.core.platform.win.paths import to_extended_path
from file_analyzer.core.platform.win.restart_manager import RM_PROCESS_INFO

pytestmark = pytest.mark.windows

if sys.platform != "win32":
    pytest.skip("Windows-only platform tests", allow_module_level=True)


def test_recycle_bin_roundtrip(tmp_path: Path) -> None:
    path = tmp_path / "notes.txt"
    payload = "recycle-بین-باینری".encode()
    path.write_bytes(payload)
    fsops = WindowsFsOps()
    started = time.time()
    ticket = fsops.recycle(str(path))
    assert not path.exists()
    fsops.restore_from_recycle(str(path), min(ticket.deleted_at_unix, started))
    assert path.read_bytes() == payload


def test_hardlink_replace_and_undo(tmp_path: Path) -> None:
    work = tmp_path / "work"
    keeper = work / "keep.txt"
    copy = work / "copy.txt"
    payload = b"hardlink-bytes"
    members = (_write(keeper, payload, "keep"), _write(copy, payload, "remove"))
    before = {path.name: path.read_bytes() for path in (keeper, copy)}
    fsops = WindowsFsOps()
    assert fsops.file_id(str(keeper)) != fsops.file_id(str(copy))
    plan = build_merge_plan(
        [MergeGroup("g", members)],
        MergeOptions(others=OthersDisposition.HARDLINK),
        plan_id="winlink",
    )
    conn = sqlite3.connect(tmp_path / "plan.db")
    assert execute(conn, plan, fsops=fsops, logs_dir=str(tmp_path / "logs")).status == "completed"
    assert fsops.file_id(str(keeper)) == fsops.file_id(str(copy))
    assert copy.read_bytes() == payload
    assert (
        undo_plan(conn, "winlink", fsops=fsops, logs_dir=str(tmp_path / "logs")).status == "undone"
    )
    assert {path.name: path.read_bytes() for path in (keeper, copy)} == before
    assert fsops.file_id(str(keeper)) != fsops.file_id(str(copy))


def test_long_path_recycle_roundtrip(tmp_path: Path) -> None:
    current = tmp_path
    while len(str(current)) < 230:
        current = current / ("d" * 40)
        os.makedirs(to_extended_path(str(current)), exist_ok=True)
    path = current / "hello.txt"
    assert len(str(path)) > 260
    payload = b"long-path"
    with open(to_extended_path(str(path)), "wb") as handle:
        handle.write(payload)
    fsops = WindowsFsOps()
    ticket = fsops.recycle(str(path))
    assert not os.path.exists(to_extended_path(str(path)))
    fsops.restore_from_recycle(str(path), ticket.deleted_at_unix)
    with open(to_extended_path(str(path)), "rb") as handle:
        assert handle.read() == payload


def test_persian_filename_recycle_and_quarantine(tmp_path: Path) -> None:
    folder = tmp_path / "پوشه"
    path = folder / "گزارش نهایی.txt"
    payload = "سلام".encode()
    path.parent.mkdir()
    path.write_bytes(payload)
    fsops = WindowsFsOps()
    ticket = fsops.recycle(str(path))
    fsops.restore_from_recycle(str(path), ticket.deleted_at_unix)
    assert path.read_bytes() == payload

    keeper = _write(folder / "نگه.txt", payload, "keep")
    extra = _write(folder / "کپی.txt", payload, "remove")
    plan = build_merge_plan(
        [MergeGroup("g", (keeper, extra))],
        MergeOptions(others=OthersDisposition.QUARANTINE, quarantine_root=str(tmp_path / "q")),
        plan_id="fa",
    )
    conn = sqlite3.connect(tmp_path / "plan.db")
    assert execute(conn, plan, fsops=fsops, logs_dir=str(tmp_path / "logs")).status == "completed"
    assert undo_plan(conn, "fa", fsops=fsops, logs_dir=str(tmp_path / "logs")).status == "undone"
    assert (folder / "کپی.txt").read_bytes() == payload


def test_readonly_file_recycle_roundtrip(tmp_path: Path) -> None:
    path = tmp_path / "readonly.txt"
    payload = b"read-only"
    path.write_bytes(payload)
    os.chmod(path, stat.S_IREAD)
    fsops = WindowsFsOps()
    try:
        ticket = fsops.recycle(str(path))
        assert not path.exists()
        fsops.restore_from_recycle(str(path), ticket.deleted_at_unix)
        assert path.read_bytes() == payload
    finally:
        if path.exists():
            os.chmod(path, stat.S_IWRITE)


def test_restart_manager_sees_an_open_file(tmp_path: Path) -> None:
    assert ctypes.sizeof(RM_PROCESS_INFO) == 668
    path = tmp_path / "locked.bin"
    path.write_bytes(b"locked")
    fsops = WindowsFsOps()
    assert fsops.is_locked(str(path)) is False
    holder = (
        "import ctypes, sys, time\n"
        "from ctypes import wintypes\n"
        "kernel = ctypes.WinDLL('kernel32', use_last_error=True)\n"
        "kernel.CreateFileW.restype = wintypes.HANDLE\n"
        "handle = kernel.CreateFileW(sys.argv[1], 0x80000000, 0, None, 3, 0x80, None)\n"
        "invalid = int(wintypes.HANDLE(-1).value)\n"
        "if int(handle) == invalid:\n"
        "    raise SystemExit(ctypes.get_last_error())\n"
        "time.sleep(60)\n"
    )
    proc = subprocess.Popen([sys.executable, "-c", holder, str(path)])  # noqa: S603
    try:
        time.sleep(0.8)
        assert fsops.is_locked(str(path)) is True
    finally:
        proc.kill()
        proc.wait(timeout=10)


def _write(path: Path, payload: bytes, role: str) -> Member:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(payload)
    info = path.stat()
    if role not in ("keep", "remove", "undecided"):
        raise AssertionError(role)
    return Member(str(path), hash_file(str(path)), info.st_size, info.st_mtime_ns, role, False)
