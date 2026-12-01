"""Adapt scan groups to the safe-actions engine and preview a plan.

Planning and the dry-run preview never change user files. Execution and undo
live in ``executor`` and ``undo`` and are journaled in the catalog database.
"""

from __future__ import annotations

import os
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Literal

from file_analyzer.core.actions.hashing import hash_file
from file_analyzer.core.actions.models import (
    ActionPlan,
    Member,
    MergeGroup,
    MergeOptions,
    OpType,
    PlannedOp,
)
from file_analyzer.core.actions.paths import drives_conflict, path_key
from file_analyzer.core.actions.plan import build_merge_plan
from file_analyzer.core.actions.planlog import PlanLog
from file_analyzer.core.actions.preflight import PreflightIssue, preflight
from file_analyzer.core.models import DuplicateGroup, GroupMember, GroupState, Status
from file_analyzer.core.platform.fsops import FsOps, get_fsops

RoleName = Literal["keep", "remove", "undecided"]

_SKIP_TEXT = {
    "needs_review": "Needs review",
    "no_healthy_copy": "No healthy copy",
    "keeper_count": "No single copy selected to keep",
    "keeper_unverified": "Kept copy hash is not verified",
    "keeper_protected": "Kept copy is in a protected location",
    "last_copy": "Would remove the last copy",
    "protected_path": "Touches a protected path",
    "duplicate_path": "Duplicate path in the group",
    "destination_protected": "Final location is a protected path",
    "destination_unverified": "Final location is not hash-verified",
}

_WOULD = {
    OpType.RECYCLE: "dry run: would send to the Recycle Bin",
    OpType.QUARANTINE_MOVE: "dry run: would move to quarantine",
    OpType.HARDLINK_REPLACE: "dry run: would replace with a hardlink",
    OpType.DELETE_PERMANENT: "dry run: would delete permanently",
    OpType.MOVE: "dry run: would move the kept copy",
    OpType.RENAME: "dry run: would rename the kept copy",
}

_HARDLINK_VOLUME = "Hardlinks only work when every copy is on the same NTFS volume."


@dataclass(frozen=True, slots=True)
class AdaptedPlan:
    plan: ActionPlan
    reasons: dict[str, str]
    group_notes: dict[str, str]


@dataclass(frozen=True, slots=True)
class PlannedView:
    seq: int
    op: str
    status: str
    path: str
    size: int
    keeper: str
    reason: str
    message: str


@dataclass(frozen=True, slots=True)
class PlanPreview:
    plan_id: str
    views: tuple[PlannedView, ...]
    skipped_groups: tuple[tuple[str, str], ...]
    warnings: tuple[str, ...]
    blocking: tuple[str, ...]
    log_path: str | None
    json_log_path: str | None
    reclaimable: int
    quarantined: int

    def counts(self) -> dict[str, int]:
        out: dict[str, int] = {}
        for view in self.views:
            out[view.status] = out.get(view.status, 0) + 1
        return out


def adapt_groups(
    groups: Sequence[DuplicateGroup],
    options: MergeOptions | None = None,
    *,
    fsops: FsOps | None = None,
    plan_id: str | None = None,
) -> AdaptedPlan:
    """Turn decided duplicate groups into an :class:`ActionPlan`."""
    resolved = options if options is not None else MergeOptions()
    host = fsops if fsops is not None else get_fsops()
    merge_groups: list[MergeGroup] = []
    reasons: dict[str, str] = {}
    notes: dict[str, str] = {}
    for index, group in enumerate(groups):
        gid = f"g{index:04d}"
        members = [_to_member(member) for member in group.members]
        for member in group.members:
            if member.reason:
                reasons[path_key(member.entry.path)] = member.reason
        notes[gid] = group.note or _group_label(group)
        merge_groups.append(
            MergeGroup(
                group_id=gid,
                members=tuple(members),
                needs_review=group.state is GroupState.NEEDS_REVIEW,
                no_healthy_copy=group.state is GroupState.NO_HEALTHY_COPY,
            )
        )
    plan = build_merge_plan(merge_groups, resolved, fsops=host, plan_id=plan_id)
    return AdaptedPlan(plan=plan, reasons=reasons, group_notes=notes)


def preview_plan(
    adapted: AdaptedPlan,
    *,
    fsops: FsOps | None = None,
    log_dir: str | os.PathLike[str] | None = None,
) -> PlanPreview:
    """Pre-flight the plan and write a dry-run log. Does not change user files."""
    plan = adapted.plan
    host = fsops if fsops is not None else get_fsops()
    checked = preflight(plan, fsops=host)
    skip_reason = _messages(checked.issues, "skip")
    fail_reason = _messages(checked.issues, "blocking")
    views = [
        _view(op, adapted, skip_reason, fail_reason)
        for op in plan.ops
    ]
    skipped = tuple(
        (
            adapted.group_notes.get(item.group_id, item.group_id),
            _SKIP_TEXT.get(item.reason, item.reason),
        )
        for item in plan.skipped_groups
    )
    blocking = tuple(issue.message for issue in checked.blocking)
    log_path, json_path = _write_preview_log(plan.plan_id, views, skipped, log_dir)
    quarantine = OpType.QUARANTINE_MOVE.value
    reclaimable = sum(
        view.size for view in views if view.status == "planned" and view.op != quarantine
    )
    quarantined = sum(
        view.size for view in views if view.status == "planned" and view.op == quarantine
    )
    return PlanPreview(
        plan_id=plan.plan_id,
        views=tuple(views),
        skipped_groups=skipped,
        warnings=plan.warnings,
        blocking=blocking,
        log_path=log_path,
        json_log_path=json_path,
        reclaimable=reclaimable,
        quarantined=quarantined,
    )


