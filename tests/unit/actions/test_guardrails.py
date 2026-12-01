"""Property tests: a plan never deletes the last copy or touches protected paths."""

from __future__ import annotations

from dataclasses import replace

from hypothesis import given, settings
from hypothesis import strategies as st

from file_analyzer.core.actions.models import (
    Member,
    MergeGroup,
    MergeOptions,
    OpType,
    OthersDisposition,
)
from file_analyzer.core.actions.paths import path_is_protected, path_key
from file_analyzer.core.actions.plan import build_merge_plan, surviving_paths

_NAMES = st.text(alphabet="abcdefghij", min_size=1, max_size=6)
_REL = st.lists(_NAMES, min_size=1, max_size=3).map(lambda parts: "\\".join(parts))
_ROOTS = st.sampled_from(
    [
        r"D:\Data",
        r"D:\Photos",
        r"C:\Windows",
        r"C:\Windows\System32",
        r"C:\Program Files",
        r"C:\Program Files (x86)",
        r"C:\ProgramData",
        r"C:\Users\me\AppData\Roaming",
    ]
)


@st.composite
def _groups(draw: st.DrawFn) -> MergeGroup:  # noqa: F821 - DrawFn is provided by hypothesis stubs when present
    count = draw(st.integers(min_value=1, max_value=6))
    members: list[Member] = []
    for index in range(count):
        path = draw(_ROOTS) + "\\" + draw(_REL) + f"-{index}.bin"
        role = draw(st.sampled_from(["keep", "remove", "undecided"]))
        verified = draw(st.booleans())
        corrupt = draw(st.booleans())
        if role not in ("keep", "remove", "undecided"):
            raise AssertionError(role)
        members.append(
            Member(
                path=path,
                expected_hash=("ab" * 32) if verified else None,
                size=draw(st.integers(min_value=1, max_value=5000)),
                mtime_ns=1,
                role=role,
                corrupt=corrupt,
            )
        )
    return MergeGroup(
        group_id="g",
        members=tuple(members),
        needs_review=draw(st.booleans()),
        no_healthy_copy=draw(st.booleans()),
        force=draw(st.booleans()),
    )


@given(
    group=_groups(),
    disposition=st.sampled_from(
        [
            OthersDisposition.RECYCLE,
            OthersDisposition.QUARANTINE,
            OthersDisposition.HARDLINK,
            OthersDisposition.PERMANENT_DELETE,
        ]
    ),
)
@settings(max_examples=60, deadline=None)
def test_plan_never_removes_last_copy_or_protected_paths(
    group: MergeGroup,
    disposition: OthersDisposition,
) -> None:
    plan = build_merge_plan(
        [group],
        MergeOptions(others=disposition, allow_permanent_delete=True),
        plan_id="plan1",
    )
    assert surviving_paths(group.members, plan.ops)
    for op in plan.ops:
        assert not path_is_protected(op.src)
        if op.dst is not None:
            assert not path_is_protected(op.dst)
        if op.op in {
            OpType.RECYCLE,
            OpType.QUARANTINE_MOVE,
            OpType.DELETE_PERMANENT,
            OpType.HARDLINK_REPLACE,
        }:
            assert op.expected_hash or op.prior_hash
    corrupt = {path_key(member.path) for member in group.members if member.corrupt}
    for op in plan.ops:
        if path_key(op.src) in corrupt:
            assert op.op not in {OpType.HARDLINK_REPLACE, OpType.DELETE_PERMANENT}


def test_hand_built_removal_of_every_path_is_visible_to_the_invariant() -> None:
    member = Member(r"D:\Data\only.bin", "ab" * 32, 4, 1, "keep", False)
    group = MergeGroup("g", (member,))
    from file_analyzer.core.actions.models import PlannedOp

    op = PlannedOp(
        seq=1,
        op=OpType.RECYCLE,
        src=member.path,
        dst=None,
        group_id="g",
        size=4,
        mtime_ns=1,
        expected_hash=member.expected_hash,
    )
    assert surviving_paths(group.members, ())
    assert not surviving_paths(group.members, (op,))
    replaced = replace(member, role="remove")
    assert replaced.role == "remove"
