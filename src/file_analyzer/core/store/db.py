"""SQLite catalog: WAL, ordered migrations, and a single writer thread.

Readers open their own connections. All inserts and updates go through
``DbWriter``, which commits file rows in batches (default 8 000).
"""

from __future__ import annotations

import queue
import re
import sqlite3
import threading
from collections import defaultdict
from collections.abc import Iterator, Sequence
from contextlib import contextmanager, suppress
from dataclasses import dataclass
from enum import IntEnum, StrEnum
from pathlib import Path

DEFAULT_BATCH_SIZE = 8000
_MIGRATION_NAME = re.compile(r"^(\d+)_[\w-]+\.sql$")

type GroupSignature = tuple[tuple[int, int, int, bytes], ...]


class FileStage(IntEnum):
    """Per-file progress. A file is re-queued while ``stage < target``."""

    ENUMERATED = 1
    PARTIAL = 2
    FULL = 3
    DONE = 4


class SessionStatus(StrEnum):
    RUNNING = "running"
    PAUSED = "paused"
    COMPLETED = "completed"
    CANCELLED = "cancelled"


class SessionStage(StrEnum):
    START = "start"
    ENUMERATED = "enumerated"
    HASHED = "hashed"
    DONE = "done"


@dataclass(frozen=True)
class FileRow:
    id: int
    volume_id: int
    file_ref: int
    path: str
    name: str
    name_key: str
    ext: str
    size: int
    mtime_ns: int
    attrs: int
    stage: int
    partial_hash: bytes | None = None
    full_hash: bytes | None = None
    read_error: str | None = None
    last_seen_session: int | None = None


@dataclass(frozen=True)
class NewFile:
    volume_id: int
    file_ref: int
    path: str
    name: str
    name_key: str
    ext: str
    size: int
    mtime_ns: int
    attrs: int
    stage: int
    partial_hash: bytes | None
    full_hash: bytes | None
    read_error: str | None
    last_seen_session: int


@dataclass(frozen=True)
class HashUpdate:
    file_id: int
    stage: int
    partial_hash: bytes | None
    full_hash: bytes | None
    read_error: str | None


@dataclass(frozen=True)
class MemberInsert:
    file_id: int
    role: str
    reason: str


@dataclass(frozen=True)
class GroupInsert:
    session_id: int
    kind: str
    key: str
    total_size: int
    reclaimable: int
    members: tuple[MemberInsert, ...]


@dataclass(frozen=True)
class SessionRow:
    id: int
    root_id: int
    status: str
    stage: str
    target_stage: int
    started_ns: int
    updated_ns: int
    finished_ns: int | None
    options_json: str
    files_seen: int
    bytes_seen: int
    error_count: int


def migrations_dir() -> Path:
    return Path(__file__).resolve().parent / "migrations"


def schema_path() -> Path:
    return Path(__file__).resolve().parent / "schema.sql"


def connect(path: str | Path) -> sqlite3.Connection:
    """Open a connection with the catalog pragmas.

    ``journal_mode=WAL`` and ``synchronous=NORMAL`` are required on every
    connection: synchronous is not stored in the database header.
    """
    conn = sqlite3.connect(str(path), timeout=30.0, isolation_level=None)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    conn.execute("PRAGMA journal_mode = WAL").fetchall()
    conn.execute("PRAGMA synchronous = NORMAL")
    conn.execute("PRAGMA busy_timeout = 30000")
    conn.execute("PRAGMA temp_store = MEMORY")
    conn.execute("PRAGMA cache_size = -20000")
    return conn


def sql_statements(script: str) -> list[str]:
    """Split a SQL script on semicolons, keeping quoted semicolons intact."""
    statements: list[str] = []
    buf: list[str] = []
    in_string = False
    index = 0
    length = len(script)
    while index < length:
        char = script[index]
        if in_string:
            buf.append(char)
            if char == "'":
                if index + 1 < length and script[index + 1] == "'":
                    buf.append(script[index + 1])
                    index += 2
                    continue
                in_string = False
            index += 1
            continue
        if char == "-" and index + 1 < length and script[index + 1] == "-":
            newline = script.find("\n", index)
            if newline < 0:
                break
            index = newline + 1
            continue
        if char == "'":
            in_string = True
            buf.append(char)
            index += 1
            continue
        if char == ";":
            statement = "".join(buf).strip()
            if statement:
                statements.append(statement)
            buf = []
            index += 1
            continue
        buf.append(char)
        index += 1
    tail = "".join(buf).strip()
    if tail:
        statements.append(tail)
    return statements


