"""Perform one journaled operation and classify a pending row after a crash."""

from __future__ import annotations

import time
from collections.abc import Callable
from typing import Literal

from file_analyzer.core.actions.errors import GuardrailError, UndoError, VerifyError
from file_analyzer.core.actions.fsutil import (
    copy_file,
    exists,
    file_size,
    makedirs,
    nlink,
    relocate,
    replace_file,
    unlink,
)
from file_analyzer.core.actions.hashing import hash_file, hashes_equal, normalize_hash
from file_analyzer.core.actions.models import MergeOptions, OpType, PlannedOp
from file_analyzer.core.actions.paths import (
    join_dir,
    parent_dir,
    path_is_protected,
    path_key,
    same_path,
)
from file_analyzer.core.platform.fsops import FsOps

Persist = Callable[[dict[str, object]], None]
Resolution = Literal["completed", "not_started", "rolled_back", "failed"]
_DESTRUCTIVE = {
    OpType.RECYCLE,
    OpType.QUARANTINE_MOVE,
    OpType.DELETE_PERMANENT,
    OpType.HARDLINK_REPLACE,
}


def initial_info(op: PlannedOp) -> dict[str, object]:
    return {
        "stage": "started",
        "started_at": time.time(),
        "anchor_path": op.anchor_path,
        "anchor_hash": op.anchor_hash,
        "prior_hash": op.prior_hash,
        "backup": op.backup,
        "backup_path": op.backup_path,
        "quarantine_path": op.dst if op.op == OpType.QUARANTINE_MOVE else op.backup_path,
        "group_id": op.group_id,
        "note": op.note,
        "size": op.size,
        "mtime_ns": op.mtime_ns,
    }


def perform_op(
    op: PlannedOp,
    info: dict[str, object],
    *,
    fsops: FsOps,
    options: MergeOptions,
    persist: Persist,
    anchor_hashes: dict[str, str],
) -> dict[str, object]:
    _guard(op, options, anchor_hashes)
    if op.op in (OpType.MOVE, OpType.RENAME, OpType.QUARANTINE_MOVE):
        updated = _perform_relocate(op, info)
    elif op.op == OpType.RECYCLE:
        updated = _perform_recycle(op, info, fsops)
    elif op.op == OpType.DELETE_PERMANENT:
        updated = _perform_delete(op, info, options)
    elif op.op == OpType.HARDLINK_REPLACE:
        updated = _perform_hardlink(op, info, fsops, persist)
    else:
        raise GuardrailError(f"unknown operation {op.op}")
    updated["stage"] = "performed"
    persist(updated)
    return updated


def resolve_pending(
    *,
    op: str,
    src: str,
    dst: str | None,
    expected_hash: str | None,
    info: dict[str, object],
    fsops: FsOps,
) -> Resolution:
    """Inspect *src*/*dst* and finish, roll back, or leave a pending operation.

    Returns ``completed``, ``not_started``, ``rolled_back``, or ``failed``.
    """
    kind = OpType(op)
    if kind in (OpType.MOVE, OpType.RENAME, OpType.QUARANTINE_MOVE):
        return _resolve_relocate(src, dst, expected_hash)
    if kind in (OpType.RECYCLE, OpType.DELETE_PERMANENT):
        return "not_started" if exists(src) else "completed"
    if kind == OpType.HARDLINK_REPLACE:
        return _resolve_hardlink(src, expected_hash, info, fsops)
    return "failed"


def restore_preserved(
    src: str,
    info: dict[str, object],
    fsops: FsOps,
    expected_hash: str | None,
) -> None:
    """Put a hardlink's original bytes back at *src*."""
    if exists(src):
        raise UndoError(f"original path is occupied: {src}")
    backup = info_str(info, "backup")
    qpath = info_str(info, "quarantine_path") or info_str(info, "backup_path")
    if backup == "quarantine":
        if not qpath or not exists(qpath):
            raise UndoError("quarantined original is missing")
        relocate(qpath, src, expected_hash=expected_hash)
        return
    deleted = info_float(info, "deleted_at")
    if deleted is None:
        deleted = info_float(info, "started_at") or 0.0
    fsops.restore_from_recycle(src, deleted)
    if expected_hash and not hashes_equal(hash_file(src), expected_hash):
        raise VerifyError(f"restored file hash does not match for {src}")


