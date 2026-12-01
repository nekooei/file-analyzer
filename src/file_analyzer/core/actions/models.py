"""Inputs and plan records for the safe-actions engine."""

from __future__ import annotations

from dataclasses import dataclass
from enum import StrEnum
from typing import Literal

Role = Literal["keep", "remove", "undecided"]
HardlinkBackup = Literal["recycle", "quarantine"]


class OpType(StrEnum):
    RECYCLE = "recycle"
    QUARANTINE_MOVE = "quarantine_move"
    HARDLINK_REPLACE = "hardlink_replace"
    MOVE = "move"
    RENAME = "rename"
    DELETE_PERMANENT = "delete_permanent"


class KeepLocation(StrEnum):
    IN_PLACE = "in_place"
    PREFERRED_FOLDER = "preferred_folder"
    CHOSEN_FOLDER = "chosen_folder"


class OthersDisposition(StrEnum):
    RECYCLE = "recycle"
    QUARANTINE = "quarantine"
    HARDLINK = "hardlink"
    PERMANENT_DELETE = "permanent_delete"


@dataclass(frozen=True, slots=True)
class Member:
    """One file in a duplicate or variant group."""

    path: str
    expected_hash: str | None
    size: int
    mtime_ns: int
    role: Role
    corrupt: bool = False


@dataclass(frozen=True, slots=True)
class MergeGroup:
    """A group to merge. ``force`` opts a flagged group into this plan."""

    group_id: str
    members: tuple[Member, ...]
    needs_review: bool = False
    no_healthy_copy: bool = False
    force: bool = False


@dataclass(frozen=True, slots=True)
class MergeOptions:
    """Per-run merge options from the safety pipeline."""

    keep_location: KeepLocation = KeepLocation.IN_PLACE
    preferred_folder: str | None = None
    chosen_folder: str | None = None
    others: OthersDisposition = OthersDisposition.RECYCLE
    allow_permanent_delete: bool = False
    allow_appdata: bool = False
    protected_paths: tuple[str, ...] = ()
    quarantine_root: str | None = None
    hardlink_backup: HardlinkBackup = "recycle"


@dataclass(frozen=True, slots=True)
class PlannedOp:
    """One filesystem operation. Nothing is touched until execute."""

    seq: int
    op: OpType
    src: str
    dst: str | None
    group_id: str
    size: int
    mtime_ns: int
    expected_hash: str | None
    prior_hash: str | None = None
    anchor_path: str | None = None
    anchor_hash: str | None = None
    anchor_size: int | None = None
    anchor_mtime_ns: int | None = None
    backup: str | None = None
    backup_path: str | None = None
    note: str = ""


@dataclass(frozen=True, slots=True)
class SkippedGroup:
    group_id: str
    reason: str


@dataclass(frozen=True, slots=True)
class ActionPlan:
    plan_id: str
    created_at: str
    options: MergeOptions
    ops: tuple[PlannedOp, ...]
    warnings: tuple[str, ...]
    skipped_groups: tuple[SkippedGroup, ...]
    bytes_reclaimed: int
    bytes_quarantined: int


@dataclass(frozen=True, slots=True)
class DryRunReport:
    plan_id: str
    op_count: int
    bytes_reclaimed: int
    bytes_quarantined: int
    warnings: tuple[str, ...]
    skipped_groups: tuple[SkippedGroup, ...]
    ops: tuple[PlannedOp, ...]
