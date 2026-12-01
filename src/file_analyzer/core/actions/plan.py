"""Build a merge plan. Planning never touches the filesystem."""

from __future__ import annotations

import csv
import io
import json
import uuid
from collections.abc import Sequence
from dataclasses import replace
from datetime import UTC, datetime

from file_analyzer.core.actions.errors import PlanError
from file_analyzer.core.actions.hashing import normalize_hash
from file_analyzer.core.actions.models import (
    ActionPlan,
    DryRunReport,
    HardlinkBackup,
    KeepLocation,
    Member,
    MergeGroup,
    MergeOptions,
    OpType,
    OthersDisposition,
    PlannedOp,
    SkippedGroup,
)
from file_analyzer.core.actions.paths import (
    base_name,
    drives_conflict,
    is_within,
    join_dir,
    parent_dir,
    path_is_protected,
    path_key,
    quarantine_destination,
    same_path,
)
from file_analyzer.core.platform.fsops import FsOps

_RECLAIM = {OpType.RECYCLE, OpType.DELETE_PERMANENT, OpType.HARDLINK_REPLACE}


class _SkipGroup(Exception):  # noqa: N818
    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


def build_merge_plan(
    groups: Sequence[MergeGroup],
    options: MergeOptions | None = None,
    *,
    fsops: FsOps | None = None,
    plan_id: str | None = None,
    created_at: str | None = None,
) -> ActionPlan:
    """Turn keeper/member groups into an explicit, reversible operation list."""
    resolved = options if options is not None else MergeOptions()
    _validate_options(resolved)
    chosen_id = plan_id or uuid.uuid4().hex
    stamp = created_at or datetime.now(UTC).isoformat()
    ops: list[PlannedOp] = []
    warnings: list[str] = []
    skipped: list[SkippedGroup] = []
    for group in groups:
        group_ops, group_warnings, skip = _plan_group(group, resolved, fsops, chosen_id)
        warnings.extend(group_warnings)
        if skip is not None:
            skipped.append(skip)
            continue
        ops.extend(group_ops)
    numbered = tuple(replace(op, seq=index) for index, op in enumerate(ops, start=1))
    if any(op.op == OpType.DELETE_PERMANENT for op in numbered):
        warnings.append("permanent delete cannot be undone")
    reclaimed, quarantined = _totals(numbered)
    return ActionPlan(
        plan_id=chosen_id,
        created_at=stamp,
        options=resolved,
        ops=numbered,
        warnings=tuple(warnings),
        skipped_groups=tuple(skipped),
        bytes_reclaimed=reclaimed,
        bytes_quarantined=quarantined,
    )


def dry_run(plan: ActionPlan) -> DryRunReport:
    return DryRunReport(
        plan_id=plan.plan_id,
        op_count=len(plan.ops),
        bytes_reclaimed=plan.bytes_reclaimed,
        bytes_quarantined=plan.bytes_quarantined,
        warnings=plan.warnings,
        skipped_groups=plan.skipped_groups,
        ops=plan.ops,
    )


def format_dry_run(plan: ActionPlan) -> str:
    lines = [
        f"plan {plan.plan_id}",
        (
            f"ops {len(plan.ops)}  bytes_reclaimed {plan.bytes_reclaimed}"
            f"  bytes_quarantined {plan.bytes_quarantined}"
        ),
    ]
    lines.extend(f"warning: {warning}" for warning in plan.warnings)
    lines.extend(f"skipped {item.group_id}: {item.reason}" for item in plan.skipped_groups)
    for op in plan.ops:
        dst = f" -> {op.dst}" if op.dst else ""
        lines.append(f"{op.seq:4d}  {op.op.value:<20}  {op.src}{dst}")
    return "\n".join(lines) + "\n"


def plan_to_json(plan: ActionPlan) -> str:
    return json.dumps(_plan_payload(plan), indent=2, ensure_ascii=False)


def plan_from_json(payload: str) -> ActionPlan:
    raw: object = json.loads(payload)
    data = _as_object(raw, "plan")
    ops_raw = data.get("ops")
    if not isinstance(ops_raw, list):
        raise PlanError("plan ops must be a list")
    ops = tuple(_op_from_json(_as_object(item, "op")) for item in ops_raw)
    warnings_raw = data.get("warnings", [])
    skipped_raw = data.get("skipped_groups", [])
    if not isinstance(warnings_raw, list) or not isinstance(skipped_raw, list):
        raise PlanError("plan warnings must be lists")
    reclaimed, quarantined = _totals(ops)
    return ActionPlan(
        plan_id=_need_str(data, "plan_id"),
        created_at=_need_str(data, "created_at"),
        options=_options_from_json(_as_object(data.get("options"), "options")),
        ops=ops,
        warnings=tuple(_need_text(item) for item in warnings_raw),
        skipped_groups=tuple(
            _skip_from_json(_as_object(item, "skipped group")) for item in skipped_raw
        ),
        bytes_reclaimed=reclaimed,
        bytes_quarantined=quarantined,
    )


