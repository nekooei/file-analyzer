from __future__ import annotations

import enum
from dataclasses import dataclass, field


class Status(enum.StrEnum):
    OK = "ok"
    UNSUPPORTED = "unsupported"
    SUSPECT = "suspect"
    ERROR = "error"
    CORRUPT = "corrupt"

    @property
    def rank(self) -> int:
        """Higher is healthier. Used to pick keepers and combine results."""
        return _STATUS_RANK[self]


_STATUS_RANK = {
    Status.OK: 4,
    Status.UNSUPPORTED: 3,
    Status.SUSPECT: 2,
    Status.ERROR: 1,
    Status.CORRUPT: 0,
}


@dataclass(slots=True)
class FileEntry:
    path: str
    size: int
    mtime_ns: int
    partial_hash: str | None = None
    full_hash: str | None = None
    # NTFS volume serial and file index. Both 0 when the platform has no file id.
    volume_id: int = 0
    file_ref: int = 0


@dataclass(slots=True, frozen=True)
class ValidationResult:
    status: Status
    validator: str
    detail: str = ""
    version: int = 1
    evidence: tuple[str, ...] = ()
    score: int = 0
    details: dict[str, object] = field(default_factory=dict)

    @staticmethod
    def worst(results: list[ValidationResult]) -> ValidationResult:
        return min(results, key=lambda r: r.status.rank)


class GroupKind(enum.StrEnum):
    EXACT = "exact"
    VARIANT = "variant"


class Role(enum.StrEnum):
    KEEP = "keep"
    REMOVE = "remove"
    UNDECIDED = "undecided"


class GroupState(enum.StrEnum):
    READY = "ready"
    NEEDS_REVIEW = "needs_review"
    NO_HEALTHY_COPY = "no_healthy_copy"


@dataclass(slots=True)
class GroupMember:
    entry: FileEntry
    validation: ValidationResult | None = None
    role: Role = Role.UNDECIDED
    reason: str = ""
    # Members with the same ``content_id`` are byte-identical.
    content_id: int = 0
    # content_ids of siblings this member is a strict byte-prefix of.
    prefix_of: set[int] = field(default_factory=set)

    @property
    def status(self) -> Status:
        return self.validation.status if self.validation else Status.UNSUPPORTED


@dataclass(slots=True)
class DuplicateGroup:
    kind: GroupKind
    key: str
    members: list[GroupMember]
    state: GroupState = GroupState.READY
    note: str = ""

    @property
    def total_size(self) -> int:
        return sum(m.entry.size for m in self.members)

    @property
    def keeper(self) -> GroupMember | None:
        return next((m for m in self.members if m.role is Role.KEEP), None)

    @property
    def reclaimable(self) -> int:
        return sum(m.entry.size for m in self.members if m.role is Role.REMOVE)


@dataclass(slots=True)
class ScanStats:
    files_seen: int = 0
    dirs_seen: int = 0
    bytes_seen: int = 0
    walk_errors: int = 0
    hashed_partial: int = 0
    hashed_full: int = 0
    cache_hits: int = 0
    hardlinks_skipped: int = 0
    validated: int = 0


@dataclass(slots=True)
class ScanResult:
    root: str
    groups: list[DuplicateGroup] = field(default_factory=list)
    zero_length: list[str] = field(default_factory=list)
    errors: list[tuple[str, str]] = field(default_factory=list)
    stats: ScanStats = field(default_factory=ScanStats)
    cancelled: bool = False