def apply_migrations(
    conn: sqlite3.Connection,
    directory: Path | None = None,
) -> int:
    """Apply pending ``NNNN_name.sql`` files and return ``PRAGMA user_version``."""
    folder = directory if directory is not None else migrations_dir()
    current = _as_int(conn.execute("PRAGMA user_version").fetchone()[0])
    paths = []
    for path in folder.glob("*.sql"):
        match = _MIGRATION_NAME.match(path.name)
        if match is None:
            raise ValueError(f"migration file name must look like 0001_initial.sql: {path.name}")
        paths.append((int(match.group(1)), path))
    for version, path in sorted(paths, key=lambda item: item[0]):
        if version <= current:
            continue
        script = path.read_text(encoding="utf-8")
        with transaction(conn):
            for statement in sql_statements(script):
                conn.execute(statement)
            conn.execute(f"PRAGMA user_version = {version}")
        current = version
    return current


@contextmanager
def transaction(conn: sqlite3.Connection) -> Iterator[None]:
    conn.execute("BEGIN IMMEDIATE")
    try:
        yield
    except BaseException:
        with suppress(sqlite3.Error):
            conn.execute("ROLLBACK")
        raise
    else:
        conn.execute("COMMIT")


def _as_int(value: object) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise TypeError(f"expected int, got {type(value).__name__}")
    return value


def _as_opt_int(value: object) -> int | None:
    if value is None:
        return None
    return _as_int(value)


def _as_str(value: object) -> str:
    if not isinstance(value, str):
        raise TypeError(f"expected str, got {type(value).__name__}")
    return value


def _as_opt_str(value: object) -> str | None:
    if value is None:
        return None
    return _as_str(value)


def _as_opt_bytes(value: object) -> bytes | None:
    if value is None:
        return None
    if isinstance(value, bytes):
        return value
    if isinstance(value, memoryview):
        return value.tobytes()
    raise TypeError(f"expected bytes, got {type(value).__name__}")


def _file_from_row(row: sqlite3.Row) -> FileRow:
    return FileRow(
        id=_as_int(row["id"]),
        volume_id=_as_int(row["volume_id"]),
        file_ref=_as_int(row["file_ref"]),
        path=_as_str(row["path"]),
        name=_as_str(row["name"]),
        name_key=_as_str(row["name_key"]),
        ext=_as_str(row["ext"]),
        size=_as_int(row["size"]),
        mtime_ns=_as_int(row["mtime_ns"]),
        attrs=_as_int(row["attrs"]),
        stage=_as_int(row["stage"]),
        partial_hash=_as_opt_bytes(row["partial_hash"]),
        full_hash=_as_opt_bytes(row["full_hash"]),
        read_error=_as_opt_str(row["read_error"]),
        last_seen_session=_as_opt_int(row["last_seen_session"]),
    )


def _session_from_row(row: sqlite3.Row) -> SessionRow:
    return SessionRow(
        id=_as_int(row["id"]),
        root_id=_as_int(row["root_id"]),
        status=_as_str(row["status"]),
        stage=_as_str(row["stage"]),
        target_stage=_as_int(row["target_stage"]),
        started_ns=_as_int(row["started_ns"]),
        updated_ns=_as_int(row["updated_ns"]),
        finished_ns=_as_opt_int(row["finished_ns"]),
        options_json=_as_str(row["options_json"]),
        files_seen=_as_int(row["files_seen"]),
        bytes_seen=_as_int(row["bytes_seen"]),
        error_count=_as_int(row["error_count"]),
    )


_SESSION_SELECT = """
SELECT id, root_id, status, stage, target_stage, started_ns, updated_ns, finished_ns,
       options_json, files_seen, bytes_seen, error_count
FROM scan_session
"""

_FILE_SELECT = """
SELECT id, volume_id, file_ref, path, name, name_key, ext, size, mtime_ns, attrs,
       stage, partial_hash, full_hash, read_error, last_seen_session
FROM file
"""

