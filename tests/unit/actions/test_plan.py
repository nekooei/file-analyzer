"""Plan construction, serialization, and disposition rules."""

from __future__ import annotations

import json

from file_analyzer.core.actions.errors import PlanError
from file_analyzer.core.actions.models import (
    KeepLocation,
    Member,
    MergeGroup,
    MergeOptions,
    OpType,
    OthersDisposition,
)
from file_analyzer.core.actions.paths import path_is_protected, path_key
from file_analyzer.core.actions.plan import (
    build_merge_plan,
    dry_run,
    plan_from_json,
    plan_to_csv,
    plan_to_json,
    surviving_paths,
)

HASH_A = "ab" * 32
HASH_B = "cd" * 32


def _member(
    path: str,
    role: str,
    *,
    digest: str | None = HASH_A,
    size: int = 10,
    corrupt: bool = False,
) -> Member:
    if role not in ("keep", "remove", "undecided"):
        raise AssertionError(role)
    return Member(path, digest, size, 1, role, corrupt)


def _group(*members: Member, **flags: bool) -> MergeGroup:
    return MergeGroup("g1", members, **flags)


def test_in_place_recycle_keeps_the_keeper_and_reports_bytes() -> None:
    plan = build_merge_plan(
        [
            _group(
                _member(r"D:\Photos\a.jpg", "keep"),
                _member(r"D:\Downloads\a.jpg", "remove", size=25),
            )
        ],
        MergeOptions(),
        plan_id="abc",
    )
    assert [op.op for op in plan.ops] == [OpType.RECYCLE]
    assert plan.ops[0].src == r"D:\Downloads\a.jpg"
    assert plan.bytes_reclaimed == 25
    assert plan.bytes_quarantined == 0
    report = dry_run(plan)
    assert report.op_count == 1
    assert path_key(r"D:\Photos\a.jpg") in surviving_paths(
        (
            _member(r"D:\Photos\a.jpg", "keep"),
            _member(r"D:\Downloads\a.jpg", "remove", size=25),
        ),
        plan.ops,
    )


def test_quarantine_path_mirrors_the_original() -> None:
    plan = build_merge_plan(
        [
            _group(
                _member(r"D:\Photos\Vacation\a.jpg", "keep"),
                _member(r"D:\Downloads\a.jpg", "remove"),
            )
        ],
        MergeOptions(others=OthersDisposition.QUARANTINE),
        plan_id="abc",
    )
    assert plan.ops[0].op == OpType.QUARANTINE_MOVE
    assert plan.ops[0].dst == r"D:\FileAnalyzer-Quarantine\abc\Downloads\a.jpg"
    assert plan.bytes_reclaimed == 0
    assert plan.bytes_quarantined == 10


def test_corrupt_member_is_never_hardlinked_or_deleted() -> None:
    group = _group(
        _member(r"D:\Photos\a.jpg", "keep"),
        _member(r"D:\Downloads\a.jpg", "remove"),
        _member(r"D:\Downloads\a-bad.jpg", "remove", digest=HASH_B, corrupt=True),
    )
    hard = build_merge_plan([group], MergeOptions(others=OthersDisposition.HARDLINK), plan_id="abc")
    kinds = {op.src: op.op for op in hard.ops}
    assert kinds[r"D:\Downloads\a.jpg"] == OpType.HARDLINK_REPLACE
    assert kinds[r"D:\Downloads\a-bad.jpg"] == OpType.RECYCLE
    permanent = build_merge_plan(
        [group],
        MergeOptions(others=OthersDisposition.PERMANENT_DELETE, allow_permanent_delete=True),
        plan_id="abc",
    )
    kinds = {op.src: op.op for op in permanent.ops}
    assert kinds[r"D:\Downloads\a.jpg"] == OpType.DELETE_PERMANENT
    assert kinds[r"D:\Downloads\a-bad.jpg"] == OpType.RECYCLE


def test_cross_volume_hardlink_falls_back_to_recycle() -> None:
    plan = build_merge_plan(
        [_group(_member(r"D:\Photos\a.jpg", "keep"), _member(r"C:\Temp\a.jpg", "remove"))],
        MergeOptions(others=OthersDisposition.HARDLINK),
        plan_id="abc",
    )
    assert plan.ops[0].op == OpType.RECYCLE
    assert any("volume" in warning for warning in plan.warnings)


def test_review_and_unhealthy_groups_need_force() -> None:
    group = _group(
        _member(r"D:\Photos\a.jpg", "keep"),
        _member(r"D:\Downloads\a.jpg", "remove"),
        needs_review=True,
    )
    assert build_merge_plan([group], plan_id="abc").ops == ()
    assert build_merge_plan([group], plan_id="abc").skipped_groups[0].reason == "needs_review"
    forced = build_merge_plan(
        [MergeGroup("g1", group.members, needs_review=True, force=True)],
        plan_id="abc",
    )
    assert len(forced.ops) == 1
    unhealthy = _group(
        _member(r"D:\Photos\a.jpg", "keep"),
        _member(r"D:\Downloads\a.jpg", "remove"),
        no_healthy_copy=True,
    )
    assert (
        build_merge_plan([unhealthy], plan_id="abc").skipped_groups[0].reason == "no_healthy_copy"
    )