def plan_to_csv(plan: ActionPlan) -> str:
    buffer = io.StringIO(newline="")
    writer = csv.writer(buffer, lineterminator="\n")
    writer.writerow(
        [
            "seq",
            "op",
            "src",
            "dst",
            "group_id",
            "size",
            "expected_hash",
            "prior_hash",
            "note",
            "bytes_reclaimed",
            "bytes_quarantined",
            "warnings",
        ]
    )
    warning_text = " | ".join(plan.warnings)
    for op in plan.ops:
        writer.writerow(
            [
                op.seq,
                op.op.value,
                op.src,
                op.dst or "",
                op.group_id,
                op.size,
                op.expected_hash or "",
                op.prior_hash or "",
                op.note,
                plan.bytes_reclaimed,
                plan.bytes_quarantined,
                warning_text,
            ]
        )
    if not plan.ops:
        writer.writerow(
            [
                "",
                "SUMMARY",
                "",
                "",
                "",
                0,
                "",
                "",
                "",
                plan.bytes_reclaimed,
                plan.bytes_quarantined,
                warning_text,
            ]
        )
    return buffer.getvalue()


def surviving_paths(members: Sequence[Member], ops: Sequence[PlannedOp]) -> set[str]:
    """Paths that still hold a copy after *ops*. Empty means the last copy is gone."""
    alive = {path_key(member.path) for member in members}
    for op in ops:
        src = path_key(op.src)
        if op.op in (OpType.MOVE, OpType.RENAME) and op.dst:
            alive.discard(src)
            alive.add(path_key(op.dst))
        elif op.op in (OpType.RECYCLE, OpType.QUARANTINE_MOVE, OpType.DELETE_PERMANENT):
            alive.discard(src)
    return alive


def _validate_options(options: MergeOptions) -> None:
    if options.others == OthersDisposition.PERMANENT_DELETE and not options.allow_permanent_delete:
        raise PlanError("permanent delete requires allow_permanent_delete=True")
    if options.hardlink_backup not in ("recycle", "quarantine"):
        raise PlanError("hardlink_backup must be recycle or quarantine")
    allow = options.allow_appdata
    extra = options.protected_paths
    if options.keep_location == KeepLocation.PREFERRED_FOLDER:
        if not options.preferred_folder:
            raise PlanError("preferred_folder is required")
        if path_is_protected(options.preferred_folder, allow_appdata=allow, extra_prefixes=extra):
            raise PlanError("preferred folder is a protected path")
    if options.keep_location == KeepLocation.CHOSEN_FOLDER:
        if not options.chosen_folder:
            raise PlanError("chosen_folder is required")
        if path_is_protected(options.chosen_folder, allow_appdata=allow, extra_prefixes=extra):
            raise PlanError("chosen folder is a protected path")
    if options.quarantine_root and path_is_protected(
        options.quarantine_root, allow_appdata=allow, extra_prefixes=extra
    ):
        raise PlanError("quarantine root is a protected path")


