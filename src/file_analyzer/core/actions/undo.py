"""Undo a plan, or one operation and everything done after it, in reverse order."""

from __future__ import annotations

import os
import sqlite3
from collections.abc import Callable
from dataclasses import dataclass

from file_analyzer.core.actions.errors import ActionsError, UndoError
from file_analyzer.core.actions.executor import (
    CancelCallback,
    CancelToken,
    Progress,
    ProgressThrottle,
)
from file_analyzer.core.actions.fsutil import exists, relocate, replace_file, unlink
from file_analyzer.core.actions.hashing import hash_file, hashes_equal
from file_analyzer.core.actions.journal import (
    OpRecord,
    list_ops,
    mark_undone,
    parse_undo_info,
    plan_log_path,
    recover,
    set_plan_status,
)
from file_analyzer.core.actions.models import OpType
from file_analyzer.core.actions.perform import (
    break_hardlink,
    info_float,
    info_str,
    restore_preserved,
)
from file_analyzer.core.actions.planlog import PlanLog
from file_analyzer.core.platform.fsops import FsOps, get_fsops


@dataclass(frozen=True, slots=True)
class UndoResult:
    plan_id: str
    status: str
    undone: int
    failed: tuple[tuple[int, str], ...]
    log_path: str
    json_log_path: str


def undo_plan(
    conn: sqlite3.Connection,
    plan_id: str,
    *,
    fsops: FsOps | None = None,
    logs_dir: str | None = None,
    progress: Callable[[Progress], None] | None = None,
    progress_interval: float = 0.1,
    cancel: CancelToken | CancelCallback | None = None,
) -> UndoResult:
    return _undo(
        conn,
        plan_id,
        minimum_seq=None,
        fsops=fsops,
        logs_dir=logs_dir,
        progress=progress,
        progress_interval=progress_interval,
        cancel=cancel,
    )


def undo_op(
    conn: sqlite3.Connection,
    plan_id: str,
    seq: int,
    *,
    fsops: FsOps | None = None,
    logs_dir: str | None = None,
    progress: Callable[[Progress], None] | None = None,
    progress_interval: float = 0.1,
    cancel: CancelToken | CancelCallback | None = None,
) -> UndoResult:
    """Undo *seq* and every later done operation, newest first."""
    return _undo(
        conn,
        plan_id,
        minimum_seq=seq,
        fsops=fsops,
        logs_dir=logs_dir,
        progress=progress,
        progress_interval=progress_interval,
        cancel=cancel,
    )


def _undo(
    conn: sqlite3.Connection,
    plan_id: str,
    *,
    minimum_seq: int | None,
    fsops: FsOps | None,
    logs_dir: str | None,
    progress: Callable[[Progress], None] | None,
    progress_interval: float,
    cancel: CancelToken | CancelCallback | None,
) -> UndoResult:
    host = fsops if fsops is not None else get_fsops()
    recover(conn, host)
    log = _open_log(conn, plan_id, logs_dir)
    rows = [row for row in list_ops(conn, plan_id) if row.status == "done"]
    if minimum_seq is not None:
        rows = [row for row in rows if row.seq >= minimum_seq]
    rows.sort(key=lambda row: row.seq, reverse=True)
    throttle = ProgressThrottle(progress, interval=progress_interval)
    undone = 0
    failed: list[tuple[int, str]] = []
    total = len(rows)
    for index, record in enumerate(rows, start=1):
        if _cancelled(cancel):
            log.event("info", "undo cancelled")
            break
        try:
            _undo_record(record, host)
        except (ActionsError, OSError) as exc:
            message = str(exc)
            failed.append((record.seq, message))
            log.event("error", f"undo seq {record.seq} failed: {message}", seq=record.seq)
            throttle.emit(
                Progress("undo", index, total, record.seq, record.op, record.src),
                force=True,
            )
            break
        mark_undone(conn, plan_id, record.seq)
        log.event("info", f"undo seq {record.seq} {record.op} {record.src}", seq=record.seq)
        undone += 1
        throttle.emit(
            Progress("undo", index, total, record.seq, record.op, record.src),
            force=index == total,
        )
    if failed:
        status = "undo_partial"
    elif _cancelled(cancel) and undone != total:
        status = "undo_partial"
    else:
        status = "undone"
    set_plan_status(conn, plan_id, status)
    log.event("info", f"undo {status}", undone=undone, failed=len(failed))
    return UndoResult(plan_id, status, undone, tuple(failed), log.text_path, log.json_path)


def _undo_record(record: OpRecord, fsops: FsOps) -> None:
    info = parse_undo_info(record.undo_info_json)
    kind = OpType(record.op)
    if kind in (OpType.MOVE, OpType.RENAME, OpType.QUARANTINE_MOVE):
        _undo_move(record)
        return
    if kind == OpType.RECYCLE:
        _undo_recycle(record, info, fsops)
        return
    if kind == OpType.DELETE_PERMANENT:
        raise UndoError("permanent delete cannot be undone")
    if kind == OpType.HARDLINK_REPLACE:
        _undo_hardlink(record, info, fsops)
        return
    raise UndoError(f"cannot undo {record.op}")


def _undo_move(record: OpRecord) -> None:
    if not record.dst:
        raise UndoError("move is missing a destination")
    if not exists(record.dst):
        raise UndoError(f"moved file is missing: {record.dst}")
    if exists(record.src):
        raise UndoError(f"original path is occupied: {record.src}")
    relocate(record.dst, record.src, expected_hash=record.expected_hash)


def _undo_recycle(record: OpRecord, info: dict[str, object], fsops: FsOps) -> None:
    if exists(record.src):
        raise UndoError(f"original path is occupied: {record.src}")
    deleted = info_float(info, "deleted_at")
    if deleted is None:
        deleted = info_float(info, "started_at") or 0.0
    fsops.restore_from_recycle(record.src, deleted)
    if record.expected_hash and not hashes_equal(hash_file(record.src), record.expected_hash):
        raise UndoError(f"restored file hash does not match: {record.src}")


def _undo_hardlink(record: OpRecord, info: dict[str, object], fsops: FsOps) -> None:
    anchor = info_str(info, "anchor_path")
    safety = break_hardlink(record.src, anchor, fsops)
    prior = info_str(info, "prior_hash")
    try:
        restore_preserved(record.src, info, fsops, prior)
    except (ActionsError, OSError):
        if safety and exists(safety) and not exists(record.src):
            replace_file(safety, record.src)
        raise
    if safety and exists(safety):
        if anchor and exists(anchor):
            unlink(safety)
        else:
            replace_file(safety, record.src + ".keeper-copy")


def _open_log(conn: sqlite3.Connection, plan_id: str, logs_dir: str | None) -> PlanLog:
    if logs_dir:
        return PlanLog(logs_dir, plan_id)
    existing = plan_log_path(conn, plan_id)
    if existing:
        return PlanLog(os.path.dirname(existing), plan_id)
    return PlanLog(os.path.join(os.getcwd(), "file-analyzer-logs"), plan_id)


def _cancelled(cancel: CancelToken | CancelCallback | None) -> bool:
    if cancel is None:
        return False
    if isinstance(cancel, CancelToken):
        return cancel.cancelled()
    return bool(cancel())
