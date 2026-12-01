from __future__ import annotations

import os
import sqlite3
import sys
import time
from collections.abc import Iterable, Iterator
from dataclasses import dataclass
from pathlib import Path

from ..actions.journal import ACTIONS_SCHEMA_SQL, RecoveryReport, recover
from ..models import FileEntry, Status, ValidationResult
from ..platform.fsops import FsOps, get_fsops

SCHEMA_VERSION = 3

_SCHEMA = """
CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS file_cache (
    path         TEXT PRIMARY KEY,
    size         INTEGER NOT NULL,
    mtime_ns     INTEGER NOT NULL,
    partial_hash TEXT,
    full_hash    TEXT,
    v_status     TEXT,
    v_validator  TEXT,
    v_version    INTEGER,
    v_detail     TEXT,
    last_seen    REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS file_cache_full_hash ON file_cache(full_hash);
"""

_LOOKUP_BATCH = 900  # stays under SQLite's default host-parameter limit


def default_data_dir() -> Path:
    if sys.platform == "win32":
        base = os.environ.get("LOCALAPPDATA") or str(Path.home() / "AppData" / "Local")
        return Path(base) / "FileAnalyzer"
    base = os.environ.get("XDG_DATA_HOME") or str(Path.home() / ".local" / "share")
    return Path(base) / "file-analyzer"


@dataclass(slots=True)
class CachedFile:
    path: str
    size: int
    mtime_ns: int
    partial_hash: str | None
    full_hash: str | None
    validation: ValidationResult | None
    volume_id: int = 0
    file_ref: int = 0

    def matches(self, size: int, mtime_ns: int) -> bool:
        return self.size == size and self.mtime_ns == mtime_ns


@dataclass(slots=True)
class ScanSession:
    """A scan that was cancelled or is still marked running after a crash."""

    id: int
    root: str
    status: str
    stage: str
    files_seen: int
    hashed_full: int


_SESSION_SQL = """
CREATE TABLE IF NOT EXISTS scan_session (
    id INTEGER PRIMARY KEY,
    root TEXT NOT NULL,
    status TEXT NOT NULL,
    stage TEXT NOT NULL,
    started REAL NOT NULL,
    updated REAL NOT NULL,
    files_seen INTEGER NOT NULL DEFAULT 0,
    hashed_full INTEGER NOT NULL DEFAULT 0
);
"""


