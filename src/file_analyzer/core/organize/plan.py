"""Build a journaled MOVE plan. Directory creation happens inside the move."""

from __future__ import annotations

import uuid
from collections.abc import Sequence
from dataclasses import replace
from datetime import UTC, datetime

from file_analyzer.core.actions.errors import ActionsError
from file_analyzer.core.actions.fsutil import stat_path
from file_analyzer.core.actions.hashing import hash_file
from file_analyzer.core.actions.models import ActionPlan, MergeOptions, OpType, PlannedOp
from file_analyzer.core.actions.paths import path_is_protected
from file_analyzer.core.organize.errors import OrganizeError
from file_analyzer.core.organize.rules import FileMove


def build_organize_plan(
    moves: Sequence[FileMove],
    *,
    allow_appdata: bool = False,
    protected_paths: tuple[str, ...] = (),
    warnings: Sequence[str] = (),
    plan_id: str | None = None,
    created_at: str | None = None,
) -> ActionPlan:
    """Hash each file and return MOVE operations the existing executor can undo."""
    ops: list[PlannedOp] = []
    extra: list[str] = []
    for move in moves:
        if _protected(move.src, allow_appdata, protected_paths) or _protected(
            move.dst, allow_appdata, protected_paths
        ):
            extra.append(f"skipped protected path {move.src}")
            continue
        try:
            info = stat_path(move.src)
            digest = hash_file(move.src)
        except (OSError, ActionsError) as exc:
            raise OrganizeError(f"could not read {move.src}") from exc
        ops.append(
            PlannedOp(
                seq=0,
                op=OpType.MOVE,
                src=move.src,
                dst=move.dst,
                group_id="organize",
                size=int(info.st_size),
                mtime_ns=int(info.st_mtime_ns),
                expected_hash=digest,
                prior_hash=digest,
                note=move.reason[:200],
            )
        )
    numbered = tuple(replace(op, seq=index) for index, op in enumerate(ops, start=1))
    return ActionPlan(
        plan_id=plan_id or uuid.uuid4().hex,
        created_at=created_at or datetime.now(UTC).isoformat(),
        options=MergeOptions(
            allow_appdata=allow_appdata,
            protected_paths=protected_paths,
        ),
        ops=numbered,
        warnings=tuple(warnings) + tuple(extra),
        skipped_groups=(),
        bytes_reclaimed=0,
        bytes_quarantined=0,
    )


def _protected(path: str, allow_appdata: bool, extra: tuple[str, ...]) -> bool:
    return path_is_protected(path, allow_appdata=allow_appdata, extra_prefixes=extra)