def _plan_group(
    group: MergeGroup,
    options: MergeOptions,
    fsops: FsOps | None,
    plan_id: str,
) -> tuple[list[PlannedOp], list[str], SkippedGroup | None]:
    warnings: list[str] = []
    gid = group.group_id
    if group.needs_review and not group.force:
        return [], warnings, SkippedGroup(gid, "needs_review")
    if group.no_healthy_copy and not group.force:
        return [], warnings, SkippedGroup(gid, "no_healthy_copy")
    if group.force and (group.needs_review or group.no_healthy_copy):
        warnings.append(f"{gid}: included by explicit per-group force")
    members = _dedupe(group.members)
    if members is None:
        return [], warnings, SkippedGroup(gid, "duplicate_path")
    keepers = [member for member in members if member.role == "keep"]
    if len(keepers) != 1:
        return [], warnings, SkippedGroup(gid, "keeper_count")
    keeper = keepers[0]
    if _protected(keeper.path, options):
        return [], warnings, SkippedGroup(gid, "keeper_protected")
    if not keeper.expected_hash:
        return [], warnings, SkippedGroup(gid, "keeper_unverified")
    try:
        final_path, setup, setup_warnings = _resolve_location(
            group.group_id, members, keeper, options, plan_id
        )
    except _SkipGroup as exc:
        return [], warnings, SkippedGroup(gid, exc.reason)
    warnings.extend(setup_warnings)
    disposed = {path_key(op.src) for op in setup}
    removals: list[PlannedOp] = []
    for member in members:
        if same_path(member.path, keeper.path) or path_key(member.path) in disposed:
            continue
        if member.role != "remove":
            continue
        if _protected(member.path, options):
            warnings.append(f"{gid}: skipping protected path: {member.path}")
            continue
        if not member.expected_hash:
            warnings.append(f"{gid}: skipping unverified member: {member.path}")
            continue
        kind, note = _removal_kind(member, keeper, final_path, options, fsops)
        if note:
            warnings.append(f"{gid}: {note}: {member.path}")
        removals.append(
            _removal_op(
                member, kind, keeper, final_path, options, plan_id, gid, note or "remove duplicate"
            )
        )
    planned = setup + removals
    if not surviving_paths(members, planned):
        warnings.append(f"{gid}: refused because it would remove the last copy")
        return [], warnings, SkippedGroup(gid, "last_copy")
    for op in planned:
        if _protected(op.src, options) or (op.dst is not None and _protected(op.dst, options)):
            warnings.append(f"{gid}: refused because an operation touches a protected path")
            return [], warnings, SkippedGroup(gid, "protected_path")
    return planned, warnings, None


def _dedupe(members: Sequence[Member]) -> tuple[Member, ...] | None:
    seen: set[str] = set()
    normalized: list[Member] = []
    for member in members:
        path = _canon(member.path)
        key = path_key(path)
        if key in seen:
            return None
        seen.add(key)
        normalized.append(
            replace(member, path=path, expected_hash=normalize_hash(member.expected_hash))
        )
    return tuple(normalized)


def _resolve_location(
    group_id: str,
    members: Sequence[Member],
    keeper: Member,
    options: MergeOptions,
    plan_id: str,
) -> tuple[str, list[PlannedOp], list[str]]:
    if options.keep_location == KeepLocation.IN_PLACE:
        return keeper.path, [], []
    if options.keep_location == KeepLocation.PREFERRED_FOLDER:
        folder = options.preferred_folder or ""
        donor = _donor(members, folder, keeper)
        warnings: list[str] = []
        dest = donor.path if donor is not None else join_dir(folder, base_name(keeper.path))
        if donor is None:
            warnings.append(
                f"{group_id}: no copy in the preferred folder; the keeper will be moved there"
            )
        ops, more = _relocate_keeper(group_id, members, keeper, dest, options, plan_id)
        return dest if not same_path(keeper.path, dest) else keeper.path, ops, warnings + more
    folder = options.chosen_folder or ""
    dest = join_dir(folder, base_name(keeper.path))
    ops, more = _relocate_keeper(group_id, members, keeper, dest, options, plan_id)
    final = keeper.path if same_path(keeper.path, dest) else dest
    return final, ops, more


def _donor(members: Sequence[Member], folder: str, keeper: Member) -> Member | None:
    under = [member for member in members if is_within(member.path, folder)]
    if not under:
        return None
    for member in under:
        if same_path(member.path, keeper.path):
            return keeper
    verified = [member for member in under if member.expected_hash]
    pool = verified or under
    return min(pool, key=lambda member: (len(member.path), member.path.casefold()))


def _relocate_keeper(
    group_id: str,
    members: Sequence[Member],
    keeper: Member,
    dest: str,
    options: MergeOptions,
    plan_id: str,
) -> tuple[list[PlannedOp], list[str]]:
    if same_path(keeper.path, dest):
        return [], []
    if _protected(dest, options):
        raise _SkipGroup("destination_protected")
    ops: list[PlannedOp] = []
    occupant = next((member for member in members if same_path(member.path, dest)), None)
    if occupant is not None and not same_path(occupant.path, keeper.path):
        if _protected(occupant.path, options):
            raise _SkipGroup("destination_protected")
        if not occupant.expected_hash:
            raise _SkipGroup("destination_unverified")
        kind = (
            OthersDisposition.QUARANTINE
            if options.others == OthersDisposition.QUARANTINE
            else OthersDisposition.RECYCLE
        )
        ops.append(
            _removal_op(
                occupant,
                kind,
                keeper,
                keeper.path,
                options,
                plan_id,
                group_id,
                "clear the final location",
            )
        )
    op_type = OpType.RENAME if same_path(parent_dir(keeper.path), parent_dir(dest)) else OpType.MOVE
    ops.append(
        PlannedOp(
            seq=0,
            op=op_type,
            src=keeper.path,
            dst=dest,
            group_id=group_id,
            size=keeper.size,
            mtime_ns=keeper.mtime_ns,
            expected_hash=keeper.expected_hash,
            prior_hash=keeper.expected_hash,
            note="place the keeper at its final location",
        )
    )
    return ops, []


