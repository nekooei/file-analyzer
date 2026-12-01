from __future__ import annotations

import sqlite3
from pathlib import Path

import pytest

from file_analyzer.core.store.db import (
    Catalog,
    GroupInsert,
    HashUpdate,
    MemberInsert,
    NewFile,
    apply_migrations,
    connect,
    migrations_dir,
    schema_path,
    sql_statements,
)


def test_schema_file_matches_initial_migration() -> None:
    assert schema_path().read_text(encoding="utf-8") == (
        migrations_dir() / "0001_initial.sql"
    ).read_text(encoding="utf-8")


def test_migrations_set_user_version_once(tmp_path: Path) -> None:
    conn = connect(tmp_path / "catalog.db")
    try:
        assert apply_migrations(conn) == 1
        assert apply_migrations(conn) == 1
        assert conn.execute("PRAGMA user_version").fetchone()[0] == 1
        tables = {
            row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")
        }
        assert {"scan_root", "scan_session", "file", "dup_group", "dup_member"} <= tables
        assert "validation" not in tables
        assert "action_plan" not in tables
        indexes = {
            row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type='index'")
        }
        assert {
            "idx_file_size",
            "idx_file_full_hash",
            "idx_file_name_ext",
            "idx_file_volume_ref",
        } <= indexes
    finally:
        conn.close()


def test_pragmas_wal_normal_and_foreign_keys(tmp_path: Path) -> None:
    with Catalog(tmp_path / "catalog.db") as catalog:
        conn = catalog.reader()
        try:
            assert str(conn.execute("PRAGMA journal_mode").fetchone()[0]).lower() == "wal"
            assert conn.execute("PRAGMA synchronous").fetchone()[0] == 1
            assert conn.execute("PRAGMA foreign_keys").fetchone()[0] == 1
        finally:
            conn.close()


def test_ordered_migrations_and_rollback(tmp_path: Path) -> None:
    folder = tmp_path / "migrations"
    folder.mkdir()
    (folder / "0001_alpha.sql").write_text(
        "-- keep ; inside a comment line off to the side\n"
        "CREATE TABLE ok(a TEXT);\n"
        "INSERT INTO ok(a) VALUES ('a;b');\n",
        encoding="utf-8",
    )
    (folder / "0002_beta.sql").write_text("CREATE TABLE extra(b INTEGER);\n", encoding="utf-8")
    conn = connect(tmp_path / "t.db")
    try:
        assert apply_migrations(conn, folder) == 2
        assert conn.execute("SELECT a FROM ok").fetchone()[0] == "a;b"
        assert apply_migrations(conn, folder) == 2
    finally:
        conn.close()

    bad = tmp_path / "bad"
    bad.mkdir()
    (bad / "0001_broken.sql").write_text(
        "CREATE TABLE ok(a INTEGER);\nCREATE TABLE ok(a INTEGER);\n",
        encoding="utf-8",
    )
    conn = connect(tmp_path / "bad.db")
    try:
        with pytest.raises(sqlite3.Error):
            apply_migrations(conn, bad)
        assert conn.execute("PRAGMA user_version").fetchone()[0] == 0
        names = {
            row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")
        }
        assert "ok" not in names
    finally:
        conn.close()


def test_sql_statements_keep_quoted_semicolons() -> None:
    script = "INSERT INTO t(a) VALUES ('a;b');\n-- comment ; here\nSELECT 1;\n"
    assert sql_statements(script) == ["INSERT INTO t(a) VALUES ('a;b')", "SELECT 1"]