def hardlink_available(
    groups: Sequence[DuplicateGroup],
    fsops: FsOps | None = None,
) -> tuple[bool, str]:
    """Whether every removable copy can be replaced by a hardlink of its keeper."""
    host = fsops if fsops is not None else get_fsops()
    pairs: list[tuple[str, str]] = []
    for group in groups:
        if group.state is not GroupState.READY:
            continue
        keeper = group.keeper
        if keeper is None:
            continue
        for member in group.members:
            if member.role.value != "remove" or member is keeper:
                continue
            pairs.append((member.entry.path, keeper.entry.path))
    if not pairs:
        return False, "No files would be replaced with a hardlink."
    for src, keeper_path in pairs:
        if drives_conflict(src, keeper_path) or not _same_volume(host, src, keeper_path):
            return False, _HARDLINK_VOLUME
    if os.name == "nt" and not _volume_is_ntfs(pairs[0][1]):
        return False, "Hardlinks require an NTFS volume."
    return True, "Replace each removed copy with a hardlink to the kept file."


def _to_member(member: GroupMember) -> Member:
    role: RoleName
    raw = member.role.value
    if raw == "keep":
        role = "keep"
    elif raw == "remove":
        role = "remove"
    else:
        role = "undecided"
    return Member(
        path=member.entry.path,
        expected_hash=_expected_hash(member),
        size=member.entry.size,
        mtime_ns=member.entry.mtime_ns,
        role=role,
        corrupt=member.status in (Status.CORRUPT, Status.SUSPECT),
    )


def _expected_hash(member: GroupMember) -> str | None:
    """Use the scan hash, or hash an unchanged file the scan did not fully hash."""
    if member.entry.full_hash:
        return member.entry.full_hash
    try:
        info = os.stat(member.entry.path)
    except OSError:
        return None
    if info.st_size != member.entry.size or info.st_mtime_ns != member.entry.mtime_ns:
        return None
    try:
        return hash_file(member.entry.path)
    except OSError:
        return None


def _group_label(group: DuplicateGroup) -> str:
    keeper = group.keeper
    if keeper is not None:
        return keeper.entry.path
    if group.members:
        return group.members[0].entry.path
    return group.key


def _view(
    op: PlannedOp,
    adapted: AdaptedPlan,
    skip_reason: dict[int, str],
    fail_reason: dict[int, str],
) -> PlannedView:
    if op.seq in fail_reason:
        status = "failed"
        message = fail_reason[op.seq]
    elif op.seq in skip_reason:
        status = "skipped"
        message = skip_reason[op.seq]
    else:
        status = "planned"
        message = _WOULD.get(op.op, "dry run")
    return PlannedView(
        seq=op.seq,
        op=op.op.value,
        status=status,
        path=op.src,
        size=op.size,
        keeper=op.anchor_path or "",
        reason=adapted.reasons.get(path_key(op.src), op.note),
        message=message,
    )


def _messages(issues: Sequence[PreflightIssue], severity: str) -> dict[int, str]:
    found: dict[int, list[str]] = {}
    for issue in issues:
        if issue.severity != severity or issue.seq is None:
            continue
        found.setdefault(issue.seq, []).append(issue.message)
    return {seq: "; ".join(parts) for seq, parts in found.items()}


def _write_preview_log(
    plan_id: str,
    views: Sequence[PlannedView],
    skipped: Sequence[tuple[str, str]],
    log_dir: str | os.PathLike[str] | None,
) -> tuple[str | None, str | None]:
    if log_dir is None:
        return None, None
    log = PlanLog(str(log_dir), plan_id)
    counts: dict[str, int] = {}
    for view in views:
        counts[view.status] = counts.get(view.status, 0) + 1
    log.event("info", "dry run", dry_run=True, **counts)
    for view in views:
        log.event(
            "info",
            f"{view.status} {view.op} {view.path}",
            dry_run=True,
            seq=view.seq,
            status=view.status,
            note=view.message,
        )
    for label, why in skipped:
        log.event("info", f"group skipped: {label}: {why}", dry_run=True)
    return log.text_path, log.json_path


def _same_volume(fsops: FsOps, left: str, right: str) -> bool:
    try:
        return fsops.same_volume(left, right)
    except OSError:
        return False


def _volume_is_ntfs(path: str) -> bool:
    from file_analyzer.core.platform.win.links import volume_is_ntfs

    try:
        return volume_is_ntfs(path)
    except OSError:
        return False
