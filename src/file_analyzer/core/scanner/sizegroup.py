"""Size-collision candidates, hardlink collapse, and exact duplicate groups.

Zero-byte files are a separate bucket and are never hashed. Paths that share
``(volume_id, file_ref)`` are one physical file (hardlinks): they do not form
a duplicate group on their own, and they count once toward reclaimable bytes.
"""

from __future__ import annotations

import sqlite3
from collections import defaultdict
from collections.abc import Sequence
from dataclasses import dataclass

from file_analyzer.core.store.db import FileRow, _as_int


@dataclass(frozen=True)
class ExactGroup:
    key: str
    members: tuple[FileRow, ...]
    total_size: int
    reclaimable: int


def zero_byte_files(files: Sequence[FileRow]) -> list[FileRow]:
    return [item for item in files if item.size == 0]


def size_collision_groups(files: Sequence[FileRow]) -> list[list[FileRow]]:
    """Files with the same size, size > 0, and at least two physical file ids."""
    by_size: dict[int, list[FileRow]] = defaultdict(list)
    for item in files:
        if item.size > 0:
            by_size[item.size].append(item)
    groups: list[list[FileRow]] = []
    for members in by_size.values():
        refs = {(member.volume_id, member.file_ref) for member in members}
        if len(refs) > 1:
            groups.append(members)
    return groups


def physical_totals(members: Sequence[FileRow]) -> tuple[int, int]:
    """Return ``(total unique bytes, reclaimable)``.

    Reclaimable keeps the largest physical copy and drops the rest. Hardlink
    paths that share a file id contribute once.
    """
    seen: dict[tuple[int, int], int] = {}
    for member in members:
        seen.setdefault((member.volume_id, member.file_ref), member.size)
    if not seen:
        return (0, 0)
    total = sum(seen.values())
    return (total, total - max(seen.values()))


def build_exact_groups(files: Sequence[FileRow]) -> list[ExactGroup]:
    """Group byte-identical files. One full hash per group, at least two file ids."""
    buckets: dict[bytes, list[FileRow]] = defaultdict(list)
    for item in files:
        if item.size <= 0 or item.full_hash is None:
            continue
        buckets[item.full_hash].append(item)
    groups: list[ExactGroup] = []
    for digest, members in buckets.items():
        refs = {(member.volume_id, member.file_ref) for member in members}
        if len(refs) < 2:
            continue
        total, reclaimable = physical_totals(members)
        ordered = tuple(sorted(members, key=lambda member: member.id))
        groups.append(
            ExactGroup(
                key=f"exact:{digest.hex()}",
                members=ordered,
                total_size=total,
                reclaimable=reclaimable,
            )
        )
    groups.sort(key=lambda group: group.key)
    return groups


def sql_partial_candidate_ids(conn: sqlite3.Connection, session_id: int) -> list[int]:
    """File ids in a size collision that still need a partial hash.

    A stored full hash is enough: the file is not read again.
    """
    rows = conn.execute(
        """
        SELECT f.id
        FROM file AS f
        WHERE f.last_seen_session = ?
          AND f.size > 0
          AND f.partial_hash IS NULL
          AND f.full_hash IS NULL
          AND f.read_error IS NULL
          AND f.size IN (
              SELECT size FROM (
                  SELECT DISTINCT size, volume_id, file_ref
                  FROM file
                  WHERE last_seen_session = ? AND size > 0
              )
              GROUP BY size
              HAVING COUNT(*) > 1
          )
        """,
        (session_id, session_id),
    ).fetchall()
    return [_as_int(row[0]) for row in rows]


def sql_full_candidate_ids(conn: sqlite3.Connection, session_id: int) -> list[int]:
    """File ids whose partial hash still collides with a different physical file."""
    rows = conn.execute(
        """
        SELECT f.id
        FROM file AS f
        WHERE f.last_seen_session = ?
          AND f.size > 0
          AND f.partial_hash IS NOT NULL
          AND f.full_hash IS NULL
          AND f.read_error IS NULL
          AND EXISTS (
              SELECT 1
              FROM file AS g
              WHERE g.last_seen_session = f.last_seen_session
                AND g.size = f.size
                AND g.partial_hash = f.partial_hash
                AND NOT (g.volume_id = f.volume_id AND g.file_ref = f.file_ref)
          )
        """,
        (session_id,),
    ).fetchall()
    return [_as_int(row[0]) for row in rows]
