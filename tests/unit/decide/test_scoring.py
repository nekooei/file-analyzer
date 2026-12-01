"""Keeper scoring: preferred folders and never-remove rules, with milestone-1 semantics."""

from __future__ import annotations

from file_analyzer.core.decide.rules import KeeperRule, KeeperRules, RuleKind, rules_from_list
from file_analyzer.core.decide.scoring import assign_roles
from file_analyzer.core.models import (
    DuplicateGroup,
    FileEntry,
    GroupKind,
    GroupMember,
    GroupState,
    Role,
    Status,
    ValidationResult,
)


def _member(
    path: str,
    status: Status,
    *,
    size: int = 100,
    mtime_ns: int = 10,
    content_id: int = 0,
    truncated: bool = False,
) -> GroupMember:
    member = GroupMember(
        FileEntry(path, size, mtime_ns),
        ValidationResult(status, "test", "", 1),
        content_id=content_id,
    )
    if truncated:
        member.prefix_of.add(0)
    return member


def test_preferred_folder_beats_a_copy_name() -> None:
    rules = KeeperRules(preferred_folders=("D:/Photos", "D:/Downloads"))
    group = DuplicateGroup(
        GroupKind.VARIANT,
        "img",
        [
            _member("D:/Downloads/img (1).jpg", Status.OK, content_id=1),
            _member("D:/Photos/img.jpg", Status.OK, content_id=2),
        ],
    )
    assign_roles(group, rules)
    assert group.keeper is not None
    assert group.keeper.entry.path == "D:/Photos/img.jpg"
    assert group.state is not GroupState.NO_HEALTHY_COPY
    assert "preferred folder" in group.keeper.reason


def test_clean_name_beats_copy_suffix_for_identical_bytes() -> None:
    group = DuplicateGroup(
        GroupKind.EXACT,
        "k",
        [
            _member("C:/a/img (1).jpg", Status.OK, mtime_ns=5),
            _member("C:/a/img.jpg", Status.OK, mtime_ns=5),
        ],
    )
    assign_roles(group, KeeperRules())
    assert group.keeper is not None
    assert group.keeper.entry.path == "C:/a/img.jpg"
    assert group.state is GroupState.READY
    other = next(m for m in group.members if m.entry.path.endswith("img (1).jpg"))
    assert other.role is Role.REMOVE


def test_equally_healthy_different_copies_need_review() -> None:
    group = DuplicateGroup(
        GroupKind.VARIANT,
        "img",
        [
            _member("C:/a/one.jpg", Status.OK, mtime_ns=1, content_id=1),
            _member("C:/a/two.jpg", Status.OK, mtime_ns=2, content_id=2),
        ],
    )
    assign_roles(group)
    assert group.state is GroupState.NEEDS_REVIEW
    assert group.state is not GroupState.NO_HEALTHY_COPY
    assert group.keeper is not None


def test_no_healthy_copy_removes_nothing() -> None:
    group = DuplicateGroup(
        GroupKind.VARIANT,
        "img",
        [
            _member("C:/a/one.jpg", Status.CORRUPT, content_id=1),
            _member("C:/a/two.jpg", Status.SUSPECT, content_id=2),
        ],
    )
    assign_roles(group)
    assert group.state is GroupState.NO_HEALTHY_COPY
    assert group.keeper is None
    assert all(m.role is Role.UNDECIDED for m in group.members)


def test_exact_group_prefers_the_configured_folder() -> None:
    rules = KeeperRules(preferred_folders=("D:/Photos",))
    group = DuplicateGroup(
        GroupKind.EXACT,
        "k",
        [
            _member("D:/Downloads/a (1).jpg", Status.OK),
            _member("D:/Photos/a.jpg", Status.OK),
        ],
    )
    assign_roles(group, rules)
    assert group.state is GroupState.READY
    assert group.keeper is not None
    assert group.keeper.entry.path == "D:/Photos/a.jpg"


def test_corrupt_in_a_preferred_folder_loses_to_a_healthy_copy() -> None:
    rules = KeeperRules(
        preferred_folders=("D:/Photos",),
        protected_folders=("D:/Photos",),
        never_remove_from=("D:/Archive",),
    )
    group = DuplicateGroup(
        GroupKind.VARIANT,
        "img",
        [
            _member("D:/Photos/img.jpg", Status.CORRUPT, content_id=1),
            _member("D:/Downloads/img (1).jpg", Status.OK, content_id=2),
        ],
    )
    assign_roles(group, rules)
    assert group.keeper is not None
    assert group.keeper.entry.path == "D:/Downloads/img (1).jpg"
    assert group.state is not GroupState.NO_HEALTHY_COPY
    protected = next(m for m in group.members if "Photos" in m.entry.path)
    assert protected.role is Role.UNDECIDED