def test_foreign_keys_and_future_kinds(tmp_path: Path) -> None:
    conn = connect(tmp_path / "c.db")
    try:
        apply_migrations(conn)
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute(
                "INSERT INTO dup_member (group_id, file_id, role) VALUES (1, 1, 'undecided')"
            )
        conn.execute("INSERT INTO scan_root (path, created_ns) VALUES ('/r', 1)")
        conn.execute(
            """
            INSERT INTO scan_session (
                root_id, status, stage, target_stage, started_ns, updated_ns
            ) VALUES (1, 'running', 'start', 4, 1, 1)
            """
        )
        conn.execute(
            """
            INSERT INTO file (
                volume_id, file_ref, path, name, name_key, ext, size, mtime_ns, stage,
                last_seen_session
            ) VALUES (1, 2, '/r/a', 'a', 'a', '.txt', 3, 4, 1, 1)
            """
        )
        conn.execute(
            """
            INSERT INTO dup_group (session_id, kind, key, total_size, reclaimable)
            VALUES (1, 'similar_image', 'img:1', 3, 0)
            """
        )
        for role in ("keep", "remove", "undecided"):
            conn.execute("DELETE FROM dup_member")
            conn.execute(
                "INSERT INTO dup_member (group_id, file_id, role, reason) VALUES (1, 1, ?, ?)",
                (role, "because"),
            )
        conn.execute("DELETE FROM file WHERE id = 1")
        assert conn.execute("SELECT COUNT(*) FROM dup_member").fetchone()[0] == 0
    finally:
        conn.close()


def _new_file(session_id: int, index: int) -> NewFile:
    return NewFile(
        volume_id=1,
        file_ref=index + 1,
        path=f"/data/f{index}",
        name=f"f{index}.bin",
        name_key=f"f{index}",
        ext=".bin",
        size=index + 1,
        mtime_ns=10,
        attrs=0o100644,
        stage=1,
        partial_hash=None,
        full_hash=None,
        read_error=None,
        last_seen_session=session_id,
    )


def test_writer_batches_and_hides_rows_until_flush(tmp_path: Path) -> None:
    with Catalog(tmp_path / "c.db", batch_size=1000) as catalog:
        root_id = catalog.writer.create_root("/data", 1)
        session_id = catalog.writer.create_session(
            root_id=root_id,
            status="running",
            stage="start",
            target_stage=4,
            started_ns=1,
            options_json="{}",
        )
        first = [_new_file(session_id, index) for index in range(10)]
        catalog.writer.submit_files(first)
        reader = catalog.reader()
        try:
            assert reader.execute("SELECT COUNT(*) FROM file").fetchone()[0] == 0
        finally:
            reader.close()
        catalog.writer.flush()
        reader = catalog.reader()
        try:
            assert reader.execute("SELECT COUNT(*) FROM file").fetchone()[0] == 10
        finally:
            reader.close()

        more = [_new_file(session_id, index) for index in range(10, 2510)]
        catalog.writer.submit_files(more)
        catalog.writer.flush()
        assert catalog.writer.rows_written == 2510
        assert catalog.writer.file_transactions == 4
        reader = catalog.reader()
        try:
            assert reader.execute("SELECT COUNT(*) FROM file").fetchone()[0] == 2510
        finally:
            reader.close()

        catalog.writer.submit_hashes(
            [
                HashUpdate(
                    file_id=1, stage=3, partial_hash=b"p", full_hash=b"f" * 16, read_error=None
                )
            ]
        )
        catalog.writer.flush()
        reader = catalog.reader()
        try:
            row = reader.execute("SELECT full_hash, stage FROM file WHERE id = 1").fetchone()
            assert row is not None
            assert row[0] == b"f" * 16
            assert row[1] == 3
        finally:
            reader.close()

        catalog.writer.replace_groups(
            [
                GroupInsert(
                    session_id=session_id,
                    kind="exact",
                    key="exact:abc",
                    total_size=3,
                    reclaimable=1,
                    members=(
                        MemberInsert(1, "undecided", "exact"),
                        MemberInsert(2, "undecided", "exact"),
                    ),
                )
            ]
        )
        reader = catalog.reader()
        try:
            assert reader.execute("SELECT COUNT(*) FROM dup_group").fetchone()[0] == 1
            assert reader.execute("SELECT COUNT(*) FROM dup_member").fetchone()[0] == 2
        finally:
            reader.close()
