"""Pick the keeper for an exact or variant duplicate group."""

from __future__ import annotations

from dataclasses import dataclass, replace
from enum import StrEnum

from file_analyzer.core.decide.rules import (
    KeeperRules,
    copy_like_name,
    depth_points,
    folder_rank,
    name_points,
)
from file_analyzer.core.validate.base import Status, ValidationResult

_STATUS_POINTS = {
    Status.OK: 5000,
    Status.UNSUPPORTED: 3000,
    Status.ERROR: 2000,
    Status.SUSPECT: 1000,
    Status.CORRUPT: 0,
}
_PROTECTED_BONUS = 700


class GroupKind(StrEnum):
    EXACT = "exact"
    VARIANT = "variant"


class Role(StrEnum):
    KEEP = "keep"
    REMOVE = "remove"


@dataclass(frozen=True, slots=True)
class Member:
    """One file in a duplicate group, plus optional comparison flags."""

    file_id: str
    path: str
    size: int
    mtime: float
    validation: ValidationResult | None = None
    truncated: bool = False
    zero_damaged: bool = False
    majority_outlier: bool = False
    majority_agree: bool = False
    image_damaged: bool = False


@dataclass(frozen=True, slots=True)
class MemberDecision:
    """Keep or remove, with the score and a sentence explaining it."""

    file_id: str
    path: str
    role: Role
    reason: str
    score: int


@dataclass(frozen=True, slots=True)
class GroupDecision:
    """Keeper selection for one group."""

    kind: GroupKind
    keeper_id: str | None
    members: tuple[MemberDecision, ...]
    needs_review: bool
    no_healthy_copy: bool


def decide_group(
    members: list[Member] | tuple[Member, ...],
    *,
    kind: GroupKind = GroupKind.VARIANT,
    rules: KeeperRules | None = None,
) -> GroupDecision:
    """Score every member and choose a single keeper.

    Validation dominates. Completeness, majority agreement, preferred folders,
    and name quality separate healthy copies. Depth and age are tie-breakers.
    Exact groups copy the representative validation result onto every member
    and ignore per-copy damage flags, because the bytes are identical.

    ``needs_review`` is set when the top two scores are within ``rules.margin``
    or the signals disagree. ``no_healthy_copy`` is set when no member is
    ``ok``. The keeper is still chosen in that case, and merge should stay
    blocked.
    """
    active = rules or KeeperRules()
    prepared = _prepare(list(members), kind)
    if not prepared:
        return GroupDecision(kind, None, (), False, True)

    max_size = max((item.size for item in prepared), default=0)
    mtimes = [item.mtime for item in prepared]
    oldest, newest = min(mtimes), max(mtimes)
    scored = [(_score(item, active, max_size, oldest, newest), item) for item in prepared]
    scored.sort(key=lambda pair: (-pair[0], pair[1].path))
    best_score, keeper = scored[0]
    margin_hit = len(scored) > 1 and best_score - scored[1][0] < active.margin
    disagree = _signals_disagree(scored)
    needs_review = margin_hit or disagree
    healthy = any(_status(item) is Status.OK for item in prepared)
    decisions = tuple(
        MemberDecision(
            file_id=item.file_id,
            path=item.path,
            role=Role.KEEP if item.file_id == keeper.file_id else Role.REMOVE,
            reason=_reason(item, item.file_id == keeper.file_id, active),
            score=score,
        )
        for score, item in scored
    )
    return GroupDecision(
        kind=kind,
        keeper_id=keeper.file_id,
        members=decisions,
        needs_review=needs_review,
        no_healthy_copy=not healthy,
    )


def _prepare(members: list[Member], kind: GroupKind) -> list[Member]:
    if kind is not GroupKind.EXACT:
        return members
    representative = next(
        (item.validation for item in members if item.validation is not None), None
    )
    return [
        replace(
            item,
            validation=representative,
            truncated=False,
            zero_damaged=False,
            majority_outlier=False,
            majority_agree=False,
            image_damaged=False,
        )
        for item in members
    ]


def _score(
    member: Member,
    rules: KeeperRules,
    max_size: int,
    oldest: float,
    newest: float,
) -> int:
    total = _STATUS_POINTS[_status(member)]
    if max_size > 0:
        total += int(120 * member.size / max_size)
    if member.truncated:
        total -= 400
    if member.majority_agree:
        total += 50
    if member.majority_outlier:
        total -= 80
    if member.zero_damaged:
        total -= 200
    if member.image_damaged:
        total -= 200
    rank = folder_rank(member.path, rules.preferred_folders)
    if rank is not None:
        total += (len(rules.preferred_folders) - rank) * 40
    if folder_rank(member.path, rules.protected_folders) is not None:
        total += _PROTECTED_BONUS
    total += name_points(member.path)
    if rules.prefer_shallower:
        total += depth_points(member.path)
    if rules.prefer_older and newest > oldest:
        total += int(round(15 * (newest - member.mtime) / (newest - oldest)))
    return total


def _signals_disagree(scored: list[tuple[int, Member]]) -> bool:
    keeper = scored[0][1]
    details = keeper.validation.details if keeper.validation is not None else {}
    if details.get("validators_disagree") is True:
        return True
    ok_members = [item for _score, item in scored if _status(item) is Status.OK]
    return any(
        item.truncated or item.zero_damaged or item.majority_outlier or item.image_damaged
        for item in ok_members
    )


def _reason(member: Member, keep: bool, rules: KeeperRules) -> str:
    status = _status(member)
    parts = [f"validation {status.value}"]
    if member.validation is not None:
        parts.extend(member.validation.evidence[:2])
    if member.truncated:
        parts.append("truncated prefix of another copy")
    if member.zero_damaged:
        parts.append("differs by a zero-filled or repeating block")
    if member.majority_outlier:
        parts.append("disagrees with the majority of copies")
    elif member.majority_agree:
        parts.append("matches the majority of copies")
    if member.image_damaged:
        parts.append("image decode shows damage")
    rank = folder_rank(member.path, rules.preferred_folders)
    if rank is not None:
        parts.append(f"preferred folder rule {rank + 1}")
    if folder_rank(member.path, rules.protected_folders) is not None:
        parts.append("protected folder")
    if copy_like_name(member.path):
        parts.append("copy-like file name")
    prefix = "Keep" if keep else "Remove"
    return prefix + ": " + "; ".join(parts)


def _status(member: Member) -> Status:
    if member.validation is None:
        return Status.UNSUPPORTED
    return member.validation.status
