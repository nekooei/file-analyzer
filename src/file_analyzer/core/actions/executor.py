"""Run a plan one operation at a time, journaled and cancellable."""

from __future__ import annotations

import os
import sqlite3
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass

from file_analyzer.core.actions.errors import ActionsError
from file_analyzer.core.actions.journal import (
    get_op,
    list_ops,
    mark_done,
    mark_failed,
    mark_pending,
    mark_skipped,
    recover,
    save_plan,
    set_plan_status,
    update_undo_info,
)
from file_analyzer.core.actions.models import ActionPlan, PlannedOp
from file_analyzer.core.actions.perform import perform_op, resolve_pending
from file_analyzer.core.actions.plan import format_dry_run
from file_analyzer.core.actions.planlog import PlanLog
from file_analyzer.core.actions.preflight import ExecutionRefused, PreflightResult, preflight
from file_analyzer.core.platform.fsops import FsOps, get_fsops


@dataclass(frozen=True, slots=True)
class Progress:
    phase: str
    completed: int
    total: int
    seq: int | None
    op: str | None
    src: str | None


@dataclass(frozen=True, slots=True)
class ExecuteResult:
    plan_id: str
    status: str
    completed: int
    skipped: int
    failed: int
    log_path: str
    json_log_path: str
    error: str | None = None


class CancelToken:
    def __init__(self) -> None:
        self._flag = threading.Event()

    def cancel(self) -> None:
        self._flag.set()

    def cancelled(self) -> bool:
        return self._flag.is_set()


class ProgressThrottle:
    def __init__(
        self,
        callback: Callable[[Progress], None] | None,
        *,
        interval: float = 0.1,
        clock: Callable[[], float] | None = None,
    ) -> None:
        self._callback = callback
        self._interval = interval
        self._clock = clock or time.monotonic
        self._last: float | None = None

    def emit(self, progress: Progress, *, force: bool = False) -> None:
        if self._callback is None:
            return
        now = self._clock()
        if force or self._last is None or now - self._last >= self._interval:
            self._last = now
            self._callback(progress)


ProgressCallback = Callable[[Progress], None]
CancelCallback = Callable[[], bool]