_INSERT_FILE = """
INSERT INTO file (
    volume_id, file_ref, path, name, name_key, ext, size, mtime_ns, attrs, stage,
    partial_hash, full_hash, read_error, last_seen_session
) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
ON CONFLICT(path) DO UPDATE SET
    volume_id = excluded.volume_id,
    file_ref = excluded.file_ref,
    name = excluded.name,
    name_key = excluded.name_key,
    ext = excluded.ext,
    size = excluded.size,
    mtime_ns = excluded.mtime_ns,
    attrs = excluded.attrs,
    stage = excluded.stage,
    partial_hash = excluded.partial_hash,
    full_hash = excluded.full_hash,
    read_error = excluded.read_error,
    last_seen_session = excluded.last_seen_session
"""

_UPDATE_HASH = """
UPDATE file
SET partial_hash = ?, full_hash = ?, stage = ?, read_error = ?
WHERE id = ?
"""


def load_files(conn: sqlite3.Connection, *, session_id: int | None = None) -> list[FileRow]:
    if session_id is None:
        rows = conn.execute(_FILE_SELECT).fetchall()
    else:
        rows = conn.execute(
            _FILE_SELECT + " WHERE last_seen_session = ?",
            (session_id,),
        ).fetchall()
    return [_file_from_row(row) for row in rows]


def load_session(conn: sqlite3.Connection, session_id: int) -> SessionRow | None:
    row = conn.execute(_SESSION_SELECT + " WHERE id = ?", (session_id,)).fetchone()
    if row is None:
        return None
    return _session_from_row(row)


def find_resumable_session(conn: sqlite3.Connection) -> SessionRow | None:
    row = conn.execute(
        _SESSION_SELECT
        + """
        WHERE status IN ('running', 'paused', 'cancelled') AND stage != 'done'
        ORDER BY id DESC
        LIMIT 1
        """
    ).fetchone()
    if row is None:
        return None
    return _session_from_row(row)


def session_file_stats(conn: sqlite3.Connection, session_id: int) -> tuple[int, int, int, int]:
    """Return ``(files, bytes, zero_byte_files, rows_with_read_error)``."""
    row = conn.execute(
        """
        SELECT COUNT(*),
               COALESCE(SUM(size), 0),
               COALESCE(SUM(CASE WHEN size = 0 THEN 1 ELSE 0 END), 0),
               COALESCE(SUM(CASE WHEN read_error IS NOT NULL THEN 1 ELSE 0 END), 0)
        FROM file
        WHERE last_seen_session = ?
        """,
        (session_id,),
    ).fetchone()
    if row is None:
        return (0, 0, 0, 0)
    return (_as_int(row[0]), _as_int(row[1]), _as_int(row[2]), _as_int(row[3]))


def load_variant_annotations(
    conn: sqlite3.Connection,
) -> dict[tuple[str, GroupSignature], dict[int, str]]:
    """Previous variant reasons keyed by ``(group key, member signature)``.

    A signature is the sorted ``(file_id, size, mtime_ns, full_hash)`` of every
    member. Callers reuse reasons when the signature still matches, so a warm
    rescan does not re-read file bytes.
    """
    rows = conn.execute(
        """
        SELECT g.id AS group_id, g.key AS group_key, m.file_id, m.reason,
               f.size, f.mtime_ns, f.full_hash
        FROM dup_group AS g
        JOIN dup_member AS m ON m.group_id = g.id
        JOIN file AS f ON f.id = m.file_id
        WHERE g.kind = 'variant'
        """
    ).fetchall()
    partial: dict[int, list[tuple[str, int, str, int, int, bytes]]] = defaultdict(list)
    incomplete: set[int] = set()
    for row in rows:
        group_id = _as_int(row["group_id"])
        digest = _as_opt_bytes(row["full_hash"])
        if digest is None:
            incomplete.add(group_id)
            continue
        partial[group_id].append(
            (
                _as_str(row["group_key"]),
                _as_int(row["file_id"]),
                _as_opt_str(row["reason"]) or "",
                _as_int(row["size"]),
                _as_int(row["mtime_ns"]),
                digest,
            )
        )
    found: dict[tuple[str, GroupSignature], dict[int, str]] = {}
    for group_id, items in partial.items():
        if group_id in incomplete or not items:
            continue
        signature = tuple(sorted((item[1], item[3], item[4], item[5]) for item in items))
        reasons = {item[1]: item[2] for item in items}
        found[(items[0][0], signature)] = reasons
    return found


@dataclass(frozen=True)
class _Files:
    rows: tuple[NewFile, ...]


@dataclass(frozen=True)
class _Hashes:
    rows: tuple[HashUpdate, ...]


@dataclass(frozen=True)
class _CreateRoot:
    path: str
    created_ns: int