def info_str(info: dict[str, object], key: str) -> str | None:
    value = info.get(key)
    if isinstance(value, str):
        return value
    return None


def info_float(info: dict[str, object], key: str) -> float | None:
    value = info.get(key)
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return float(value)


def _guard(op: PlannedOp, options: MergeOptions, anchor_hashes: dict[str, str]) -> None:
    allow = options.allow_appdata
    extra = options.protected_paths
    if path_is_protected(op.src, allow_appdata=allow, extra_prefixes=extra):
        raise GuardrailError(f"refusing to touch protected path {op.src}")
    if (
        op.dst
        and op.op != OpType.HARDLINK_REPLACE
        and path_is_protected(op.dst, allow_appdata=allow, extra_prefixes=extra)
    ):
        raise GuardrailError(f"refusing to touch protected path {op.dst}")
    if op.op == OpType.DELETE_PERMANENT and not options.allow_permanent_delete:
        raise GuardrailError("permanent delete is not enabled")
    if op.op in _DESTRUCTIVE:
        _assert_anchor(op, anchor_hashes)


def _assert_anchor(op: PlannedOp, anchor_hashes: dict[str, str]) -> None:
    anchor = op.anchor_path
    if not anchor:
        raise GuardrailError("refusing to remove a file with no surviving copy")
    if same_path(anchor, op.src):
        raise GuardrailError("refusing to remove the surviving copy")
    if not exists(anchor):
        raise GuardrailError(f"surviving copy is missing: {anchor}")
    if not op.anchor_hash:
        raise GuardrailError("surviving copy hash is not verified")
    key = path_key(anchor)
    digest = anchor_hashes.get(key)
    if digest is None:
        digest = hash_file(anchor)
        anchor_hashes[key] = digest
    if not hashes_equal(digest, op.anchor_hash):
        raise GuardrailError(f"surviving copy hash does not match: {anchor}")


def _perform_relocate(op: PlannedOp, info: dict[str, object]) -> dict[str, object]:
    if not op.dst:
        raise GuardrailError("move is missing a destination")
    if not exists(op.src) and exists(op.dst):
        return {**info, "quarantine_path": op.dst, "original_path": op.src}
    if exists(op.src) and exists(op.dst):
        if op.expected_hash and hashes_equal(hash_file(op.dst), op.expected_hash):
            unlink(op.src)
            return {**info, "quarantine_path": op.dst, "original_path": op.src}
        unlink(op.dst)
    relocate(op.src, op.dst, expected_hash=op.expected_hash)
    return {**info, "quarantine_path": op.dst, "original_path": op.src}


def _perform_recycle(op: PlannedOp, info: dict[str, object], fsops: FsOps) -> dict[str, object]:
    if not exists(op.src):
        deleted = info_float(info, "deleted_at") or info_float(info, "started_at") or time.time()
        return {**info, "deleted_at": deleted, "backup": "recycle", "original_path": op.src}
    ticket = fsops.recycle(op.src)
    return {
        **info,
        "deleted_at": ticket.deleted_at_unix,
        "backup": "recycle",
        "original_path": op.src,
        "storage_path": ticket.storage_path,
        "size": ticket.size,
    }


def _perform_delete(
    op: PlannedOp, info: dict[str, object], options: MergeOptions
) -> dict[str, object]:
    del options
    if exists(op.src):
        from file_analyzer.core.actions.fsutil import ensure_writable_file

        try:
            unlink(op.src)
        except OSError:
            ensure_writable_file(op.src)
            unlink(op.src)
    return {**info, "undoable": False, "original_path": op.src}