def test_windows_temp_under_appdata_is_not_protected() -> None:
    temp = r"C:\Users\me\AppData\Local\Temp\pytest\a.txt"
    roaming = r"C:\Users\me\AppData\Roaming\secret.txt"
    assert not path_is_protected(temp)
    assert path_is_protected(roaming)


def test_unverified_and_protected_members_are_not_removed() -> None:
    plan = build_merge_plan(
        [
            _group(
                _member(r"D:\Photos\a.jpg", "keep"),
                _member(r"D:\Downloads\a.jpg", "remove", digest=None),
                _member(r"C:\Windows\System32\a.jpg", "remove"),
                _member(r"C:\Users\me\AppData\Local\a.jpg", "remove"),
            )
        ],
        plan_id="abc",
    )
    assert plan.ops == ()
    allowed = build_merge_plan(
        [
            _group(
                _member(r"D:\Photos\a.jpg", "keep"),
                _member(r"C:\Users\me\AppData\Local\a.jpg", "remove"),
            )
        ],
        MergeOptions(allow_appdata=True),
        plan_id="abc",
    )
    assert [op.src for op in allowed.ops] == [r"C:\Users\me\AppData\Local\a.jpg"]


def test_permanent_delete_requires_the_explicit_flag() -> None:
    group = _group(_member(r"D:\Photos\a.jpg", "keep"), _member(r"D:\Downloads\a.jpg", "remove"))
    try:
        build_merge_plan(
            [group], MergeOptions(others=OthersDisposition.PERMANENT_DELETE), plan_id="abc"
        )
    except PlanError as exc:
        assert "allow_permanent_delete" in str(exc)
    else:
        raise AssertionError("permanent delete was accepted without the flag")


def test_preferred_folder_moves_keeper_onto_that_copy() -> None:
    plan = build_merge_plan(
        [
            _group(
                _member(r"D:\Downloads\good.jpg", "keep", size=40),
                _member(r"D:\Photos\good.jpg", "remove", digest=HASH_B, size=20, corrupt=True),
                _member(r"D:\Old\good.jpg", "remove", size=40),
            )
        ],
        MergeOptions(
            keep_location=KeepLocation.PREFERRED_FOLDER,
            preferred_folder=r"D:\Photos",
            others=OthersDisposition.QUARANTINE,
        ),
        plan_id="abc",
    )
    assert [op.op for op in plan.ops] == [
        OpType.QUARANTINE_MOVE,
        OpType.MOVE,
        OpType.QUARANTINE_MOVE,
    ]
    assert plan.ops[0].src == r"D:\Photos\good.jpg"
    assert plan.ops[1].src == r"D:\Downloads\good.jpg"
    assert plan.ops[1].dst == r"D:\Photos\good.jpg"
    assert plan.ops[2].src == r"D:\Old\good.jpg"
    assert path_key(r"D:\Photos\good.jpg") in surviving_paths(
        (
            _member(r"D:\Downloads\good.jpg", "keep", size=40),
            _member(r"D:\Photos\good.jpg", "remove", digest=HASH_B, size=20, corrupt=True),
            _member(r"D:\Old\good.jpg", "remove", size=40),
        ),
        plan.ops,
    )


def test_chosen_folder_and_json_csv_roundtrip() -> None:
    plan = build_merge_plan(
        [
            _group(
                _member(r"D:\Photos\a.jpg", "keep", size=8),
                _member(r"D:\Downloads\a.jpg", "remove", size=8),
            )
        ],
        MergeOptions(keep_location=KeepLocation.CHOSEN_FOLDER, chosen_folder=r"E:\Keep"),
        plan_id="abc",
        created_at="2026-12-01T00:00:00+00:00",
    )
    assert plan.ops[0].op == OpType.MOVE
    assert plan.ops[0].dst == r"E:\Keep\a.jpg"
    restored = plan_from_json(plan_to_json(plan))
    assert restored == plan
    csv_text = plan_to_csv(plan)
    assert "move" in csv_text
    assert "recycle" in csv_text
    assert str(plan.bytes_reclaimed) in csv_text
    assert json.loads(plan_to_json(plan))["plan_id"] == "abc"


def test_only_the_keeper_produces_no_operations() -> None:
    plan = build_merge_plan([_group(_member(r"D:\Photos\a.jpg", "keep"))], plan_id="abc")
    assert plan.ops == ()
    assert plan.skipped_groups == ()


def test_missing_keeper_is_skipped() -> None:
    plan = build_merge_plan(
        [_group(_member(r"D:\Photos\a.jpg", "remove"), _member(r"D:\Downloads\a.jpg", "remove"))],
        plan_id="abc",
    )
    assert plan.ops == ()
    assert plan.skipped_groups[0].reason == "keeper_count"


def test_protected_preferred_folder_is_rejected() -> None:
    group = _group(_member(r"D:\Photos\a.jpg", "keep"), _member(r"D:\Downloads\a.jpg", "remove"))
    try:
        build_merge_plan(
            [group],
            MergeOptions(
                keep_location=KeepLocation.PREFERRED_FOLDER, preferred_folder=r"C:\Windows\Temp"
            ),
            plan_id="abc",
        )
    except PlanError as exc:
        assert "protected" in str(exc)
    else:
        raise AssertionError("protected preferred folder was accepted")
