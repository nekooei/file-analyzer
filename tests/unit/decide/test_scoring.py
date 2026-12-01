"""Keeper scoring properties and preference rules."""

from __future__ import annotations

from hypothesis import given, settings
from hypothesis import strategies as st

from file_analyzer.core.decide.rules import KeeperRules
from file_analyzer.core.decide.scoring import GroupKind, Member, Role, decide_group
from file_analyzer.core.validate.base import Status, make_result


def _member(
    file_id: str,
    path: str,
    status: Status,
    *,
    size: int = 100,
    mtime: float = 10.0,
    evidence: list[str] | None = None,
    truncated: bool = False,
) -> Member:
    return Member(
        file_id=file_id,
        path=path,
        size=size,
        mtime=mtime,
        validation=make_result(status, "test", "1", evidence or [], score=80),
        truncated=truncated,
    )


def test_preferred_folder_beats_a_copy_name() -> None:
    rules = KeeperRules(preferred_folders=("D:/Photos", "D:/Downloads"))
    decision = decide_group(
        [
            _member("a", "D:/Downloads/img (1).jpg", Status.OK),
            _member("b", "D:/Photos/img.jpg", Status.OK),
        ],
        rules=rules,
    )
    assert decision.keeper_id == "b"
    assert decision.no_healthy_copy is False
    kept = next(item for item in decision.members if item.role is Role.KEEP)
    assert "preferred folder" in kept.reason


def test_clean_name_beats_copy_suffix_outside_the_margin() -> None:
    decision = decide_group(
        [
            _member("copy", "C:/a/img (1).jpg", Status.OK, mtime=5),
            _member("orig", "C:/a/img.jpg", Status.OK, mtime=5),
        ],
        rules=KeeperRules(margin=25),
    )
    assert decision.keeper_id == "orig"
    assert decision.needs_review is False


def test_close_scores_need_review() -> None:
    decision = decide_group(
        [
            _member("a", "C:/a/one.jpg", Status.OK, mtime=1),
            _member("b", "C:/a/two.jpg", Status.OK, mtime=2),
        ]
    )
    assert decision.needs_review is True
    assert decision.no_healthy_copy is False


def test_no_healthy_copy_when_none_ok() -> None:
    decision = decide_group(
        [
            _member("a", "C:/a/one.jpg", Status.CORRUPT, evidence=["JPEG: missing EOI marker"]),
            _member("b", "C:/a/two.jpg", Status.SUSPECT),
        ]
    )
    assert decision.no_healthy_copy is True
    assert decision.keeper_id is not None
    assert any(item.role is Role.KEEP for item in decision.members)


def test_exact_group_uses_the_representative_for_every_member() -> None:
    ok = make_result(Status.OK, "jpeg", "1", score=100)
    decision = decide_group(
        [
            Member("a", "D:/Downloads/a (1).jpg", 10, 1.0, validation=None),
            Member("b", "D:/Photos/a.jpg", 10, 1.0, validation=ok),
        ],
        kind=GroupKind.EXACT,
        rules=KeeperRules(preferred_folders=("D:/Photos",)),
    )
    assert decision.no_healthy_copy is False
    assert decision.keeper_id == "b"


def test_corrupt_in_a_preferred_folder_loses_to_a_healthy_copy() -> None:
    decision = decide_group(
        [
            _member("bad", "D:/Photos/img.jpg", Status.CORRUPT),
            _member("good", "D:/Downloads/img (1).jpg", Status.OK),
        ],
        rules=KeeperRules(preferred_folders=("D:/Photos",), protected_folders=("D:/Photos",)),
    )
    assert decision.keeper_id == "good"
    assert decision.no_healthy_copy is False


@settings(max_examples=40, deadline=None)
@given(
    statuses=st.lists(
        st.sampled_from(list(Status)),
        min_size=1,
        max_size=5,
    ),
    sizes=st.lists(st.integers(min_value=1, max_value=10_000), min_size=1, max_size=5),
)
def test_keeper_is_never_corrupt_when_an_ok_copy_exists(
    statuses: list[Status],
    sizes: list[int],
) -> None:
    count = min(len(statuses), len(sizes))
    members = [
        _member(
            str(index),
            f"C:/files/f{index}.bin",
            statuses[index],
            size=sizes[index],
            mtime=float(index),
        )
        for index in range(count)
    ]
    decision = decide_group(members, kind=GroupKind.VARIANT)
    ok_exists = any(status is Status.OK for status in statuses[:count])
    assert decision.no_healthy_copy is (not ok_exists)
    keeper = next(item for item in decision.members if item.role is Role.KEEP)
    keeper_status = statuses[int(keeper.file_id)]
    if ok_exists:
        assert keeper_status is not Status.CORRUPT
    assert sum(item.role is Role.KEEP for item in decision.members) == 1