def execute(
    conn: sqlite3.Connection,
    plan: ActionPlan,
    *,
    fsops: FsOps | None = None,
    logs_dir: str | None = None,
    progress: ProgressCallback | None = None,
    progress_interval: float = 0.1,
    cancel: CancelToken | CancelCallback | None = None,
    clock: Callable[[], float] | None = None,
) -> ExecuteResult:
    """Preflight, then perform each operation. Refuses while blocking issues exist."""
    host = fsops if fsops is not None else get_fsops()
    directory = logs_dir or os.path.join(os.getcwd(), "file-analyzer-logs")
    log = PlanLog(directory, plan.plan_id)
    log.event("info", format_dry_run(plan).rstrip("\n"))
    checked = preflight(plan, fsops=host)
    if not checked.ok:
        for issue in checked.blocking:
            log.event("error", issue.message, code=issue.code, seq=issue.seq, path=issue.path)
        save_plan(conn, plan, log_path=log.text_path, status="refused")
        raise ExecutionRefused(checked)
    recover(conn, host)
    save_plan(conn, plan, log_path=log.text_path, status="running")
    existing = {row.seq: row for row in list_ops(conn, plan.plan_id)}
    throttle = ProgressThrottle(progress, interval=progress_interval, clock=clock)
    anchor_hashes: dict[str, str] = {}
    completed = 0
    skipped = 0
    total = len(plan.ops)
    status = "completed"
    error: str | None = None

    for op in plan.ops:
        if _cancelled(cancel):
            status = "cancelled"
            log.event("info", "cancelled")
            break
        row = existing.get(op.seq)
        if row is not None and row.status == "done":
            completed += 1
            _emit(throttle, completed, total, op, force=False)
            continue
        if row is not None and row.status == "skipped":
            skipped += 1
            continue
        if row is not None and row.status == "failed":
            status = "failed"
            error = row.error or f"operation {op.seq} previously failed"
            break
        if op.seq in checked.skip_seqs:
            reason = _skip_reason(checked, op.seq)
            mark_skipped(conn, plan.plan_id, op, reason)
            log.event("info", f"seq {op.seq} skipped: {reason}", seq=op.seq, op=op.op.value)
            skipped += 1
            completed_steps = completed + skipped
            _emit(throttle, completed_steps, total, op, force=False)
            continue
        info = mark_pending(conn, plan.plan_id, op)
        log.event("info", f"seq {op.seq} start {op.op.value} {op.src}", seq=op.seq, op=op.op.value)

        def persist(updated: dict[str, object], *, seq: int = op.seq) -> None:
            update_undo_info(conn, plan.plan_id, seq, updated)

        try:
            info = perform_op(
                op,
                info,
                fsops=host,
                options=plan.options,
                persist=persist,
                anchor_hashes=anchor_hashes,
            )
        except (ActionsError, OSError) as exc:
            info = _info_after_error(conn, plan.plan_id, op, host)
            resolution = resolve_pending(
                op=op.op.value,
                src=op.src,
                dst=op.dst,
                expected_hash=op.expected_hash,
                info=info,
                fsops=host,
            )
            if resolution == "completed":
                mark_done(conn, plan.plan_id, op.seq, info)
                log.event("warning", f"seq {op.seq} completed after {exc}", seq=op.seq)
                completed += 1
                _emit(throttle, completed + skipped, total, op, force=False)
                continue
            mark_failed(conn, plan.plan_id, op.seq, str(exc))
            log.event("error", f"seq {op.seq} failed: {exc}", seq=op.seq, op=op.op.value)
            status = "failed"
            error = str(exc)
            break
        _crash("during", op.seq)
        mark_done(conn, plan.plan_id, op.seq, info)
        log.event("info", f"seq {op.seq} done", seq=op.seq, op=op.op.value, src=op.src)
        completed += 1
        _emit(throttle, completed + skipped, total, op, force=False)
        _crash("after", op.seq)

    if status == "completed" and error is None:
        final = "completed"
    else:
        final = status
    set_plan_status(conn, plan.plan_id, final)
    log.event(
        "info", f"plan {final}", completed=completed, skipped=skipped, failed=1 if error else 0
    )
    _emit(
        throttle,
        completed + skipped,
        total,
        plan.ops[-1] if plan.ops else None,
        force=True,
    )
    return ExecuteResult(
        plan_id=plan.plan_id,
        status=final,
        completed=completed,
        skipped=skipped,
        failed=1 if error else 0,
        log_path=log.text_path,
        json_log_path=log.json_path,
        error=error,
    )


def _info_after_error(
    conn: sqlite3.Connection,
    plan_id: str,
    op: PlannedOp,
    fsops: FsOps,
) -> dict[str, object]:
    del fsops
    row = get_op(conn, plan_id, op.seq)
    if row is None or not row.undo_info_json:
        return {}
    from file_analyzer.core.actions.journal import parse_undo_info

    return parse_undo_info(row.undo_info_json)


def _emit(
    throttle: ProgressThrottle,
    completed: int,
    total: int,
    op: PlannedOp | None,
    *,
    force: bool,
) -> None:
    throttle.emit(
        Progress(
            phase="execute",
            completed=completed,
            total=total,
            seq=op.seq if op else None,
            op=op.op.value if op else None,
            src=op.src if op else None,
        ),
        force=force,
    )


def _cancelled(cancel: CancelToken | CancelCallback | None) -> bool:
    if cancel is None:
        return False
    if isinstance(cancel, CancelToken):
        return cancel.cancelled()
    return bool(cancel())


def _skip_reason(result: PreflightResult, seq: int) -> str:
    messages = [
        issue.message for issue in result.issues if issue.seq == seq and issue.severity == "skip"
    ]
    return "; ".join(messages) or "skipped"


def _crash(phase: str, seq: int) -> None:
    spec = os.environ.get("FA_ACTIONS_CRASH")
    if not spec:
        return
    kind, _, raw = spec.partition(":")
    if kind == phase and raw.isdigit() and int(raw) == seq:
        os._exit(86)
