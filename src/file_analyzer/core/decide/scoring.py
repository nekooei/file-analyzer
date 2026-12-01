"""Pick the copy to keep in each group and mark the rest for removal."""

from __future__ import annotations

import os

from ..models import DuplicateGroup, GroupKind, GroupMember, GroupState, Role, Status
from ..scanner.variants import is_copy_name
from .rules import KeeperRules, RuleKind, folder_rank


def _location_score(m: GroupMember, rules: KeeperRules) -> tuple[int, ...]:
    """Tie-breakers: preferred folder, original-looking names, shallow paths, older files.

    With no preferred folders the first key is 0 for every member, so the rest of
    the ordering matches the historical location score. An ordered rule list from
    Settings replaces that order; an empty list does not.
    """
    if rules.ordered:
        return _ordered_location_score(m, rules)
    path = m.entry.path
    name = os.path.basename(path)
    depth = path.count(os.sep)
    if rules.preferred_folders:
        rank = folder_rank(path, rules.preferred_folders)
        pref = -1 if rank is None else len(rules.preferred_folders) - rank
    else:
        pref = 0
    depth_key = -depth if rules.prefer_shallower else 0
    length_key = -len(path) if rules.prefer_shallower else 0
    mtime_key = -m.entry.mtime_ns if rules.prefer_older else m.entry.mtime_ns
    return (pref, 0 if is_copy_name(name) else 1, depth_key, length_key, mtime_key)


def _ordered_location_score(m: GroupMember, rules: KeeperRules) -> tuple[int, ...]:
    path = m.entry.path
    keys: list[int] = []
    saw_short = False
    saw_mtime = False
    for rule in rules.ordered:
        if rule.kind is RuleKind.PREFER_FOLDER:
            if not rule.pattern.strip():
                continue
            keys.append(0 if folder_rank(path, (rule.pattern,)) is None else 1)
        elif rule.kind is RuleKind.PREFER_SHORTEST:
            saw_short = True
            keys.append(-len(path))
            keys.append(-path.count(os.sep))
        elif rule.kind is RuleKind.PREFER_OLDEST:
            saw_mtime = True
            keys.append(-m.entry.mtime_ns)
        elif rule.kind is RuleKind.PREFER_NEWEST:
            saw_mtime = True
            keys.append(m.entry.mtime_ns)
    name = os.path.basename(path)
    keys.append(0 if is_copy_name(name) else 1)
    if not saw_short:
        keys.append(-path.count(os.sep))
        keys.append(-len(path))
    if not saw_mtime:
        keys.append(-m.entry.mtime_ns if rules.prefer_older else m.entry.mtime_ns)
    return tuple(keys)


def _variant_score(m: GroupMember, rules: KeeperRules) -> tuple[int, int, tuple[int, ...]]:
    # Validation dominates; then completeness (a truncated copy is smaller).
    return (m.status.rank, m.entry.size, _location_score(m, rules))


def assign_roles(group: DuplicateGroup, rules: KeeperRules | None = None) -> DuplicateGroup:
    active = rules or KeeperRules()
    for m in group.members:
        m.role = Role.UNDECIDED
        m.reason = ""
    if group.kind is GroupKind.EXACT:
        _assign_exact(group, active)
    else:
        _assign_variant(group, active)
    _protect(group, active)
    return group


def _protect(group: DuplicateGroup, rules: KeeperRules) -> None:
    """Never mark a copy inside a protected folder for removal."""
    folders = rules.protected_folders + rules.never_remove_from
    if not folders:
        return
    for m in group.members:
        if m.role is Role.REMOVE and folder_rank(m.entry.path, folders) is not None:
            m.role = Role.UNDECIDED
            m.reason = "Never remove from this folder"


def _assign_exact(group: DuplicateGroup, rules: KeeperRules) -> None:
    keeper = max(group.members, key=lambda m: _location_score(m, rules))
    keeper.role = Role.KEEP
    keeper.reason = _with_preference("Best location/name among identical copies", keeper, rules)
    for m in group.members:
        if m is not keeper:
            m.role = Role.REMOVE
            m.reason = "Byte-identical to the kept copy"
    group.state = GroupState.READY
    if keeper.status.rank < Status.UNSUPPORTED.rank:
        # Removing identical copies loses nothing, so the merge is still allowed.
        group.note = f"All copies share the same {keeper.status.value} content"


def _assign_variant(group: DuplicateGroup, rules: KeeperRules) -> None:
    ranked = sorted(group.members, key=lambda m: _variant_score(m, rules), reverse=True)
    keeper = ranked[0]
    if keeper.status.rank < Status.UNSUPPORTED.rank:
        group.state = GroupState.NO_HEALTHY_COPY
        group.note = "No copy passed validation; nothing will be removed"
        keeper.reason = "Least damaged copy (not healthy)"
        return
    keeper.role = Role.KEEP
    keeper.reason = _with_preference("Healthiest and most complete copy", keeper, rules)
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


def _with_preference(reason: str, member: GroupMember, rules: KeeperRules) -> str:
    rank = folder_rank(member.entry.path, rules.preferred_folders)
    if rank is None:
        return reason
    return f"{reason}; preferred folder rule {rank + 1}"