def test_never_remove_from_blocks_recycling() -> None:
    rules = KeeperRules(never_remove_from=("D:/Archive",))
    group = DuplicateGroup(
        GroupKind.EXACT,
        "k",
        [
            _member("D:/Photos/a.jpg", Status.OK, mtime_ns=1),
            _member("D:/Archive/a.jpg", Status.OK, mtime_ns=2),
        ],
    )
    assign_roles(group, rules)
    archived = next(m for m in group.members if m.entry.path.startswith("D:/Archive"))
    assert archived.role is not Role.REMOVE


def test_default_rules_keep_the_original_name() -> None:
    group = DuplicateGroup(
        GroupKind.EXACT,
        "k",
        [
            _member("C:/deep/nested/img (1).jpg", Status.OK, mtime_ns=1),
            _member("C:/img.jpg", Status.OK, mtime_ns=9),
        ],
    )
    assign_roles(group)
    assert group.keeper is not None
    assert group.keeper.entry.path == "C:/img.jpg"
    assert group.keeper.reason == "Best location/name among identical copies"


def test_empty_rule_list_matches_the_default_keeper() -> None:
    group = DuplicateGroup(
        GroupKind.EXACT,
        "k",
        [
            _member("C:/deep/nested/img (1).jpg", Status.OK, mtime_ns=1),
            _member("C:/img.jpg", Status.OK, mtime_ns=9),
        ],
    )
    assign_roles(group, rules_from_list(()))
    assert group.keeper is not None
    assert group.keeper.entry.path == "C:/img.jpg"


def test_rule_order_chooses_newest_or_shortest() -> None:
    members = [
        _member("C:/img.jpg", Status.OK, mtime_ns=1),
        _member("C:/deep/nested/img.jpg", Status.OK, mtime_ns=99),
    ]
    newest = DuplicateGroup(GroupKind.EXACT, "k", [members[0], members[1]])
    shortest = DuplicateGroup(
        GroupKind.EXACT,
        "k",
        [
            _member("C:/img.jpg", Status.OK, mtime_ns=1),
            _member("C:/deep/nested/img.jpg", Status.OK, mtime_ns=99),
        ],
    )
    assign_roles(
        newest,
        rules_from_list(
            (KeeperRule(RuleKind.PREFER_NEWEST), KeeperRule(RuleKind.PREFER_SHORTEST))
        ),
    )
    assign_roles(
        shortest,
        rules_from_list(
            (KeeperRule(RuleKind.PREFER_SHORTEST), KeeperRule(RuleKind.PREFER_NEWEST))
        ),
    )
    assert newest.keeper is not None and newest.keeper.entry.path.endswith("nested/img.jpg")
    assert shortest.keeper is not None and shortest.keeper.entry.path == "C:/img.jpg"


def test_rule_list_never_remove_and_preferred_folder() -> None:
    rules = rules_from_list(
        (
            KeeperRule(RuleKind.PREFER_FOLDER, "D:/Photos"),
            KeeperRule(RuleKind.NEVER_REMOVE, "D:/Archive"),
        )
    )
    group = DuplicateGroup(
        GroupKind.EXACT,
        "k",
        [
            _member("D:/Downloads/a.jpg", Status.OK, mtime_ns=1),
            _member("D:/Photos/a.jpg", Status.OK, mtime_ns=2),
            _member("D:/Archive/a.jpg", Status.OK, mtime_ns=3),
        ],
    )
    assign_roles(group, rules)
    assert group.keeper is not None
    assert group.keeper.entry.path == "D:/Photos/a.jpg"
    archived = next(m for m in group.members if "Archive" in m.entry.path)
    assert archived.role is not Role.REMOVE


def test_keeper_is_never_corrupt_when_an_ok_copy_exists() -> None:
    statuses = [Status.OK, Status.CORRUPT, Status.SUSPECT, Status.ERROR, Status.UNSUPPORTED]
    for offset in range(len(statuses)):
        members = [
            _member(
                f"C:/files/f{index}.bin",
                statuses[(index + offset) % len(statuses)],
                size=100 + index,
                mtime_ns=index,
                content_id=index,
            )
            for index in range(len(statuses))
        ]
        group = DuplicateGroup(GroupKind.VARIANT, "f", members)
        assign_roles(group)
        healthy = [m for m in members if m.status.rank >= Status.UNSUPPORTED.rank]
        if not healthy:
            assert group.state is GroupState.NO_HEALTHY_COPY
            assert group.keeper is None
            continue
        assert group.keeper is not None
        assert group.keeper.status.rank >= Status.UNSUPPORTED.rank
        if any(m.status is Status.OK for m in members):
            assert group.keeper.status is not Status.CORRUPT
            assert group.state is not GroupState.NO_HEALTHY_COPY