def _perform_hardlink(
    op: PlannedOp,
    info: dict[str, object],
    fsops: FsOps,
    persist: Persist,
) -> dict[str, object]:
    anchor = op.anchor_path
    if not anchor:
        raise GuardrailError("hardlink replace is missing its keeper")
    if exists(op.src) and exists(anchor) and not same_path(op.src, anchor):
        if fsops.file_id(op.src) == fsops.file_id(anchor):
            return info
    if not exists(anchor):
        raise GuardrailError("keeper is missing")
    if op.anchor_hash and not hashes_equal(hash_file(anchor), op.anchor_hash):
        raise VerifyError("keeper hash does not match")
    temp = info_str(info, "temp_path") or _temp_link(op)
    info = {**info, "temp_path": temp, "anchor_path": anchor}
    if exists(op.src) and fsops.file_id(op.src) != fsops.file_id(anchor):
        info = _backup_original(op, info, fsops)
        persist(info)
    if exists(temp) and fsops.file_id(temp) != fsops.file_id(anchor):
        unlink(temp)
    if not exists(temp):
        if exists(op.src):
            raise GuardrailError("original path is still occupied")
        makedirs(parent_dir(temp))
        fsops.hardlink(anchor, temp)
        info = {**info, "stage": "linked", "temp_path": temp}
        persist(info)
    if fsops.file_id(temp) != fsops.file_id(anchor):
        unlink(temp)
        raise VerifyError("hardlink file id does not match the keeper")
    if op.anchor_hash and not hashes_equal(hash_file(temp), op.anchor_hash):
        unlink(temp)
        raise VerifyError("hardlink content does not match the keeper")
    replace_file(temp, op.src)
    if fsops.file_id(op.src) != fsops.file_id(anchor):
        raise VerifyError("replaced path is not the keeper hardlink")
    return info


def _backup_original(op: PlannedOp, info: dict[str, object], fsops: FsOps) -> dict[str, object]:
    backup = op.backup or info_str(info, "backup") or "recycle"
    if backup == "quarantine":
        qpath = op.backup_path or info_str(info, "backup_path") or info_str(info, "quarantine_path")
        if not qpath:
            raise GuardrailError("hardlink quarantine path is missing")
        makedirs(parent_dir(qpath))
        relocate(op.src, qpath, expected_hash=op.prior_hash)
        return {**info, "stage": "disposed", "backup": "quarantine", "quarantine_path": qpath}
    ticket = fsops.recycle(op.src)
    return {
        **info,
        "stage": "disposed",
        "backup": "recycle",
        "deleted_at": ticket.deleted_at_unix,
        "storage_path": ticket.storage_path,
    }


def _temp_link(op: PlannedOp) -> str:
    safe = "".join(ch for ch in op.group_id if ch.isalnum())[:12] or "g"
    return join_dir(parent_dir(op.src), f".fa-hl-{safe}-{op.seq}.tmp")


def _resolve_relocate(src: str, dst: str | None, expected_hash: str | None) -> Resolution:
    if not dst:
        return "failed"
    src_exists = exists(src)
    dst_exists = exists(dst)
    if src_exists and not dst_exists:
        return "not_started"
    if not src_exists and dst_exists:
        return "completed"
    if src_exists and dst_exists:
        if expected_hash and hashes_equal(hash_file(dst), expected_hash):
            unlink(dst)
            return "rolled_back"
        if expected_hash is None and file_size(dst) == file_size(src):
            unlink(dst)
            return "rolled_back"
        return "failed"
    return "failed"


def _resolve_hardlink(
    src: str,
    expected_hash: str | None,
    info: dict[str, object],
    fsops: FsOps,
) -> Resolution:
    anchor = info_str(info, "anchor_path")
    temp = info_str(info, "temp_path")
    if (
        anchor
        and exists(src)
        and exists(anchor)
        and not same_path(src, anchor)
        and fsops.file_id(src) == fsops.file_id(anchor)
    ):
        return "completed"
    partial = (temp is not None and exists(temp)) or not exists(src)
    if not partial:
        return "not_started"
    try:
        if (
            temp
            and exists(temp)
            and anchor
            and exists(anchor)
            and fsops.file_id(temp) == fsops.file_id(anchor)
        ):
            if nlink(temp) > 1:
                unlink(temp)
            else:
                copy_file(temp, temp + ".kept")
                unlink(temp)
        if not exists(src):
            prior = info_str(info, "prior_hash") or normalize_hash(expected_hash)
            restore_preserved(src, info, fsops, prior)
    except (OSError, UndoError, VerifyError, GuardrailError):
        return "failed"
    return "rolled_back"


def break_hardlink(src: str, anchor: str | None, fsops: FsOps) -> str | None:
    """Copy link contents aside and remove the link name. Returns the safety path."""
    if not exists(src):
        return None
    if anchor and exists(anchor) and fsops.file_id(src) == fsops.file_id(anchor):
        safety = src + ".fa-undo-safety"
        copy_file(src, safety)
        unlink(src)
        return safety
    if anchor and exists(anchor) and nlink(src) > 1 and fsops.file_id(src) == fsops.file_id(anchor):
        return None
    raise UndoError(f"path is occupied by an unexpected file: {src}")
