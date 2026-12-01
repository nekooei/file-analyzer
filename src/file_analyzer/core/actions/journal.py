"""SQLite journal for action plans. Each status change is committed."""

from __future__ import annotations

import json
import sqlite3
from dataclasses import dataclass
from typing import Literal

from file_analyzer.core.actions.errors import ActionsError, JournalError
from file_analyzer.core.actions.models import ActionPlan, PlannedOp
from file_analyzer.core.actions.perform import info_float, info_str, initial_info, resolve_pending
from file_analyzer.core.actions.plan import plan_to_json
from file_analyzer.core.platform.fsops import FsOps

ACTIONS_SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS action_plan (
    plan_id TEXT PRIMARY KEY,
    created_at TEXT NOT NULL,
    options_json TEXT NOT NULL,
    status TEXT NOT NULL,
    log_path TEXT,
    bytes_reclaimed INTEGER NOT NULL DEFAULT 0,
    warnings_json TEXT NOT NULL DEFAULT '[]'
);

CREATE TABLE IF NOT EXISTS action_op (
    plan_id TEXT NOT NULL,
    seq INTEGER NOT NULL,
    op TEXT NOT NULL,
    src TEXT NOT NULL,
    dst TEXT,
    status TEXT NOT NULL CHECK (
        status IN ('pending', 'done', 'failed', 'undone', 'skipped')
    ),
    expected_hash TEXT,
    undo_info_json TEXT,
    error TEXT,
    PRIMARY KEY (plan_id, seq)
);