def _removal_kind(
    member: Member,
    keeper: Member,
    final_path: str,
    options: MergeOptions,
    fsops: FsOps | None,
) -> tuple[OthersDisposition, str]:
    if member.corrupt:
        if options.others == OthersDisposition.QUARANTINE:
            return OthersDisposition.QUARANTINE, ""
        if options.others in (OthersDisposition.HARDLINK, OthersDisposition.PERMANENT_DELETE):
            return OthersDisposition.RECYCLE, "corrupt member recycled instead"
        return OthersDisposition.RECYCLE, ""
    if options.others == OthersDisposition.RECYCLE:
        return OthersDisposition.RECYCLE, ""
    if options.others == OthersDisposition.QUARANTINE:
        return OthersDisposition.QUARANTINE, ""
    if options.others == OthersDisposition.PERMANENT_DELETE:
        return OthersDisposition.PERMANENT_DELETE, ""
    if drives_conflict(member.path, final_path) or drives_conflict(member.path, keeper.path):
        return OthersDisposition.RECYCLE, "different volume; recycled instead of hardlink"
    if fsops is not None:
        try:
            if not fsops.same_volume(member.path, final_path) or not fsops.same_volume(
                member.path, keeper.path
            ):
                return OthersDisposition.RECYCLE, "different volume; recycled instead of hardlink"
        except OSError:
            pass
    return OthersDisposition.HARDLINK, ""


def _removal_op(
    member: Member,
    kind: OthersDisposition,
    keeper: Member,
    anchor: str,
    options: MergeOptions,
    plan_id: str,
    group_id: str,
    note: str,
) -> PlannedOp:
    anchor_mtime = keeper.mtime_ns if same_path(anchor, keeper.path) else None
    base = PlannedOp(
        seq=0,
        op=OpType.RECYCLE,
        src=member.path,
        dst=None,
        group_id=group_id,
        size=member.size,
        mtime_ns=member.mtime_ns,
        expected_hash=member.expected_hash,
        prior_hash=member.expected_hash,
        anchor_path=anchor,
        anchor_hash=keeper.expected_hash,
        anchor_size=keeper.size,
        anchor_mtime_ns=anchor_mtime,
        note=note,
    )
    if kind == OthersDisposition.QUARANTINE:
        return replace(
            base,
            op=OpType.QUARANTINE_MOVE,
            dst=quarantine_destination(member.path, plan_id, options.quarantine_root),
        )
    if kind == OthersDisposition.PERMANENT_DELETE:
        return replace(base, op=OpType.DELETE_PERMANENT)
    if kind == OthersDisposition.HARDLINK:
        backup_path = None
        if options.hardlink_backup == "quarantine":
            backup_path = quarantine_destination(member.path, plan_id, options.quarantine_root)
        return replace(
            base,
            op=OpType.HARDLINK_REPLACE,
            dst=member.path,
            expected_hash=keeper.expected_hash,
            backup=options.hardlink_backup,
            backup_path=backup_path,
        )
    return base


def _protected(path: str, options: MergeOptions) -> bool:
    return path_is_protected(
        path, allow_appdata=options.allow_appdata, extra_prefixes=options.protected_paths
    )


def _canon(path: str) -> str:
    from file_analyzer.core.actions.paths import canonical

    return canonical(path)


def _totals(ops: Sequence[PlannedOp]) -> tuple[int, int]:
    reclaimed = sum(op.size for op in ops if op.op in _RECLAIM)
    quarantined = sum(op.size for op in ops if op.op == OpType.QUARANTINE_MOVE)
    return reclaimed, quarantined


def _plan_payload(plan: ActionPlan) -> dict[str, object]:
    return {
        "plan_id": plan.plan_id,
        "created_at": plan.created_at,
        "options": _options_payload(plan.options),
        "ops": [_op_payload(op) for op in plan.ops],
        "warnings": list(plan.warnings),
        "skipped_groups": [
            {"group_id": item.group_id, "reason": item.reason} for item in plan.skipped_groups
        ],
        "bytes_reclaimed": plan.bytes_reclaimed,
        "bytes_quarantined": plan.bytes_quarantined,
    }


def _options_payload(options: MergeOptions) -> dict[str, object]:
    return {
        "keep_location": options.keep_location.value,
        "preferred_folder": options.preferred_folder,
        "chosen_folder": options.chosen_folder,
        "others": options.others.value,
        "allow_permanent_delete": options.allow_permanent_delete,
        "allow_appdata": options.allow_appdata,
        "protected_paths": list(options.protected_paths),
        "quarantine_root": options.quarantine_root,
        "hardlink_backup": options.hardlink_backup,
    }


