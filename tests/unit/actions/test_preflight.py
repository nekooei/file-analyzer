"""Preflight skips changed files and blocks locked, cross-volume, and protected ops."""

from __future__ import annotations

import os
import shutil
import sqlite3
from pathlib import Path

import pytest

from file_analyzer.core.actions.executor import execute
from file_analyzer.core.actions.fsutil import file_size
from file_analyzer.core.actions.hashing import hash_file
from file_analyzer.core.actions.models import (
    ActionPlan,
    Member,
    MergeGroup,
    MergeOptions,
    OpType,
    OthersDisposition,
    PlannedOp,
)
from file_analyzer.core.actions.plan import build_merge_plan
from file_analyzer.core.actions.preflight import ExecutionRefused, preflight
from file_analyzer.core.platform.fsops import PosixFsOps


def _pair(tmp: Path) -> tuple[Member, Member, Path, Path]:
    keeper = tmp / "keep" / "a.txt"
    copy = tmp / "copy" / "a.txt"
    keeper.parent.mkdir()
    copy.parent.mkdir()
    keeper.write_bytes(b"same-bytes")
    copy.write_bytes(b"same-bytes")
    return _member(keeper, "keep"), _member(copy, "remove"), keeper, copy


def _member(path: Path, role: str) -> Member:
    if role not in ("keep", "remove", "undecided"):
        raise AssertionError(role)
    info = path.stat()
    return Member(str(path), hash_file(str(path)), info.st_size, info.st_mtime_ns, role, False)


def test_hash_mismatch_skips_without_refusing_or_deleting(tmp_path: Path) -> None:
    keeper, copy, keeper_path, copy_path = _pair(tmp_path)
    plan = build_merge_plan([MergeGroup("g", (keeper, copy))], plan_id="abc")
    copy_path.write_bytes(b"changed")
    os.utime(copy_path, (1, 1))
    fsops = PosixFsOps(trash_root=str(tmp_path / "trash"))
    result = preflight(plan, fsops=fsops)
    assert result.ok
    assert result.skip_seqs == {plan.ops[0].seq}
    conn = sqlite3.connect(tmp_path / "plan.db")
    executed = execute(conn, plan, fsops=fsops, logs_dir=str(tmp_path / "logs"))
    assert executed.status == "completed"
    assert executed.skipped == 1
    assert executed.completed == 0
    assert copy_path.read_bytes() == b"changed"
    assert keeper_path.read_bytes() == b"same-bytes"


def test_same_content_with_new_mtime_still_runs(tmp_path: Path) -> None:
    keeper, copy, keeper_path, copy_path = _pair(tmp_path)
    plan = build_merge_plan(
        [MergeGroup("g", (keeper, copy))],
        MergeOptions(others=OthersDisposition.QUARANTINE, quarantine_root=str(tmp_path / "q")),
        plan_id="abc",
    )
    os.utime(copy_path, ns=(10, 10))
    fsops = PosixFsOps(trash_root=str(tmp_path / "trash"))
    result = preflight(plan, fsops=fsops)
    assert result.ok
    assert any(issue.code == "metadata_drift" for issue in result.issues)
    executed = execute(
        sqlite3.connect(tmp_path / "plan.db"), plan, fsops=fsops, logs_dir=str(tmp_path / "logs")
    )
    assert executed.status == "completed"
    assert executed.completed == 1
    assert not copy_path.exists()
    assert keeper_path.read_bytes() == b"same-bytes"


def test_locked_file_refuses_execution(tmp_path: Path) -> None:
    keeper, copy, _keeper_path, copy_path = _pair(tmp_path)
    plan = build_merge_plan([MergeGroup("g", (keeper, copy))], plan_id="abc")

    class Locked(PosixFsOps):
        def is_locked(self, path: str) -> bool:
            del path
            return True

    fsops = Locked(trash_root=str(tmp_path / "trash"))
    with pytest.raises(ExecutionRefused):
        execute(sqlite3.connect(":memory:"), plan, fsops=fsops, logs_dir=str(tmp_path / "logs"))
    assert copy_path.read_bytes() == b"same-bytes"


def test_protected_plan_is_refused_before_any_change(tmp_path: Path) -> None:
    target = tmp_path / "a.txt"
    target.write_bytes(b"keep-me")
    info = target.stat()
    op = PlannedOp(
        seq=1,
        op=OpType.RECYCLE,
        src=str(target),
        dst=None,
        group_id="g",
        size=info.st_size,
        mtime_ns=info.st_mtime_ns,
        expected_hash=hash_file(str(target)),
        anchor_path=str(tmp_path / "other.txt"),
        anchor_hash="ab" * 32,
        anchor_size=1,
        anchor_mtime_ns=1,
    )
    (tmp_path / "other.txt").write_bytes(b"x")
    plan = ActionPlan(
        plan_id="abc",
        created_at="2026-12-01T00:00:00+00:00",
        options=MergeOptions(protected_paths=(str(tmp_path),)),
        ops=(op,),
        warnings=(),
        skipped_groups=(),
        bytes_reclaimed=info.st_size,
        bytes_quarantined=0,
    )
    fsops = PosixFsOps(trash_root=str(tmp_path / "trash"))
    with pytest.raises(ExecutionRefused) as raised:
        execute(sqlite3.connect(":memory:"), plan, fsops=fsops, logs_dir=str(tmp_path / "logs"))
    assert any(issue.code == "protected_path" for issue in raised.value.result.blocking)
    assert target.read_bytes() == b"keep-me"
    assert file_size(str(target)) == len(b"keep-me")


def test_cross_volume_move_without_space_is_blocking(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    source = tmp_path / "a.txt"
    source.write_bytes(b"abcdef")
    info = source.stat()
    dest_root = tmp_path / "dest"
    dest_root.mkdir()
    op = PlannedOp(
        seq=1,
        op=OpType.MOVE,
        src=str(source),
        dst=str(dest_root / "a.txt"),
        group_id="g",
        size=info.st_size,
        mtime_ns=info.st_mtime_ns,
        expected_hash=hash_file(str(source)),
    )
    plan = ActionPlan(
        plan_id="abc",
        created_at="2026-12-01T00:00:00+00:00",
        options=MergeOptions(),
        ops=(op,),
        warnings=(),
        skipped_groups=(),
        bytes_reclaimed=0,
        bytes_quarantined=0,
    )

    class Split(PosixFsOps):
        def same_volume(self, left: str, right: str) -> bool:
            del left, right
            return False

    class _Usage:
        total = 10
        used = 10
        free = 0

    monkeypatch.setattr(shutil, "disk_usage", lambda _path: _Usage())
    result = preflight(plan, fsops=Split(trash_root=str(tmp_path / "trash")))
    assert any(issue.code == "no_space" for issue in result.blocking)
