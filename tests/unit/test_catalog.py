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


def test_lookup_many_paths(tmp_path: Path) -> None:
    with Catalog(tmp_path / "c.db") as cat:
        rows = [(f"/f{i}", i, i, f"h{i}", None) for i in range(3000)]
        cat.store_hashes(rows)
        found = cat.lookup(f"/f{i}" for i in range(3000))
        assert len(found) == 3000 and cat.count() == 3000
        cat.forget(["/f1"])
        assert cat.count() == 2999
