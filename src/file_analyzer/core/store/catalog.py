from __future__ import annotations

import os
import sqlite3
import sys
import time
from collections.abc import Iterable, Iterator
from dataclasses import dataclass
from pathlib import Path

from ..actions.journal import ACTIONS_SCHEMA_SQL, RecoveryReport, recover
from ..models import Status, ValidationResult
from ..platform.fsops import FsOps, get_fsops

SCHEMA_VERSION = 2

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

    def matches(self, size: int, mtime_ns: int) -> bool:
        return self.size == size and self.mtime_ns == mtime_ns


class Catalog:
    """SQLite cache of per-file hashes and validation results.

    A cached value is reused only while (path, size, mtime) is unchanged, so
    a rescan mostly costs a directory walk. All writes go through one
    connection owned by the scan thread.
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
        self._conn.execute(
            "UPDATE meta SET value = ? WHERE key = 'schema_version'",
            (str(SCHEMA_VERSION),),
        )
        self._conn.commit()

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
            f" v_version, v_detail FROM file_cache WHERE path IN ({marks})",
            batch,
        )
        for path, size, mtime, ph, fh, vs, vv, vver, vd in rows:
            validation = None
            if vs is not None:
                validation = ValidationResult(Status(vs), vv or "", vd or "", vver or 1)
            yield path, CachedFile(path, size, mtime, ph, fh, validation)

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

    def count(self) -> int:
        row = self._conn.execute("SELECT COUNT(*) FROM file_cache").fetchone()
        if row is None:
            return 0
        return int(row[0])