class Catalog:
    """SQLite cache of per-file hashes and validation results.

    A cached hash is reused when path, size, and mtime are unchanged. On
    Windows a moved or renamed file is also recognized by NTFS volume id and
    file index when those are non-zero. An interrupted scan is recorded in
    ``scan_session`` so the next launch can resume without rehashing files
    whose cache key is unchanged. All writes go through one connection owned
    by the scan thread.
    """

    def __init__(self, db_path: str | os.PathLike[str]) -> None:
        self.path = str(db_path)
        if self.path != ":memory:":
            Path(self.path).parent.mkdir(parents=True, exist_ok=True)
        self._conn = sqlite3.connect(self.path, timeout=30.0)
        self._conn.execute("PRAGMA journal_mode=WAL")
        self._conn.execute("PRAGMA synchronous=NORMAL")
        self._conn.executescript(_SCHEMA)
        self._conn.execute(
            "INSERT OR IGNORE INTO meta(key, value) VALUES ('schema_version', '1')",
        )
        self._conn.commit()
        self._migrate()

    def close(self) -> None:
        self._conn.close()

    @property
    def connection(self) -> sqlite3.Connection:
        """The catalog connection. Journal writes must stay on this thread."""
        return self._conn

    def recover_actions(self, fsops: FsOps | None = None) -> RecoveryReport:
        """Resolve action-journal rows left pending by a crash."""
        return recover(self._conn, fsops if fsops is not None else get_fsops())

    def _migrate(self) -> None:
        row = self._conn.execute(
            "SELECT value FROM meta WHERE key = 'schema_version'"
        ).fetchone()
        version = int(row[0]) if row is not None else 0
        if version >= SCHEMA_VERSION:
            return
        if version < 2:
            self._conn.executescript(ACTIONS_SCHEMA_SQL)
        if version < 3:
            self._migrate_v3()
        self._conn.execute(
            "UPDATE meta SET value = ? WHERE key = 'schema_version'",
            (str(SCHEMA_VERSION),),
        )
        self._conn.commit()

    def _migrate_v3(self) -> None:
        columns = {row[1] for row in self._conn.execute("PRAGMA table_info(file_cache)")}
        if "volume_id" not in columns:
            self._conn.execute(
                "ALTER TABLE file_cache ADD COLUMN volume_id INTEGER NOT NULL DEFAULT 0"
            )
        if "file_ref" not in columns:
            self._conn.execute(
                "ALTER TABLE file_cache ADD COLUMN file_ref INTEGER NOT NULL DEFAULT 0"
            )
        self._conn.execute(
            "CREATE INDEX IF NOT EXISTS file_cache_identity ON file_cache(volume_id, file_ref)"
        )
        self._conn.executescript(_SESSION_SQL)

    def __enter__(self) -> Catalog:
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()

    def lookup(self, paths: Iterable[str]) -> dict[str, CachedFile]:
        out: dict[str, CachedFile] = {}
        batch: list[str] = []
        for p in paths:
            batch.append(p)
            if len(batch) >= _LOOKUP_BATCH:
                out.update(self._lookup_batch(batch))
                batch = []
        if batch:
            out.update(self._lookup_batch(batch))
        return out

    def _lookup_batch(self, batch: list[str]) -> Iterator[tuple[str, CachedFile]]:
        marks = ",".join("?" * len(batch))
        rows = self._conn.execute(
            "SELECT path, size, mtime_ns, partial_hash, full_hash, v_status, v_validator,"
            f" v_version, v_detail, volume_id, file_ref FROM file_cache WHERE path IN ({marks})",
            batch,
        )
        for path, size, mtime, ph, fh, vs, vv, vver, vd, volume_id, file_ref in rows:
            validation = None
            if vs is not None:
                validation = ValidationResult(Status(vs), vv or "", vd or "", vver or 1)
            yield path, CachedFile(
                path, size, mtime, ph, fh, validation, int(volume_id), int(file_ref)
            )

    def resolve(self, entries: Iterable[FileEntry]) -> dict[str, CachedFile]:
        """Cache rows for ``entries``, following an NTFS file id across a rename.

        A zero file id uses path + size + mtime only. One matching id whose old
        path is not in this scan is rewritten to the current path.
        """
        items = list(entries)
        found = self.lookup(entry.path for entry in items)
        current = {entry.path for entry in items}
        identity_updates: list[tuple[int, int, str]] = []
        pending: list[FileEntry] = []
        for entry in items:
            cached = found.get(entry.path)
            if cached is not None and cached.matches(entry.size, entry.mtime_ns):
                if entry.file_ref and (
                    cached.volume_id != entry.volume_id or cached.file_ref != entry.file_ref
                ):
                    identity_updates.append((entry.volume_id, entry.file_ref, entry.path))
                    cached.volume_id = entry.volume_id
                    cached.file_ref = entry.file_ref
                continue
            if entry.volume_id and entry.file_ref:
                pending.append(entry)
        if identity_updates:
            self._conn.executemany(
                "UPDATE file_cache SET volume_id = ?, file_ref = ? WHERE path = ?",
                identity_updates,
            )
        if pending:
            self._resolve_identity(pending, found, current)
        if identity_updates or pending:
            self._conn.commit()
        return found

    def _resolve_identity(
        self,
        pending: list[FileEntry],
        found: dict[str, CachedFile],
        current: set[str],
    ) -> None:
        keys = list({(entry.volume_id, entry.file_ref) for entry in pending})
        grouped: dict[tuple[int, int], list[CachedFile]] = {}
        for cached in self._identity_rows(keys):
            grouped.setdefault((cached.volume_id, cached.file_ref), []).append(cached)
        for entry in pending:
            rows = [
                row
                for row in grouped.get((entry.volume_id, entry.file_ref), ())
                if row.matches(entry.size, entry.mtime_ns)
            ]
            if len(rows) != 1:
                continue
            old = rows[0]
            if old.path == entry.path or old.path in current or entry.path in found:
                continue
            self._conn.execute(
                "UPDATE file_cache SET path = ?, volume_id = ?, file_ref = ?, last_seen = ?"
                " WHERE path = ?",
                (entry.path, entry.volume_id, entry.file_ref, time.time(), old.path),
            )
            found[entry.path] = CachedFile(
                entry.path,
                old.size,
                old.mtime_ns,
                old.partial_hash,
                old.full_hash,
                old.validation,
                entry.volume_id,
                entry.file_ref,
            )

    def _identity_rows(self, keys: list[tuple[int, int]]) -> list[CachedFile]:
        out: list[CachedFile] = []
        for start in range(0, len(keys), 200):
            chunk = keys[start : start + 200]
            marks = ",".join("(?, ?)" for _ in chunk)
            params: list[int] = [value for pair in chunk for value in pair]
            rows = self._conn.execute(
                "SELECT path, size, mtime_ns, partial_hash, full_hash, v_status, v_validator,"
                " v_version, v_detail, volume_id, file_ref FROM file_cache"
                f" WHERE file_ref != 0 AND (volume_id, file_ref) IN ({marks})",
                params,
            )
            for path, size, mtime, ph, fh, vs, vv, vver, vd, volume_id, file_ref in rows:
                validation = None
                if vs is not None:
                    validation = ValidationResult(Status(vs), vv or "", vd or "", vver or 1)
                out.append(
                    CachedFile(
                        path, size, mtime, ph, fh, validation, int(volume_id), int(file_ref)
                    )
                )
        return out

    def store_hashes(self, rows: Iterable[tuple[str, int, int, str | None, str | None]]) -> None:
        """Upsert (path, size, mtime_ns, partial_hash, full_hash).

        If size/mtime changed, any stale hashes and validation are dropped.
        """
        now = time.time()
        self._conn.executemany(
            """
            INSERT INTO file_cache(path, size, mtime_ns, partial_hash, full_hash, last_seen)
            VALUES (?, ?, ?, ?, ?, ?)
            ON CONFLICT(path) DO UPDATE SET
                partial_hash = CASE WHEN size = excluded.size AND mtime_ns = excluded.mtime_ns
                                    THEN COALESCE(excluded.partial_hash, partial_hash)
                                    ELSE excluded.partial_hash END,
                full_hash    = CASE WHEN size = excluded.size AND mtime_ns = excluded.mtime_ns
                                    THEN COALESCE(excluded.full_hash, full_hash)
                                    ELSE excluded.full_hash END,
                v_status     = CASE WHEN size = excluded.size AND mtime_ns = excluded.mtime_ns
                                    THEN v_status ELSE NULL END,
                size = excluded.size,
                mtime_ns = excluded.mtime_ns,
                last_seen = excluded.last_seen
            """,
            ((p, s, m, ph, fh, now) for p, s, m, ph, fh in rows),
        )
        self._conn.commit()

    def store_identity(
        self,
        rows: Iterable[tuple[str, int, int, str | None, str | None, int, int]],
    ) -> None:
        """Upsert hashes plus NTFS identity. A zero file id clears a stale id."""
        now = time.time()
        self._conn.executemany(
            """
            INSERT INTO file_cache(
                path, size, mtime_ns, partial_hash, full_hash, volume_id, file_ref, last_seen)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(path) DO UPDATE SET
                partial_hash = CASE WHEN size = excluded.size AND mtime_ns = excluded.mtime_ns
                                    THEN COALESCE(excluded.partial_hash, partial_hash)
                                    ELSE excluded.partial_hash END,
                full_hash    = CASE WHEN size = excluded.size AND mtime_ns = excluded.mtime_ns
                                    THEN COALESCE(excluded.full_hash, full_hash)
                                    ELSE excluded.full_hash END,
                v_status     = CASE WHEN size = excluded.size AND mtime_ns = excluded.mtime_ns
                                    THEN v_status ELSE NULL END,
                v_validator  = CASE WHEN size = excluded.size AND mtime_ns = excluded.mtime_ns
                                    THEN v_validator ELSE NULL END,
                v_version    = CASE WHEN size = excluded.size AND mtime_ns = excluded.mtime_ns
                                    THEN v_version ELSE NULL END,
                v_detail     = CASE WHEN size = excluded.size AND mtime_ns = excluded.mtime_ns
                                    THEN v_detail ELSE NULL END,
                volume_id = excluded.volume_id,
                file_ref = excluded.file_ref,
                size = excluded.size,
                mtime_ns = excluded.mtime_ns,
                last_seen = excluded.last_seen
            """,
            ((p, s, m, ph, fh, vol, ref, now) for p, s, m, ph, fh, vol, ref in rows),
        )
        self._conn.commit()

    def store_validations(self, rows: Iterable[tuple[str, int, int, ValidationResult]]) -> None:
        now = time.time()
        self._conn.executemany(
            """
            INSERT INTO file_cache(path, size, mtime_ns, v_status, v_validator, v_version,
                                   v_detail, last_seen)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(path) DO UPDATE SET
                partial_hash = CASE WHEN size = excluded.size AND mtime_ns = excluded.mtime_ns
                                    THEN partial_hash ELSE NULL END,
                full_hash    = CASE WHEN size = excluded.size AND mtime_ns = excluded.mtime_ns
                                    THEN full_hash ELSE NULL END,
                size = excluded.size, mtime_ns = excluded.mtime_ns,
                v_status = excluded.v_status, v_validator = excluded.v_validator,
                v_version = excluded.v_version, v_detail = excluded.v_detail,
                last_seen = excluded.last_seen
            """,
            (
                (p, s, m, v.status.value, v.validator, v.version, v.detail, now)
                for p, s, m, v in rows
            ),
        )
        self._conn.commit()

    def forget(self, paths: Iterable[str]) -> None:
        self._conn.executemany("DELETE FROM file_cache WHERE path = ?", ((p,) for p in paths))
        self._conn.commit()

    def begin_session(self, root: str, stage: str) -> int:
        now = time.time()
        cursor = self._conn.execute(
            "INSERT INTO scan_session(root, status, stage, started, updated)"
            " VALUES (?, 'running', ?, ?, ?)",
            (os.path.abspath(root), stage, now, now),
        )
        self._conn.commit()
        row_id = cursor.lastrowid
        if row_id is None:
            raise RuntimeError("scan session was not created")
        return int(row_id)

    def touch_session(
        self, session_id: int, stage: str, files_seen: int = 0, hashed_full: int = 0
    ) -> None:
        self._conn.execute(
            "UPDATE scan_session SET stage = ?, updated = ?, files_seen = ?, hashed_full = ?"
            " WHERE id = ?",
            (stage, time.time(), files_seen, hashed_full, session_id),
        )
        self._conn.commit()

    def finish_session(self, session_id: int, status: str, stage: str) -> None:
        self._conn.execute(
            "UPDATE scan_session SET status = ?, stage = ?, updated = ? WHERE id = ?",
            (status, stage, time.time(), session_id),
        )
        self._conn.commit()

    def resumable_session(self) -> ScanSession | None:
        """The latest scan if it was cancelled or is still running (a crash)."""
        row = self._conn.execute(
            "SELECT id, root, status, stage, files_seen, hashed_full FROM scan_session"
            " ORDER BY id DESC LIMIT 1"
        ).fetchone()
        if row is None:
            return None
        session_id, root, status, stage, files_seen, hashed_full = row
        if status not in ("running", "cancelled"):
            return None
        return ScanSession(
            int(session_id), str(root), str(status), str(stage), int(files_seen), int(hashed_full)
        )

    def count(self) -> int:
        row = self._conn.execute("SELECT COUNT(*) FROM file_cache").fetchone()
        return 0 if row is None else int(row[0])
