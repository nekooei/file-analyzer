"""Execute and undo on a temp tree until every path and byte matches."""

from __future__ import annotations

import sqlite3
from pathlib import Path
from typing import Literal

from file_analyzer.core.actions.executor import CancelToken, Progress, execute
from file_analyzer.core.actions.hashing import hash_file
from file_analyzer.core.actions.models import (
    KeepLocation,
    Member,
    MergeGroup,
    MergeOptions,
    OthersDisposition,
)
from file_analyzer.core.actions.plan import build_merge_plan
from file_analyzer.core.actions.undo import undo_plan
from file_analyzer.core.platform.fsops import FsOps, PosixFsOps

Role = Literal["keep", "remove"]


def test_quarantine_recycle_and_hardlink_roundtrip(tmp_path: Path) -> None:
    fsops = PosixFsOps(trash_root=str(tmp_path / "trash"))
    _assert_roundtrip(tmp_path / "quarantine", fsops, OthersDisposition.QUARANTINE)
    _assert_roundtrip(tmp_path / "recycle", fsops, OthersDisposition.RECYCLE)
    _assert_hardlink(tmp_path / "hardlink", fsops)


def test_preferred_folder_roundtrip(tmp_path: Path) -> None:
    root = tmp_path / "case"
    downloads = root / "work" / "downloads" / "good.txt"
    photos = root / "work" / "photos" / "good.txt"
    keeper = _write(downloads, b"healthy-bytes", "keep")
    damaged = _write(photos, b"damaged-byte", "remove", corrupt=True)
    before = _snapshot(root / "work")
    plan = build_merge_plan(
        [MergeGroup("g", (keeper, damaged))],
        MergeOptions(
            keep_location=KeepLocation.PREFERRED_FOLDER,
            preferred_folder=str(root / "work" / "photos"),
            others=OthersDisposition.QUARANTINE,
            quarantine_root=str(root / "q"),
        ),
        plan_id="pref",
    )
    fsops = PosixFsOps(trash_root=str(root / "trash"))
    conn = sqlite3.connect(root / "plan.db")
    assert execute(conn, plan, fsops=fsops, logs_dir=str(root / "logs")).status == "completed"
    assert photos.read_bytes() == b"healthy-bytes"
    assert not downloads.exists()
    assert undo_plan(conn, "pref", fsops=fsops, logs_dir=str(root / "logs")).status == "undone"
    assert _snapshot(root / "work") == before


def test_cancel_after_first_op_then_undo(tmp_path: Path) -> None:
    root = tmp_path / "cancel"
    work = root / "work"
    members = (
        _write(work / "keep.txt", b"alpha", "keep"),
        _write(work / "copy1.txt", b"alpha", "remove"),
        _write(work / "copy2.txt", b"alpha", "remove"),
    )
    before = _snapshot(work)
    plan = build_merge_plan(
        [MergeGroup("g", members)],
        MergeOptions(others=OthersDisposition.QUARANTINE, quarantine_root=str(root / "q")),
        plan_id="cancel",
    )
    token = CancelToken()

    def _stop(progress: Progress) -> None:
        if progress.completed >= 1:
            token.cancel()

    fsops = PosixFsOps(trash_root=str(root / "trash"))
    conn = sqlite3.connect(root / "plan.db")
    result = execute(
        conn,
        plan,
        fsops=fsops,
        logs_dir=str(root / "logs"),
        progress=_stop,
        progress_interval=0,
        cancel=token,
    )
    assert result.status == "cancelled"
    assert result.completed == 1
    assert undo_plan(conn, "cancel", fsops=fsops, logs_dir=str(root / "logs")).status == "undone"
    assert _snapshot(work) == before


def _assert_roundtrip(root: Path, fsops: FsOps, others: OthersDisposition) -> None:
    work = root / "work"
    members = (
        _write(work / "keep" / "a.txt", b"verified-good", "keep"),
        _write(work / "copies" / "a-copy.txt", b"verified-good", "remove"),
        _write(work / "copies" / "a-bad.txt", b"verified-BAD", "remove", corrupt=True),
    )
    (work / "notes").mkdir(parents=True, exist_ok=True)
    (work / "notes" / "unrelated.txt").write_bytes(b"leave-me")
    before = _snapshot(work)
    plan = build_merge_plan(
        [MergeGroup("g", members)],
        MergeOptions(others=others, quarantine_root=str(root / "q")),
        plan_id="round",
    )
    conn = sqlite3.connect(root / "plan.db")
    result = execute(conn, plan, fsops=fsops, logs_dir=str(root / "logs"))
    assert result.status == "completed", result.error
    assert not (work / "copies" / "a-copy.txt").exists()
    assert (work / "keep" / "a.txt").read_bytes() == b"verified-good"
    assert (work / "notes" / "unrelated.txt").read_bytes() == b"leave-me"
    undone = undo_plan(conn, "round", fsops=fsops, logs_dir=str(root / "logs"))
    assert undone.failed == ()
    assert undone.status == "undone"
    assert _snapshot(work) == before


def _assert_hardlink(root: Path, fsops: FsOps) -> None:
    work = root / "work"
    keeper_path = work / "keep.txt"
    copy_path = work / "copy.txt"
    members = (
        _write(keeper_path, b"linked-bytes", "keep"),
        _write(copy_path, b"linked-bytes", "remove"),
    )
    before = _snapshot(work)
    assert fsops.file_id(str(keeper_path)) != fsops.file_id(str(copy_path))
    plan = build_merge_plan(
        [MergeGroup("g", members)],
        MergeOptions(others=OthersDisposition.HARDLINK),
        plan_id="link",
    )
    assert plan.ops[0].op.value == "hardlink_replace"
    conn = sqlite3.connect(root / "plan.db")
    assert execute(conn, plan, fsops=fsops, logs_dir=str(root / "logs")).status == "completed"
    assert copy_path.read_bytes() == b"linked-bytes"
    assert fsops.file_id(str(keeper_path)) == fsops.file_id(str(copy_path))
    assert undo_plan(conn, "link", fsops=fsops, logs_dir=str(root / "logs")).status == "undone"
    assert _snapshot(work) == before
    assert fsops.file_id(str(keeper_path)) != fsops.file_id(str(copy_path))


def _write(path: Path, payload: bytes, role: Role, *, corrupt: bool = False) -> Member:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(payload)
    info = path.stat()
    return Member(str(path), hash_file(str(path)), info.st_size, info.st_mtime_ns, role, corrupt)


def _snapshot(root: Path) -> dict[str, str]:
    found: dict[str, str] = {}
    for path in sorted(root.rglob("*")):
        if path.is_file():
            found[path.relative_to(root).as_posix()] = hash_file(str(path))
    return found
