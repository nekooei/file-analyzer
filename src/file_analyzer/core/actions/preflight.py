"""Re-check every operation immediately before it is allowed to run."""

from __future__ import annotations

import os
import shutil
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Literal

from file_analyzer.core.actions.errors import ActionsError
from file_analyzer.core.actions.fsutil import exists, is_writable, stat_path
from file_analyzer.core.actions.hashing import hash_file, hashes_equal
from file_analyzer.core.actions.models import ActionPlan, OpType, PlannedOp
from file_analyzer.core.actions.paths import parent_dir, path_is_protected, path_key, same_path
from file_analyzer.core.platform.fsops import FsOps

Severity = Literal["blocking", "warning", "skip"]
_REMOVALS = {OpType.RECYCLE, OpType.QUARANTINE_MOVE, OpType.DELETE_PERMANENT}
_PLACEMENTS = {OpType.MOVE, OpType.RENAME, OpType.QUARANTINE_MOVE}


@dataclass(frozen=True, slots=True)
class PreflightIssue:
    seq: int | None
    severity: Severity
    code: str
    message: str
    path: str | None = None


@dataclass(frozen=True, slots=True)
class PreflightResult:
    issues: tuple[PreflightIssue, ...]

    @property
    def blocking(self) -> tuple[PreflightIssue, ...]:
        return tuple(issue for issue in self.issues if issue.severity == "blocking")

    @property
    def skip_seqs(self) -> frozenset[int]:
        return frozenset(
            issue.seq for issue in self.issues if issue.severity == "skip" and issue.seq is not None
        )

    @property
    def ok(self) -> bool:
        return not self.blocking


class ExecutionRefused(ActionsError):  # noqa: N818
    """Execute will not start while blocking preflight issues remain."""

    def __init__(self, result: PreflightResult) -> None:
        super().__init__(f"{len(result.blocking)} blocking preflight issue(s)")
        self.result = result


def preflight(plan: ActionPlan, *, fsops: FsOps) -> PreflightResult:
    issues: list[PreflightIssue] = []
    options = plan.options
    for op in plan.ops:
        issues.extend(
            _check_op(plan.ops, op, fsops, options.allow_appdata, options.protected_paths)
        )
        if op.op == OpType.DELETE_PERMANENT and not options.allow_permanent_delete:
            issues.append(
                _issue(
                    op, "blocking", "permanent_disabled", "permanent delete is not enabled", op.src
                )
            )
    issues.extend(_free_space(plan.ops, fsops))
    return PreflightResult(tuple(issues))


def _check_op(
    ops: Sequence[PlannedOp],
    op: PlannedOp,
    fsops: FsOps,
    allow_appdata: bool,
    extra: tuple[str, ...],
) -> list[PreflightIssue]:
    found: list[PreflightIssue] = []
    if path_is_protected(op.src, allow_appdata=allow_appdata, extra_prefixes=extra):
        found.append(_issue(op, "blocking", "protected_path", "source is protected", op.src))
    if (
        op.dst
        and op.op != OpType.HARDLINK_REPLACE
        and path_is_protected(op.dst, allow_appdata=allow_appdata, extra_prefixes=extra)
    ):
        found.append(_issue(op, "blocking", "protected_path", "destination is protected", op.dst))
    if not exists(op.src):
        if op.op in _REMOVALS:
            found.append(_issue(op, "skip", "missing_source", "source is already gone", op.src))
        else:
            found.append(_issue(op, "blocking", "missing_source", "source is missing", op.src))
        return found
    if not is_writable(parent_dir(op.src)):
        found.append(
            _issue(op, "blocking", "permission", "source directory is not writable", op.src)
        )
    if op.dst and op.op in _PLACEMENTS:
        if not is_writable(parent_dir(op.dst)):
            found.append(
                _issue(op, "blocking", "permission", "destination is not writable", op.dst)
            )
        if exists(op.dst) and not _earlier_removes(ops, op.seq, op.dst):
            found.append(
                _issue(op, "blocking", "destination_exists", "destination already exists", op.dst)
            )
    if op.op == OpType.HARDLINK_REPLACE and not is_writable(parent_dir(op.src)):
        found.append(
            _issue(op, "blocking", "permission", "hardlink directory is not writable", op.src)
        )
    content_hash = op.prior_hash if op.op == OpType.HARDLINK_REPLACE else op.expected_hash
    if not content_hash:
        found.append(_issue(op, "blocking", "unverified", "source hash is not verified", op.src))
    else:
        found.extend(_check_current(op, content_hash))
    if fsops.is_locked(op.src):
        found.append(_issue(op, "blocking", "locked", "file is open in another process", op.src))
    if op.op == OpType.HARDLINK_REPLACE:
        found.extend(_check_hardlink(ops, op, fsops))
    if op.anchor_path and op.op in _REMOVALS | {OpType.HARDLINK_REPLACE}:
        found.extend(_check_anchor(ops, op))
    return found