CREATE INDEX IF NOT EXISTS idx_action_op_status ON action_op (status);
"""

Resolution = Literal["completed", "not_started", "rolled_back", "failed"]


@dataclass(frozen=True, slots=True)
class OpRecord:
    plan_id: str
    seq: int
    op: str
    src: str
    dst: str | None
    status: str
    expected_hash: str | None
    undo_info_json: str | None
    error: str | None


@dataclass(frozen=True, slots=True)
class RecoveryAction:
    plan_id: str
    seq: int
    resolution: Resolution
    detail: str


@dataclass(frozen=True, slots=True)
class RecoveryReport:
    actions: tuple[RecoveryAction, ...]


@dataclass(frozen=True, slots=True)
class PlanSummary:
    plan_id: str
    created_at: str
    status: str
    log_path: str | None
    bytes_reclaimed: int
    done_count: int


def ensure_schema(conn: sqlite3.Connection) -> None:
    conn.executescript(ACTIONS_SCHEMA_SQL)
    conn.commit()


def recover(conn: sqlite3.Connection, fsops: FsOps) -> RecoveryReport:
    """Resolve pending rows by looking at the filesystem, then resume or roll back."""
    ensure_schema(conn)
    actions: list[RecoveryAction] = []
    for record in list_ops_with_status(conn, "pending"):
        info = parse_undo_info(record.undo_info_json)
        try:
            resolution = resolve_pending(
                op=record.op,
                src=record.src,
                dst=record.dst,
                expected_hash=record.expected_hash,
                info=info,
                fsops=fsops,
            )
        except (OSError, ActionsError) as exc:
            mark_failed(conn, record.plan_id, record.seq, str(exc))
            actions.append(RecoveryAction(record.plan_id, record.seq, "failed", str(exc)))
            _log_recovery(conn, record.plan_id, record.seq, f"failed: {exc}")
            continue
        if resolution == "completed":
            mark_done(conn, record.plan_id, record.seq, _completed_info(record, info))
            detail = "filesystem shows the operation completed"
        elif resolution == "rolled_back":
            info["stage"] = "started"
            update_undo_info(conn, record.plan_id, record.seq, info)
            detail = "partial work was rolled back"
        elif resolution == "not_started":
            detail = "operation has not changed the filesystem"
        else:
            mark_failed(conn, record.plan_id, record.seq, "pending operation could not be resolved")
            detail = "pending operation could not be resolved"
            resolution = "failed"
        actions.append(RecoveryAction(record.plan_id, record.seq, resolution, detail))
        _log_recovery(conn, record.plan_id, record.seq, f"{resolution}: {detail}")
    return RecoveryReport(tuple(actions))


def save_plan(
    conn: sqlite3.Connection, plan: ActionPlan, *, log_path: str | None, status: str
) -> None:
    ensure_schema(conn)
    payload = json.loads(plan_to_json(plan))
    if not isinstance(payload, dict):
        raise JournalError("plan payload was not an object")
    options = payload.get("options")
    conn.execute(
        """
        INSERT INTO action_plan (
            plan_id, created_at, options_json, status,
            log_path, bytes_reclaimed, warnings_json
        )
        VALUES (?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT(plan_id) DO UPDATE SET
            status = excluded.status,
            log_path = excluded.log_path,
            bytes_reclaimed = excluded.bytes_reclaimed,
            warnings_json = excluded.warnings_json
        """,
        (
            plan.plan_id,
            plan.created_at,
            json.dumps(options if isinstance(options, dict) else {}),
            status,
            log_path,
            plan.bytes_reclaimed,
            json.dumps(list(plan.warnings)),
        ),
    )
    conn.commit()


def set_plan_status(conn: sqlite3.Connection, plan_id: str, status: str) -> None:
    conn.execute("UPDATE action_plan SET status = ? WHERE plan_id = ?", (status, plan_id))
    conn.commit()


def list_plans(conn: sqlite3.Connection) -> tuple[PlanSummary, ...]:
    """Past plans, newest first, with how many operations are still undoable."""
    ensure_schema(conn)
    cursor = conn.execute(
        """
        SELECT p.plan_id, p.created_at, p.status, p.log_path, p.bytes_reclaimed,
               COALESCE(SUM(CASE WHEN o.status = 'done' THEN 1 ELSE 0 END), 0)
        FROM action_plan AS p
        LEFT JOIN action_op AS o ON o.plan_id = p.plan_id
        GROUP BY p.plan_id
        ORDER BY p.created_at DESC
        """
    )
    found: list[PlanSummary] = []
    for plan_id, created_at, status, log_path, reclaimed, done in cursor.fetchall():
        if (
            not isinstance(plan_id, str)
            or not isinstance(created_at, str)
            or not isinstance(status, str)
        ):
            raise JournalError("action_plan row is incomplete")
        found.append(
            PlanSummary(
                plan_id=plan_id,
                created_at=created_at,
                status=status,
                log_path=log_path if isinstance(log_path, str) else None,
                bytes_reclaimed=_as_int(reclaimed),
                done_count=_as_int(done),
            )
        )
    return tuple(found)


def plan_log_path(conn: sqlite3.Connection, plan_id: str) -> str | None:
    row = conn.execute("SELECT log_path FROM action_plan WHERE plan_id = ?", (plan_id,)).fetchone()
    if row is None or row[0] is None:
        return None
    if not isinstance(row[0], str):
        return None
    return row[0]


def get_op(conn: sqlite3.Connection, plan_id: str, seq: int) -> OpRecord | None:
    rows = _query(conn, "SELECT * FROM action_op WHERE plan_id = ? AND seq = ?", (plan_id, seq))
    if not rows:
        return None
    return rows[0]


def list_ops(conn: sqlite3.Connection, plan_id: str) -> tuple[OpRecord, ...]:
    return tuple(_query(conn, "SELECT * FROM action_op WHERE plan_id = ? ORDER BY seq", (plan_id,)))


def list_ops_with_status(conn: sqlite3.Connection, status: str) -> tuple[OpRecord, ...]:
    return tuple(
        _query(conn, "SELECT * FROM action_op WHERE status = ? ORDER BY plan_id, seq", (status,))
    )


def mark_pending(conn: sqlite3.Connection, plan_id: str, op: PlannedOp) -> dict[str, object]:
    existing = get_op(conn, plan_id, op.seq)
    if existing is None:
        info = initial_info(op)
        conn.execute(
            """
            INSERT INTO action_op (
                plan_id, seq, op, src, dst, status, expected_hash, undo_info_json, error
            ) VALUES (?, ?, ?, ?, ?, 'pending', ?, ?, NULL)
            """,
            (plan_id, op.seq, op.op.value, op.src, op.dst, op.expected_hash, json.dumps(info)),
        )
        conn.commit()
        return info
    if existing.status == "undone":
        info = initial_info(op)
        conn.execute(
            """
            UPDATE action_op
            SET status = 'pending', undo_info_json = ?, error = NULL
            WHERE plan_id = ? AND seq = ?
            """,
            (json.dumps(info), plan_id, op.seq),
        )
        conn.commit()
        return info
    if existing.status != "pending":
        raise JournalError(f"operation {op.seq} is {existing.status}, not pending")
    info = parse_undo_info(existing.undo_info_json)
    if not info:
        info = initial_info(op)
        update_undo_info(conn, plan_id, op.seq, info)
    return info


def update_undo_info(
    conn: sqlite3.Connection, plan_id: str, seq: int, info: dict[str, object]
) -> None:
    conn.execute(
        "UPDATE action_op SET undo_info_json = ?, error = NULL WHERE plan_id = ? AND seq = ?",
        (json.dumps(info), plan_id, seq),
    )
    conn.commit()


def mark_done(conn: sqlite3.Connection, plan_id: str, seq: int, info: dict[str, object]) -> None:
    conn.execute(
        """
        UPDATE action_op
        SET status = 'done', undo_info_json = ?, error = NULL
        WHERE plan_id = ? AND seq = ?
        """,
        (json.dumps(info), plan_id, seq),
    )
    conn.commit()


def mark_failed(conn: sqlite3.Connection, plan_id: str, seq: int, error: str) -> None:
    conn.execute(
        "UPDATE action_op SET status = 'failed', error = ? WHERE plan_id = ? AND seq = ?",
        (error, plan_id, seq),
    )
    conn.commit()


def mark_skipped(conn: sqlite3.Connection, plan_id: str, op: PlannedOp, reason: str) -> None:
    existing = get_op(conn, plan_id, op.seq)
    info = json.dumps({"stage": "skipped", "reason": reason})
    if existing is None:
        conn.execute(
            """
            INSERT INTO action_op (
                plan_id, seq, op, src, dst, status, expected_hash, undo_info_json, error
            ) VALUES (?, ?, ?, ?, ?, 'skipped', ?, ?, ?)
            """,
            (plan_id, op.seq, op.op.value, op.src, op.dst, op.expected_hash, info, reason),
        )
    else:
        conn.execute(
            """
            UPDATE action_op
            SET status = 'skipped', undo_info_json = ?, error = ?
            WHERE plan_id = ? AND seq = ?
            """,
            (info, reason, plan_id, op.seq),
        )
    conn.commit()


def mark_undone(conn: sqlite3.Connection, plan_id: str, seq: int) -> None:
    conn.execute(
        "UPDATE action_op SET status = 'undone', error = NULL WHERE plan_id = ? AND seq = ?",
        (plan_id, seq),
    )
    conn.commit()


def parse_undo_info(raw: str | None) -> dict[str, object]:
    if not raw:
        return {}
    loaded: object = json.loads(raw)
    if not isinstance(loaded, dict):
        raise JournalError("undo_info_json must be an object")
    info: dict[str, object] = {}
    for key, value in loaded.items():
        if not isinstance(key, str):
            raise JournalError("undo info keys must be strings")
        info[key] = value
    return info


def _completed_info(record: OpRecord, info: dict[str, object]) -> dict[str, object]:
    completed = dict(info)
    completed["stage"] = "performed"
    if record.op == "recycle" and info_float(completed, "deleted_at") is None:
        completed["deleted_at"] = info_float(completed, "started_at") or 0.0
        completed["backup"] = "recycle"
    if record.op == "quarantine_move" and record.dst and not info_str(completed, "quarantine_path"):
        completed["quarantine_path"] = record.dst
    if record.dst and record.op in {"move", "rename"}:
        completed["original_path"] = record.src
    return completed


def _log_recovery(conn: sqlite3.Connection, plan_id: str, seq: int, message: str) -> None:
    path = plan_log_path(conn, plan_id)
    if not path:
        return
    try:
        with open(path, "a", encoding="utf-8") as handle:
            handle.write(f"recover seq={seq} {message}\n")
    except OSError:
        return


def _query(conn: sqlite3.Connection, sql: str, args: tuple[object, ...]) -> list[OpRecord]:
    cursor = conn.execute(sql, args)
    columns = [item[0] for item in cursor.description or ()]
    records: list[OpRecord] = []
    for raw in cursor.fetchall():
        row = {columns[index]: raw[index] for index in range(len(columns))}
        records.append(_record(row))
    return records


def _record(row: dict[str, object]) -> OpRecord:
    seq = row.get("seq")
    if isinstance(seq, bool) or not isinstance(seq, int):
        raise JournalError("action_op.seq is missing")
    return OpRecord(
        plan_id=_text(row, "plan_id"),
        seq=seq,
        op=_text(row, "op"),
        src=_text(row, "src"),
        dst=_optional(row, "dst"),
        status=_text(row, "status"),
        expected_hash=_optional(row, "expected_hash"),
        undo_info_json=_optional(row, "undo_info_json"),
        error=_optional(row, "error"),
    )


def _as_int(value: object) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        return 0
    return value


def _text(row: dict[str, object], key: str) -> str:
    value = row.get(key)
    if not isinstance(value, str):
        raise JournalError(f"action_op.{key} is missing")
    return value


def _optional(row: dict[str, object], key: str) -> str | None:
    value = row.get(key)
    if value is None:
        return None
    if not isinstance(value, str):
        raise JournalError(f"action_op.{key} is not text")
    return value
