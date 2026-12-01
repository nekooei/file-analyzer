"""Pick the copy to keep in each group and mark the rest for removal."""

from __future__ import annotations

import os

from ..models import DuplicateGroup, GroupKind, GroupMember, GroupState, Role, Status
from ..scanner.variants import is_copy_name


def _location_score(m: GroupMember) -> tuple[int, int, int, int]:
    """Tie-breakers: prefer original-looking names, shallow paths, older files."""
    path = m.entry.path
    name = os.path.basename(path)
    depth = path.count(os.sep)
    return (0 if is_copy_name(name) else 1, -depth, -len(path), -m.entry.mtime_ns)


def _variant_score(m: GroupMember) -> tuple[int, int, tuple[int, int, int, int]]:
    # Validation dominates; then completeness (a truncated copy is smaller).
    return (m.status.rank, m.entry.size, _location_score(m))


def assign_roles(group: DuplicateGroup) -> DuplicateGroup:
    for m in group.members:
        m.role = Role.UNDECIDED
        m.reason = ""
    if group.kind is GroupKind.EXACT:
        _assign_exact(group)
    else:
        _assign_variant(group)
    return group


def _assign_exact(group: DuplicateGroup) -> None:
    keeper = max(group.members, key=_location_score)
    keeper.role = Role.KEEP
    keeper.reason = "Best location/name among identical copies"
    for m in group.members:
        if m is not keeper:
            m.role = Role.REMOVE
            m.reason = "Byte-identical to the kept copy"
    group.state = GroupState.READY
    if keeper.status.rank < Status.UNSUPPORTED.rank:
        # Removing identical copies loses nothing, so the merge is still allowed.
        group.note = f"All copies share the same {keeper.status.value} content"


def _assign_variant(group: DuplicateGroup) -> None:
    ranked = sorted(group.members, key=_variant_score, reverse=True)
    keeper = ranked[0]
    if keeper.status.rank < Status.UNSUPPORTED.rank:
        group.state = GroupState.NO_HEALTHY_COPY
        group.note = "No copy passed validation; nothing will be removed"
        keeper.reason = "Least damaged copy (not healthy)"
        return
    keeper.role = Role.KEEP
    keeper.reason = "Healthiest and most complete copy"
    review: list[str] = []
    for m in ranked[1:]:
        if m.content_id == keeper.content_id:
            m.role = Role.REMOVE
            m.reason = "Byte-identical to the kept copy"
        elif m.status.rank < keeper.status.rank:
            m.role = Role.REMOVE
            m.reason = f"Damaged copy ({m.status.value}); a healthier copy is kept"
        elif keeper.content_id in m.prefix_of:
            m.role = Role.REMOVE
            m.reason = "Truncated copy of the kept file"
        else:
            m.reason = "As healthy as the kept copy but different content"
            review.append(os.path.basename(m.entry.path))
    if review:
        group.state = GroupState.NEEDS_REVIEW
        group.note = "Needs review: cannot tell which copy is correct (" + ", ".join(review) + ")"
        for m in group.members:
            if m.role is Role.REMOVE and m.content_id != keeper.content_id:
                m.role = Role.UNDECIDED
    else:
        group.state = GroupState.READY