def _check_current(op: PlannedOp, content_hash: str) -> list[PreflightIssue]:
    info = stat_path(op.src)
    if info.st_size == op.size and info.st_mtime_ns == op.mtime_ns:
        return []
    actual = hash_file(op.src)
    if hashes_equal(actual, content_hash):
        return [
            _issue(
                op,
                "warning",
                "metadata_drift",
                "size or mtime changed; content hash still matches",
                op.src,
            )
        ]
    return [_issue(op, "skip", "hash_mismatch", "content changed since the plan was built", op.src)]


def _check_anchor(ops: Sequence[PlannedOp], op: PlannedOp) -> list[PreflightIssue]:
    anchor = op.anchor_path
    if anchor is None:
        return []
    if same_path(anchor, op.src):
        return [
            _issue(op, "blocking", "last_copy", "operation would remove the surviving copy", op.src)
        ]
    if _earlier_writes(ops, op.seq, anchor):
        return []
    if not exists(anchor):
        return [_issue(op, "blocking", "anchor_missing", "surviving copy is missing", anchor)]
    if not op.anchor_hash:
        return [_issue(op, "blocking", "unverified", "surviving copy hash is not verified", anchor)]
    info = stat_path(anchor)
    size_ok = op.anchor_size is None or info.st_size == op.anchor_size
    mtime_ok = op.anchor_mtime_ns is None or info.st_mtime_ns == op.anchor_mtime_ns
    if size_ok and mtime_ok:
        return []
    if hashes_equal(hash_file(anchor), op.anchor_hash):
        return [
            _issue(
                op,
                "warning",
                "metadata_drift",
                "surviving copy metadata changed; hash still matches",
                anchor,
            )
        ]
    return [_issue(op, "blocking", "anchor_hash", "surviving copy content changed", anchor)]


def _check_hardlink(ops: Sequence[PlannedOp], op: PlannedOp, fsops: FsOps) -> list[PreflightIssue]:
    anchor = op.anchor_path or op.src
    probe = anchor if exists(anchor) else parent_dir(anchor)
    try:
        same = fsops.same_volume(op.src, probe)
    except OSError as exc:
        return [_issue(op, "blocking", "cross_volume", f"could not compare volumes: {exc}", op.src)]
    if not same:
        return [_issue(op, "blocking", "cross_volume", "hardlink requires the same volume", op.src)]
    supported = _ntfs(probe)
    if supported is False:
        return [_issue(op, "blocking", "not_ntfs", "hardlinks require NTFS", op.src)]
    del ops
    return []


def _ntfs(path: str) -> bool | None:
    if os.name != "nt":
        return True
    try:
        from file_analyzer.core.platform.win.links import volume_is_ntfs
    except OSError:
        return None
    try:
        return volume_is_ntfs(path)
    except OSError:
        return None


def _free_space(ops: Sequence[PlannedOp], fsops: FsOps) -> list[PreflightIssue]:
    needed: dict[str, int] = {}
    anchors: dict[str, str] = {}
    for op in ops:
        if op.op not in _PLACEMENTS or not op.dst or not exists(op.src):
            continue
        probe = op.dst if exists(op.dst) else parent_dir(op.dst)
        try:
            if fsops.same_volume(op.src, probe):
                continue
            device = str(stat_path(probe).st_dev)
        except OSError:
            continue
        needed[device] = needed.get(device, 0) + op.size
        anchors.setdefault(device, probe)
    issues: list[PreflightIssue] = []
    for device, nbytes in needed.items():
        probe = anchors[device]
        usage = shutil.disk_usage(probe if exists(probe) else parent_dir(probe))
        if usage.free < nbytes:
            issues.append(
                PreflightIssue(
                    seq=None,
                    severity="blocking",
                    code="no_space",
                    message=f"need {nbytes} bytes free but only {usage.free} are available",
                    path=probe,
                )
            )
    return issues


def _earlier_removes(ops: Sequence[PlannedOp], seq: int, path: str) -> bool:
    key = path_key(path)
    for op in ops:
        if op.seq >= seq:
            break
        if path_key(op.src) == key and op.op in _REMOVALS | {OpType.MOVE, OpType.RENAME}:
            return True
    return False


def _earlier_writes(ops: Sequence[PlannedOp], seq: int, path: str) -> bool:
    key = path_key(path)
    for op in ops:
        if op.seq >= seq:
            break
        if op.dst and path_key(op.dst) == key and op.op in {OpType.MOVE, OpType.RENAME}:
            return True
    return False


def _issue(
    op: PlannedOp, severity: Severity, code: str, message: str, path: str | None
) -> PreflightIssue:
    return PreflightIssue(seq=op.seq, severity=severity, code=code, message=message, path=path)
