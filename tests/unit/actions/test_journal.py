"""Journal transitions and crash recovery from the filesystem."""

from __future__ import annotations

import sqlite3
from pathlib import Path

import pytest

from file_analyzer.core.actions.executor import Progress, ProgressThrottle, execute
from file_analyzer.core.actions.hashing import hash_file
from file_analyzer.core.actions.journal import (
    ACTIONS_SCHEMA_SQL,
    ensure_schema,
    get_op,
    mark_done,
    mark_pending,
    mark_undone,
    recover,
    save_plan,
)
from file_analyzer.core.actions.models import (
    ActionPlan,
    Member,
    MergeGroup,
    MergeOptions,
    OpType,
    OthersDisposition,
    PlannedOp,
)
from file_analyzer.core.actions.perform import initial_info
from file_analyzer.core.actions.plan import build_merge_plan
from file_analyzer.core.platform.fsops import PosixFsOps


def test_schema_contract_matches_the_store_columns() -> None:
    for name in ("action_plan", "action_op"):
        assert name in ACTIONS_SCHEMA_SQL
    for column in (
        "plan_id",
        "seq",
        "op",
        "src",
        "dst",
        "status",
        "expected_hash",
        "undo_info_json",
        "error",
    ):
        assert column in ACTIONS_SCHEMA_SQL
    for status in ("pending", "done", "failed", "undone", "skipped"):
        assert status in ACTIONS_SCHEMA_SQL
    conn = sqlite3.connect(":memory:")
    ensure_schema(conn)
    ensure_schema(conn)
    with pytest.raises(sqlite3.IntegrityError):
        conn.execute(
            """
            INSERT INTO action_op (
                plan_id, seq, op, src, dst, status, expected_hash, undo_info_json, error
            ) VALUES ('p', 1, 'recycle', '/a', NULL, 'bogus', NULL, NULL, NULL)
            """
        )


def test_pending_done_undone_and_recover_completed_move(tmp_path: Path) -> None:
    src = tmp_path / "a.txt"
    dst = tmp_path / "q" / "a.txt"
    src.write_bytes(b"payload")
    info = src.stat()
    digest = hash_file(str(src))
    op = PlannedOp(
        seq=1,
        op=OpType.QUARANTINE_MOVE,
        src=str(src),
        dst=str(dst),
        group_id="g",
        size=info.st_size,
        mtime_ns=info.st_mtime_ns,
        expected_hash=digest,
    )
    plan = ActionPlan(
        plan_id="abc",
        created_at="2026-12-01T00:00:00+00:00",
        options=MergeOptions(),
        ops=(op,),
        warnings=(),
        skipped_groups=(),
        bytes_reclaimed=0,
        bytes_quarantined=info.st_size,
    )
    conn = sqlite3.connect(tmp_path / "plan.db")
    save_plan(conn, plan, log_path=None, status="running")
    mark_pending(conn, plan.plan_id, op)
    dst.parent.mkdir()
    src.rename(dst)
    fsops = PosixFsOps(trash_root=str(tmp_path / "trash"))
    report = recover(conn, fsops)
    assert report.actions[0].resolution == "completed"
    assert get_op(conn, "abc", 1) is not None
    row = get_op(conn, "abc", 1)
    assert row is not None and row.status == "done"
    mark_undone(conn, "abc", 1)
    undone = get_op(conn, "abc", 1)
    assert undone is not None and undone.status == "undone"
    assert initial_info(op)["stage"] == "started"


def test_recover_leaves_unstarted_pending_and_rolls_back_a_partial_copy(tmp_path: Path) -> None:
    src = tmp_path / "a.txt"
    dst = tmp_path / "q" / "a.txt"
    src.write_bytes(b"payload")
    digest = hash_file(str(src))
    info = src.stat()
    op = PlannedOp(
        seq=1,
        op=OpType.MOVE,
        src=str(src),
        dst=str(dst),
        group_id="g",
        size=info.st_size,
        mtime_ns=info.st_mtime_ns,
        expected_hash=digest,
    )
    plan = _plan(op)
    conn = sqlite3.connect(tmp_path / "plan.db")
    fsops = PosixFsOps(trash_root=str(tmp_path / "trash"))
    save_plan(conn, plan, log_path=None, status="running")
    mark_pending(conn, "abc", op)
    assert recover(conn, fsops).actions[0].resolution == "not_started"
    assert get_op(conn, "abc", 1).status == "pending"  # type: ignore[union-attr]
    dst.parent.mkdir()
    dst.write_bytes(b"payload")
    assert recover(conn, fsops).actions[0].resolution == "rolled_back"
    assert src.is_file()
    assert not dst.exists()
    assert get_op(conn, "abc", 1).status == "pending"  # type: ignore[union-attr]


def test_throttle_limits_callbacks() -> None:
    ticks = iter([0.0, 0.01, 0.05, 0.2, 0.21, 0.3])

    def clock() -> float:
        return next(ticks)

    seen: list[int] = []
    throttle = ProgressThrottle(
        lambda progress: seen.append(progress.completed), interval=0.1, clock=clock
    )
    for completed in range(5):
        throttle.emit(Progress("execute", completed, 5, completed, "recycle", "a"))
    throttle.emit(Progress("execute", 99, 5, None, None, None), force=True)
    assert seen == [0, 3, 99]


def test_execute_records_done_rows(tmp_path: Path) -> None:
    keeper = tmp_path / "keep.txt"
    copy = tmp_path / "copy.txt"
    keeper.write_bytes(b"abc")
    copy.write_bytes(b"abc")
    plan = build_merge_plan(
        [MergeGroup("g", (_member(keeper, "keep"), _member(copy, "remove")))],
        MergeOptions(others=OthersDisposition.QUARANTINE, quarantine_root=str(tmp_path / "q")),
        plan_id="abc",
    )
    conn = sqlite3.connect(tmp_path / "plan.db")
    fsops = PosixFsOps(trash_root=str(tmp_path / "trash"))
    result = execute(conn, plan, fsops=fsops, logs_dir=str(tmp_path / "logs"))
    assert result.status == "completed"
    row = get_op(conn, "abc", 1)
    assert row is not None and row.status == "done"
    mark_done(conn, "abc", 1, {"stage": "performed"})
    assert Path(result.log_path).is_file()
    assert Path(result.json_log_path).is_file()


def _plan(op: PlannedOp) -> ActionPlan:
    return ActionPlan(
        plan_id="abc",
        created_at="2026-12-01T00:00:00+00:00",
        options=MergeOptions(),
        ops=(op,),
        warnings=(),
        skipped_groups=(),
        bytes_reclaimed=0,
        bytes_quarantined=op.size,
    )


def _member(path: Path, role: str) -> Member:
    if role not in ("keep", "remove", "undecided"):
        raise AssertionError(role)
    info = path.stat()
    return Member(str(path), hash_file(str(path)), info.st_size, info.st_mtime_ns, role, False)
