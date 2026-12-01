from __future__ import annotations

from pathlib import Path

from hypothesis import given, settings
from hypothesis import strategies as st

from file_analyzer.core.scanner.sizegroup import (
    build_exact_groups,
    physical_totals,
    size_collision_groups,
    sql_full_candidate_ids,
    sql_partial_candidate_ids,
    zero_byte_files,
)
from file_analyzer.core.store.db import Catalog, FileRow, NewFile


def _row(
    file_id: int,
    *,
    size: int = 10,
    full: bytes | None = None,
    partial: bytes | None = None,
    file_ref: int | None = None,
    volume_id: int = 1,
) -> FileRow:
    return FileRow(
        id=file_id,
        volume_id=volume_id,
        file_ref=file_id if file_ref is None else file_ref,
        path=f"/p/{file_id}",
        name=f"f{file_id}.bin",
        name_key=f"f{file_id}",
        ext=".bin",
        size=size,
        mtime_ns=1,
        attrs=0,
        stage=3,
        partial_hash=partial,
        full_hash=full,
    )


def test_zero_byte_bucket_and_hardlink_collapse() -> None:
    rows = [
        _row(1, size=0, full=b"a" * 32),
        _row(2, size=0),
        _row(3, size=5, full=b"b" * 32, file_ref=9),
        _row(4, size=5, full=b"b" * 32, file_ref=9),
    ]
    assert {item.id for item in zero_byte_files(rows)} == {1, 2}
    assert size_collision_groups(rows) == []
    assert build_exact_groups(rows) == []


def test_exact_group_reclaimable_counts_hardlink_once() -> None:
    digest = b"\x11" * 32
    rows = [
        _row(1, size=100, full=digest, file_ref=10),
        _row(2, size=100, full=digest, file_ref=10),
        _row(3, size=100, full=digest, file_ref=11),
    ]
    groups = build_exact_groups(rows)
    assert len(groups) == 1
    assert len(groups[0].members) == 3
    assert groups[0].total_size == 200
    assert groups[0].reclaimable == 100
    assert physical_totals(rows[:2]) == (100, 0)


@settings(max_examples=60)
@given(
    st.lists(
        st.tuples(
            st.integers(min_value=1, max_value=4),
            st.integers(min_value=1, max_value=6),
            st.integers(min_value=0, max_value=50),
            st.binary(min_size=32, max_size=32),
            st.booleans(),
        ),
        max_size=25,
    )
)
def test_exact_groups_never_mix_hashes_or_group_one_file(
    specs: list[tuple[int, int, int, bytes, bool]],
) -> None:
    rows = []
    for index, (volume, file_ref, size, digest, keep) in enumerate(specs, start=1):
        rows.append(
            _row(
                index,
                volume_id=volume,
                file_ref=file_ref,
                size=size,
                full=digest if keep else None,
            )
        )
    for group in build_exact_groups(rows):
        hashes = {member.full_hash for member in group.members}
        assert len(hashes) == 1
        assert None not in hashes
        refs = {(member.volume_id, member.file_ref) for member in group.members}
        assert len(refs) >= 2
        assert all(member.size > 0 for member in group.members)


@given(st.integers(min_value=1, max_value=12), st.binary(min_size=32, max_size=32))
def test_hardlinks_alone_are_not_a_group(count: int, digest: bytes) -> None:
    rows = [_row(index, size=20, full=digest, file_ref=4) for index in range(1, count + 1)]
    assert build_exact_groups(rows) == []


def test_sql_candidates_skip_cached_full_hash_and_unique_partial(tmp_path: Path) -> None:
    with Catalog(tmp_path / "c.db") as catalog:
        root_id = catalog.writer.create_root("/data", 1)
        session_id = catalog.writer.create_session(
            root_id=root_id,
            status="running",
            stage="enumerated",
            target_stage=4,
            started_ns=1,
            options_json="{}",
        )

        def add(
            path: str, file_ref: int, size: int, partial: bytes | None, full: bytes | None
        ) -> None:
            catalog.writer.submit_files(
                [
                    NewFile(
                        volume_id=1,
                        file_ref=file_ref,
                        path=path,
                        name=path.rsplit("/", 1)[-1],
                        name_key="n",
                        ext=".bin",
                        size=size,
                        mtime_ns=1,
                        attrs=0,
                        stage=1,
                        partial_hash=partial,
                        full_hash=full,
                        read_error=None,
                        last_seen_session=session_id,
                    )
                ]
            )

        add("/data/a", 1, 8, None, None)
        add("/data/b", 2, 8, None, None)
        add("/data/c", 3, 8, b"same", None)
        add("/data/d", 4, 8, b"same", None)
        add("/data/e", 5, 8, b"solo", None)
        add("/data/f", 6, 9, None, b"full-hash-already")
        add("/data/g", 7, 10, None, None)
        add("/data/z", 8, 0, None, None)
        catalog.writer.flush()
        reader = catalog.reader()
        try:
            partial_ids = set(sql_partial_candidate_ids(reader, session_id))
            placeholders = ",".join("?" for _ in partial_ids)
            names = {
                row[0]
                for row in reader.execute(
                    f"SELECT path FROM file WHERE id IN ({placeholders})",
                    tuple(partial_ids),
                )
            }
            assert names == {"/data/a", "/data/b"}
            full_ids = sql_full_candidate_ids(reader, session_id)
            full_names = {
                row[0]
                for row in reader.execute(
                    f"SELECT path FROM file WHERE id IN ({','.join('?' for _ in full_ids)})",
                    tuple(full_ids),
                )
            }
            assert full_names == {"/data/c", "/data/d"}
        finally:
            reader.close()