@dataclass(frozen=True)
class _CreateSession:
    root_id: int
    status: str
    stage: str
    target_stage: int
    started_ns: int
    options_json: str


@dataclass(frozen=True)
class _UpdateSession:
    session_id: int
    status: str
    stage: str
    updated_ns: int
    files_seen: int
    bytes_seen: int
    error_count: int
    finished_ns: int | None


@dataclass(frozen=True)
class _DeleteStale:
    session_id: int


@dataclass(frozen=True)
class _ReplaceGroups:
    groups: tuple[GroupInsert, ...]


@dataclass(frozen=True)
class _MarkDone:
    session_id: int
    stage_value: int


type _Op = _CreateRoot | _CreateSession | _UpdateSession | _DeleteStale | _ReplaceGroups | _MarkDone


@dataclass
class _Flush:
    event: threading.Event


@dataclass
class _Stop:
    event: threading.Event


@dataclass
class _Call:
    op: _Op
    slot: dict[str, object]
    event: threading.Event


type _Msg = _Files | _Hashes | _Flush | _Stop | _Call


class DbWriter:
    """Serialize catalog writes on one thread and batch file rows."""

    def __init__(self, path: str | Path, *, batch_size: int = DEFAULT_BATCH_SIZE) -> None:
        if batch_size < 1:
            raise ValueError("batch_size must be >= 1")
        self.path = Path(path)
        self.batch_size = batch_size
        self.file_transactions = 0
        self.rows_written = 0
        self._q: queue.Queue[_Msg] = queue.Queue(maxsize=8)
        self._ready = threading.Event()
        self._error: BaseException | None = None
        self._closed = False
        self._pending_files: list[NewFile] = []
        self._pending_hashes: list[HashUpdate] = []
        self._thread = threading.Thread(target=self._run, name="catalog-writer", daemon=False)
        self._thread.start()
        if not self._ready.wait(30):
            raise RuntimeError("catalog writer failed to start")
        if self._error is not None:
            raise self._error

    def submit_files(self, rows: Sequence[NewFile]) -> None:
        if not rows:
            return
        self._put(_Files(tuple(rows)))

    def submit_hashes(self, rows: Sequence[HashUpdate]) -> None:
        if not rows:
            return
        self._put(_Hashes(tuple(rows)))

    def create_root(self, path: str, created_ns: int) -> int:
        result = self._invoke(_CreateRoot(path, created_ns))
        if isinstance(result, bool) or not isinstance(result, int):
            raise RuntimeError("create_root did not return an id")
        return result

    def create_session(
        self,
        *,
        root_id: int,
        status: str,
        stage: str,
        target_stage: int,
        started_ns: int,
        options_json: str,
    ) -> int:
        result = self._invoke(
            _CreateSession(root_id, status, stage, target_stage, started_ns, options_json)
        )
        if isinstance(result, bool) or not isinstance(result, int):
            raise RuntimeError("create_session did not return an id")
        return result

    def update_session(
        self,
        *,
        session_id: int,
        status: str,
        stage: str,
        updated_ns: int,
        files_seen: int,
        bytes_seen: int,
        error_count: int,
        finished_ns: int | None,
    ) -> None:
        self._invoke(
            _UpdateSession(
                session_id,
                status,
                stage,
                updated_ns,
                files_seen,
                bytes_seen,
                error_count,
                finished_ns,
            )
        )

    def delete_stale(self, session_id: int) -> None:
        self._invoke(_DeleteStale(session_id))

    def replace_groups(self, groups: Sequence[GroupInsert]) -> None:
        self._invoke(_ReplaceGroups(tuple(groups)))

    def mark_done(self, session_id: int, stage_value: int) -> None:
        self._invoke(_MarkDone(session_id, stage_value))

    def flush(self) -> None:
        event = threading.Event()
        self._put(_Flush(event))
        if not event.wait(120):
            raise TimeoutError("catalog writer flush timed out")
        if self._error is not None:
            raise self._error

    def close(self, *, quiet: bool = False) -> None:
        if self._closed:
            return
        self._closed = True
        event = threading.Event()
        try:
            self._q.put(_Stop(event), timeout=30)
        except queue.Full:
            self._thread.join(timeout=5)
            return
        event.wait(60)
        self._thread.join(timeout=5)
        if self._error is not None and not quiet:
            raise self._error

    def _put(self, message: _Msg) -> None:
        if self._closed:
            raise RuntimeError("catalog writer is closed")
        self._q.put(message)

    def _invoke(self, op: _Op) -> object:
        event = threading.Event()
        slot: dict[str, object] = {}
        self._put(_Call(op, slot, event))
        if not event.wait(120):
            raise TimeoutError("catalog writer call timed out")
        error = slot.get("error")
        if isinstance(error, BaseException):
            raise error
        if self._error is not None and "result" not in slot:
            raise self._error
        return slot.get("result")

    def _run(self) -> None:
        conn: sqlite3.Connection | None = None
        try:
            conn = connect(self.path)
            self._ready.set()
            self._loop(conn)
        except BaseException as exc:
            self._error = exc
        finally:
            if conn is not None:
                with suppress(sqlite3.Error):
                    conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
                conn.close()
            self._ready.set()

    def _loop(self, conn: sqlite3.Connection) -> None:
        while True:
            message = self._q.get()
            if not self._handle(conn, message):
                return

    def _handle(self, conn: sqlite3.Connection, message: _Msg) -> bool:
        try:
            if isinstance(message, _Files):
                self._pending_files.extend(message.rows)
                self._flush_files(conn, force=False)
                return True
            if isinstance(message, _Hashes):
                self._flush_files(conn, force=True)
                self._pending_hashes.extend(message.rows)
                self._flush_hashes(conn, force=False)
                return True
            if isinstance(message, _Flush):
                self._flush_files(conn, force=True)
                self._flush_hashes(conn, force=True)
                message.event.set()
                return True
            if isinstance(message, _Call):
                self._flush_files(conn, force=True)
                self._flush_hashes(conn, force=True)
                try:
                    message.slot["result"] = self._dispatch(conn, message.op)
                except BaseException as exc:
                    self._error = exc
                    message.slot["error"] = exc
                message.event.set()
                return True
            if isinstance(message, _Stop):
                self._flush_files(conn, force=True)
                self._flush_hashes(conn, force=True)
                message.event.set()
                return False
        except BaseException as exc:
            self._error = exc
            self._release(message)
        return True

    def _release(self, message: _Msg) -> None:
        if isinstance(message, _Flush | _Stop):
            message.event.set()
        elif isinstance(message, _Call):
            message.slot.setdefault("error", self._error or RuntimeError("catalog writer failed"))
            message.event.set()

    def _flush_files(self, conn: sqlite3.Connection, *, force: bool) -> None:
        while len(self._pending_files) >= self.batch_size:
            chunk = self._pending_files[: self.batch_size]
            del self._pending_files[: self.batch_size]
            self._insert_files(conn, chunk)
        if force and self._pending_files:
            chunk = self._pending_files
            self._pending_files = []
            self._insert_files(conn, chunk)

    def _flush_hashes(self, conn: sqlite3.Connection, *, force: bool) -> None:
        while len(self._pending_hashes) >= self.batch_size:
            chunk = self._pending_hashes[: self.batch_size]
            del self._pending_hashes[: self.batch_size]
            self._update_hashes(conn, chunk)
        if force and self._pending_hashes:
            chunk = self._pending_hashes
            self._pending_hashes = []
            self._update_hashes(conn, chunk)

    def _insert_files(self, conn: sqlite3.Connection, rows: Sequence[NewFile]) -> None:
        payload = [
            (
                row.volume_id,
                row.file_ref,
                row.path,
                row.name,
                row.name_key,
                row.ext,
                row.size,
                row.mtime_ns,
                row.attrs,
                int(row.stage),
                row.partial_hash,
                row.full_hash,
                row.read_error,
                row.last_seen_session,
            )
            for row in rows
        ]
        with transaction(conn):
            conn.executemany(_INSERT_FILE, payload)
        self.file_transactions += 1
        self.rows_written += len(rows)

    def _update_hashes(self, conn: sqlite3.Connection, rows: Sequence[HashUpdate]) -> None:
        payload = [
            (row.partial_hash, row.full_hash, int(row.stage), row.read_error, row.file_id)
            for row in rows
        ]
        with transaction(conn):
            conn.executemany(_UPDATE_HASH, payload)

    def _dispatch(self, conn: sqlite3.Connection, op: _Op) -> object:
        if isinstance(op, _CreateRoot):
            return self._create_root(conn, op)
        if isinstance(op, _CreateSession):
            return self._create_session(conn, op)
        if isinstance(op, _UpdateSession):
            self._update_session(conn, op)
            return None
        if isinstance(op, _DeleteStale):
            self._delete_stale(conn, op.session_id)
            return None
        if isinstance(op, _ReplaceGroups):
            self._replace_groups(conn, op.groups)
            return None
        if isinstance(op, _MarkDone):
            self._mark_done(conn, op)
            return None
        raise RuntimeError(f"unknown writer operation {type(op).__name__}")

    def _create_root(self, conn: sqlite3.Connection, op: _CreateRoot) -> int:
        conn.execute(
            """
            INSERT INTO scan_root (path, created_ns) VALUES (?, ?)
            ON CONFLICT(path) DO NOTHING
            """,
            (op.path, op.created_ns),
        )
        row = conn.execute("SELECT id FROM scan_root WHERE path = ?", (op.path,)).fetchone()
        if row is None:
            raise RuntimeError(f"scan root missing after insert: {op.path}")
        return _as_int(row[0])

    def _create_session(self, conn: sqlite3.Connection, op: _CreateSession) -> int:
        cursor = conn.execute(
            """
            INSERT INTO scan_session (
                root_id, status, stage, target_stage, started_ns, updated_ns, options_json
            ) VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            (
                op.root_id,
                op.status,
                op.stage,
                op.target_stage,
                op.started_ns,
                op.started_ns,
                op.options_json,
            ),
        )
        if cursor.lastrowid is None:
            raise RuntimeError("scan session insert did not return an id")
        return int(cursor.lastrowid)

    def _update_session(self, conn: sqlite3.Connection, op: _UpdateSession) -> None:
        conn.execute(
            """
            UPDATE scan_session
            SET status = ?, stage = ?, updated_ns = ?, files_seen = ?, bytes_seen = ?,
                error_count = ?, finished_ns = ?
            WHERE id = ?
            """,
            (
                op.status,
                op.stage,
                op.updated_ns,
                op.files_seen,
                op.bytes_seen,
                op.error_count,
                op.finished_ns,
                op.session_id,
            ),
        )

    def _delete_stale(self, conn: sqlite3.Connection, session_id: int) -> None:
        with transaction(conn):
            conn.execute(
                "DELETE FROM file WHERE last_seen_session IS NULL OR last_seen_session != ?",
                (session_id,),
            )

    def _replace_groups(self, conn: sqlite3.Connection, groups: Sequence[GroupInsert]) -> None:
        with transaction(conn):
            conn.execute("DELETE FROM dup_member")
            conn.execute("DELETE FROM dup_group")
            for group in groups:
                cursor = conn.execute(
                    """
                    INSERT INTO dup_group (session_id, kind, key, total_size, reclaimable)
                    VALUES (?, ?, ?, ?, ?)
                    """,
                    (group.session_id, group.kind, group.key, group.total_size, group.reclaimable),
                )
                if cursor.lastrowid is None:
                    raise RuntimeError("dup group insert did not return an id")
                group_id = int(cursor.lastrowid)
                payload = [
                    (group_id, member.file_id, member.role, member.reason)
                    for member in group.members
                ]
                for offset in range(0, len(payload), self.batch_size):
                    conn.executemany(
                        """
                        INSERT INTO dup_member (group_id, file_id, role, reason)
                        VALUES (?, ?, ?, ?)
                        """,
                        payload[offset : offset + self.batch_size],
                    )

    def _mark_done(self, conn: sqlite3.Connection, op: _MarkDone) -> None:
        conn.execute(
            "UPDATE file SET stage = ? WHERE last_seen_session = ?",
            (op.stage_value, op.session_id),
        )


class Catalog:
    """Open a catalog database, migrate it, and own the writer thread."""

    def __init__(self, path: str | Path, *, batch_size: int = DEFAULT_BATCH_SIZE) -> None:
        self.path = Path(path)
        if self.path.exists() and self.path.is_dir():
            raise IsADirectoryError(self.path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        initial = connect(self.path)
        try:
            apply_migrations(initial)
        finally:
            initial.close()
        self.writer = DbWriter(self.path, batch_size=batch_size)

    def reader(self) -> sqlite3.Connection:
        return connect(self.path)

    def close(self, *, quiet: bool = False) -> None:
        self.writer.close(quiet=quiet)

    def __enter__(self) -> Catalog:
        return self

    def __exit__(self, exc_type: object, exc: object, tb: object) -> None:
        self.close(quiet=exc is not None)
