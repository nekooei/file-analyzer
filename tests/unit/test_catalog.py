from __future__ import annotations

import sqlite3
from pathlib import Path

from file_analyzer.core.models import Status, ValidationResult
from file_analyzer.core.store.catalog import Catalog


def test_roundtrip_and_invalidation(tmp_path: Path) -> None:
    with Catalog(tmp_path / "c.db") as cat:
        cat.store_hashes([("/x", 10, 111, "p1", None)])
        cat.store_hashes([("/x", 10, 111, None, "f1")])
        cat.store_validations([("/x", 10, 111, ValidationResult(Status.OK, "image", "fine", 7))])
        c = cat.lookup(["/x", "/missing"])["/x"]
        assert (c.partial_hash, c.full_hash) == ("p1", "f1")
        assert c.validation == ValidationResult(Status.OK, "image", "fine", 7)
        assert c.matches(10, 111) and not c.matches(10, 112)

        # File changed: stale hashes and validation must not survive.
        cat.store_hashes([("/x", 10, 222, "p2", None)])
        c = cat.lookup(["/x"])["/x"]
        assert (c.partial_hash, c.full_hash, c.validation) == ("p2", None, None)


def test_action_journal_lives_in_the_catalog(tmp_path: Path) -> None:
    from file_analyzer.core.actions.journal import ACTIONS_SCHEMA_SQL, list_plans

    with Catalog(tmp_path / "c.db") as cat:
        names = {
            row[0]
            for row in cat.connection.execute(
                "SELECT name FROM sqlite_master WHERE type = 'table'"
            )
        }
        assert {"action_plan", "action_op"} <= names
        assert "CREATE TABLE IF NOT EXISTS action_plan" in ACTIONS_SCHEMA_SQL
        assert list_plans(cat.connection) == ()
        assert cat.recover_actions().actions == ()
        version = cat.connection.execute(
            "SELECT value FROM meta WHERE key = 'schema_version'"
        ).fetchone()
        assert version is not None and version[0] == "2"


def test_upgrades_a_version_1_catalog(tmp_path: Path) -> None:
    db = tmp_path / "old.db"
    conn = sqlite3.connect(db)
    conn.execute("CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT NOT NULL)")
    conn.execute("INSERT INTO meta(key, value) VALUES ('schema_version', '1')")
    conn.commit()
    conn.close()
    with Catalog(db) as cat:
        version = cat.connection.execute(
            "SELECT value FROM meta WHERE key = 'schema_version'"
        ).fetchone()
        names = {
            row[0]
            for row in cat.connection.execute("SELECT name FROM sqlite_master WHERE type = 'table'")
        }
    assert version is not None and version[0] == "2"
    assert {"file_cache", "action_plan", "action_op"} <= names


# DDL from the milestone-1 catalog (PR #1, schema version 1), before the action journal.
_PR1_SCHEMA = """
CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);
CREATE TABLE file_cache (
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
CREATE INDEX file_cache_full_hash ON file_cache(full_hash);
"""


def test_upgrades_a_pr1_catalog(tmp_path: Path) -> None:
    """A database written by the scan-engine release migrates to the action journal."""
    db = tmp_path / "pr1.db"
    conn = sqlite3.connect(db)
    conn.executescript(_PR1_SCHEMA)
    conn.execute("INSERT INTO meta(key, value) VALUES ('schema_version', '1')")
    conn.execute(
        "INSERT INTO file_cache(path, size, mtime_ns, partial_hash, full_hash, v_status,"
        " v_validator, v_version, v_detail, last_seen) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        ("/photos/a.jpg", 10, 111, "p1", "f1", "ok", "image", 3, "fine", 1.0),
    )
    conn.commit()
    conn.close()

    with Catalog(db) as cat:
        version = cat.connection.execute(
            "SELECT value FROM meta WHERE key = 'schema_version'"
        ).fetchone()
        names = {
            row[0]
            for row in cat.connection.execute("SELECT name FROM sqlite_master WHERE type = 'table'")
        }
        cached = cat.lookup(["/photos/a.jpg"])["/photos/a.jpg"]
        assert cat.recover_actions().actions == ()
    assert version is not None and version[0] == "2"
    assert {"file_cache", "action_plan", "action_op"} <= names
    assert (cached.partial_hash, cached.full_hash) == ("p1", "f1")
    assert cached.validation == ValidationResult(Status.OK, "image", "fine", 3)

    with Catalog(db) as again:
        version = again.connection.execute(
            "SELECT value FROM meta WHERE key = 'schema_version'"
        ).fetchone()
        assert again.lookup(["/photos/a.jpg"])["/photos/a.jpg"].full_hash == "f1"
    assert version is not None and version[0] == "2"


def test_lookup_many_paths(tmp_path: Path) -> None:
    with Catalog(tmp_path / "c.db") as cat:
        rows = [(f"/f{i}", i, i, f"h{i}", None) for i in range(3000)]
        cat.store_hashes(rows)
        found = cat.lookup(f"/f{i}" for i in range(3000))
        assert len(found) == 3000 and cat.count() == 3000
        cat.forget(["/f1"])
        assert cat.count() == 2999