def _op_payload(op: PlannedOp) -> dict[str, object]:
    return {
        "seq": op.seq,
        "op": op.op.value,
        "src": op.src,
        "dst": op.dst,
        "group_id": op.group_id,
        "size": op.size,
        "mtime_ns": op.mtime_ns,
        "expected_hash": op.expected_hash,
        "prior_hash": op.prior_hash,
        "anchor_path": op.anchor_path,
        "anchor_hash": op.anchor_hash,
        "anchor_size": op.anchor_size,
        "anchor_mtime_ns": op.anchor_mtime_ns,
        "backup": op.backup,
        "backup_path": op.backup_path,
        "note": op.note,
    }


def _as_object(value: object, label: str) -> dict[str, object]:
    if not isinstance(value, dict):
        raise PlanError(f"{label} must be an object")
    out: dict[str, object] = {}
    for key, item in value.items():
        if not isinstance(key, str):
            raise PlanError(f"{label} keys must be strings")
        out[key] = item
    return out


def _need_str(data: dict[str, object], key: str) -> str:
    value = data.get(key)
    if not isinstance(value, str) or not value:
        raise PlanError(f"{key} must be a string")
    return value


def _need_text(value: object) -> str:
    if not isinstance(value, str):
        raise PlanError("expected a string")
    return value


def _opt_str(data: dict[str, object], key: str) -> str | None:
    value = data.get(key)
    if value is None:
        return None
    if not isinstance(value, str):
        raise PlanError(f"{key} must be a string or null")
    return value


def _need_int(data: dict[str, object], key: str) -> int:
    value = data.get(key)
    if isinstance(value, bool) or not isinstance(value, int):
        raise PlanError(f"{key} must be an integer")
    return value


def _opt_int(data: dict[str, object], key: str) -> int | None:
    value = data.get(key)
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, int):
        raise PlanError(f"{key} must be an integer or null")
    return value


def _need_bool(data: dict[str, object], key: str) -> bool:
    value = data.get(key)
    if not isinstance(value, bool):
        raise PlanError(f"{key} must be a boolean")
    return value


def _options_from_json(data: dict[str, object]) -> MergeOptions:
    paths = data.get("protected_paths", [])
    if not isinstance(paths, list) or not all(isinstance(item, str) for item in paths):
        raise PlanError("protected_paths must be a list of strings")
    backup = _need_str(data, "hardlink_backup")
    if backup == "recycle":
        hardlink_backup: HardlinkBackup = "recycle"
    elif backup == "quarantine":
        hardlink_backup = "quarantine"
    else:
        raise PlanError("hardlink_backup must be recycle or quarantine")
    return MergeOptions(
        keep_location=KeepLocation(_need_str(data, "keep_location")),
        preferred_folder=_opt_str(data, "preferred_folder"),
        chosen_folder=_opt_str(data, "chosen_folder"),
        others=OthersDisposition(_need_str(data, "others")),
        allow_permanent_delete=_need_bool(data, "allow_permanent_delete"),
        allow_appdata=_need_bool(data, "allow_appdata"),
        protected_paths=tuple(item for item in paths if isinstance(item, str)),
        quarantine_root=_opt_str(data, "quarantine_root"),
        hardlink_backup=hardlink_backup,
    )


def _op_from_json(data: dict[str, object]) -> PlannedOp:
    return PlannedOp(
        seq=_need_int(data, "seq"),
        op=OpType(_need_str(data, "op")),
        src=_need_str(data, "src"),
        dst=_opt_str(data, "dst"),
        group_id=_need_str(data, "group_id"),
        size=_need_int(data, "size"),
        mtime_ns=_need_int(data, "mtime_ns"),
        expected_hash=_opt_str(data, "expected_hash"),
        prior_hash=_opt_str(data, "prior_hash"),
        anchor_path=_opt_str(data, "anchor_path"),
        anchor_hash=_opt_str(data, "anchor_hash"),
        anchor_size=_opt_int(data, "anchor_size"),
        anchor_mtime_ns=_opt_int(data, "anchor_mtime_ns"),
        backup=_opt_str(data, "backup"),
        backup_path=_opt_str(data, "backup_path"),
        note=_opt_str(data, "note") or "",
    )


def _skip_from_json(data: dict[str, object]) -> SkippedGroup:
    return SkippedGroup(group_id=_need_str(data, "group_id"), reason=_need_str(data, "reason"))
