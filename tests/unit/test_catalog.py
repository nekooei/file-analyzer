from __future__ import annotations

import sqlite3
from pathlib import Path

from file_analyzer.core.actions.journal import ACTIONS_SCHEMA_SQL
from file_analyzer.core.models import FileEntry, Status, ValidationResult
from file_analyzer.core.store.catalog import SCHEMA_VERSION, Catalog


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
        assert version is not None and version[0] == "3"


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
    assert version is not None and version[0] == "3"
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
    assert version is not None and version[0] == "3"
    assert {"file_cache", "action_plan", "action_op"} <= names
    assert (cached.partial_hash, cached.full_hash) == ("p1", "f1")
    assert cached.validation == ValidationResult(Status.OK, "image", "fine", 3)

    with Catalog(db) as again:
        version = again.connection.execute(
            "SELECT value FROM meta WHERE key = 'schema_version'"
        ).fetchone()
        assert again.lookup(["/photos/a.jpg"])["/photos/a.jpg"].full_hash == "f1"
    assert version is not None and version[0] == "3"


def test_upgrades_a_v2_catalog(tmp_path: Path) -> None:
    """A version-2 catalog gains file identity columns and the scan checkpoint."""
    assert SCHEMA_VERSION == 3
    db = tmp_path / "v2.db"
    conn = sqlite3.connect(db)
    conn.executescript(_PR1_SCHEMA)
    conn.executescript(ACTIONS_SCHEMA_SQL)
    conn.execute("UPDATE meta SET value = '2' WHERE key = 'schema_version'")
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
        columns = {row[1] for row in cat.connection.execute("PRAGMA table_info(file_cache)")}
        names = {
            row[0]
            for row in cat.connection.execute("SELECT name FROM sqlite_master WHERE type = 'table'")
        }
        cached = cat.lookup(["/photos/a.jpg"])["/photos/a.jpg"]
        assert cat.recover_actions().actions == ()
    assert version is not None and version[0] == "3"
    assert {"volume_id", "file_ref"} <= columns
    assert "scan_session" in names
    assert (cached.partial_hash, cached.full_hash, cached.volume_id, cached.file_ref) == (
        "p1",
        "f1",
        0,
        0,
    )
    assert cached.validation == ValidationResult(Status.OK, "image", "fine", 3)

    with Catalog(db) as again:
        version = again.connection.execute(
            "SELECT value FROM meta WHERE key = 'schema_version'"
        ).fetchone()
        assert again.lookup(["/photos/a.jpg"])["/photos/a.jpg"].full_hash == "f1"
    assert version is not None and version[0] == "3"


def test_file_id_follows_a_rename_and_path_does_not(tmp_path: Path) -> None:
    with Catalog(tmp_path / "c.db") as cat:
        cat.store_identity([("/old/a.bin", 10, 111, "p", "full", 7, 99)])
        moved = cat.resolve([FileEntry("/new/a.bin", 10, 111, volume_id=7, file_ref=99)])
        assert moved["/new/a.bin"].full_hash == "full"
        assert "/old/a.bin" not in cat.lookup(["/old/a.bin"])

        cat.store_hashes([("/old/b.bin", 10, 111, "p2", "full2")])
        stayed = cat.resolve([FileEntry("/new/b.bin", 10, 111)])
        assert "/new/b.bin" not in stayed
        assert cat.lookup(["/old/b.bin"])["/old/b.bin"].full_hash == "full2"


def test_changed_mtime_misses_even_with_the_same_file_id(tmp_path: Path) -> None:
    with Catalog(tmp_path / "c.db") as cat:
        cat.store_identity([("/a.bin", 10, 111, "p", "full", 7, 99)])
        found = cat.resolve([FileEntry("/a.bin", 10, 222, volume_id=7, file_ref=99)])
        cached = found["/a.bin"]
        assert not cached.matches(10, 222)


def test_cancel_checkpoint_is_resumable_until_a_scan_completes(tmp_path: Path) -> None:
    with Catalog(tmp_path / "c.db") as cat:
        session_id = cat.begin_session("/data", "Hashing candidates")
        cat.touch_session(session_id, "Hashing candidates", files_seen=4, hashed_full=1)
        cat.finish_session(session_id, "cancelled", "Hashing candidates")
        session = cat.resumable_session()
        assert session is not None
        assert session.status == "cancelled"
        assert session.root.endswith("/data") or session.root.endswith("\\data")
        assert session.hashed_full == 1
        done = cat.begin_session("/data", "Scanning folders")
        cat.finish_session(done, "completed", "Done")
        assert cat.resumable_session() is None


def test_running_session_is_offered_after_a_crash(tmp_path: Path) -> None:
    db = tmp_path / "c.db"
    with Catalog(db) as cat:
        cat.begin_session("/data", "Scanning folders")
    with Catalog(db) as cat:
        session = cat.resumable_session()
        assert session is not None and session.status == "running"


def test_lookup_many_paths(tmp_path: Path) -> None:
    with Catalog(tmp_path / "c.db") as cat:
        rows = [(f"/f{i}", i, i, f"h{i}", None) for i in range(3000)]
        cat.store_hashes(rows)
        found = cat.lookup(f"/f{i}" for i in range(3000))
        assert len(found) == 3000 and cat.count() == 3000
        cat.forget(["/f1"])
        assert cat.count() == 2999
