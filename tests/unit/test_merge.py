from __future__ import annotations

import json
import os
from pathlib import Path

from file_analyzer.core.actions.merge import OpStatus, build_plan, execute
from file_analyzer.core.engine import ScanEngine
from file_analyzer.core.models import DuplicateGroup, GroupKind, GroupMember, GroupState, Role


class FakeTrash:
    def __init__(self) -> None:
        self.paths: list[str] = []

    def __call__(self, path: str) -> None:
        self.paths.append(path)
        os.remove(path)


def test_dry_run_touches_nothing(corpus: Path, tmp_path: Path) -> None:
    result = ScanEngine().scan(str(corpus))
    plan = build_plan(result.groups)
    before = sorted(p for p in corpus.rglob("*"))
    trash = FakeTrash()
    log = execute(plan, dry_run=True, log_dir=tmp_path / "logs", trash=trash)
    assert trash.paths == []
    assert sorted(p for p in corpus.rglob("*")) == before
    assert all(o.status is OpStatus.PLANNED for o in plan.ops)
    assert log is not None and log.exists() and log.with_suffix(".log").exists()
    header = json.loads(log.read_text(encoding="utf-8").splitlines()[0])
    assert header["dry_run"] is True


def test_execute_keeps_one_healthy_copy_per_group(corpus: Path, tmp_path: Path) -> None:
    result = ScanEngine().scan(str(corpus))
    plan = build_plan(result.groups)
    trash = FakeTrash()
    log = execute(plan, dry_run=False, log_dir=tmp_path / "logs", trash=trash)
    assert plan.counts() == {"done": len(plan.ops)}
    for g in result.groups:
        keeper = g.keeper
        assert keeper is not None and Path(keeper.entry.path).exists()
        for m in g.members:
            if m is not keeper:
                assert not Path(m.entry.path).exists()
    # Corrupt copies went away, healthy ones remain.
    assert not (corpus / "Old" / "beach - Copy.jpg").exists()
    assert not (corpus / "USB" / "report.pdf").exists()
    assert (corpus / "Docs" / "report.pdf").exists()
    assert (corpus / "cam1" / "IMG_0001.jpg").exists() and (
        corpus / "cam2" / "IMG_0001.jpg"
    ).exists()
    lines = log.read_text(encoding="utf-8").splitlines()
    assert len(lines) == 1 + len(plan.ops)

    # A rescan now finds nothing left to merge.
    assert ScanEngine().scan(str(corpus)).groups == []


def test_preflight_skips_changed_files(corpus: Path) -> None:
    result = ScanEngine().scan(str(corpus))
    plan = build_plan(result.groups)
    victim = plan.ops[0]
    Path(victim.path).write_bytes(b"changed after scan")
    trash = FakeTrash()
    execute(plan, dry_run=False, trash=trash)
    assert victim.status is OpStatus.SKIPPED and "changed" in victim.message
    assert victim.path not in trash.paths


def test_preflight_skips_when_keeper_missing(corpus: Path) -> None:
    result = ScanEngine().scan(str(corpus))
    plan = build_plan(result.groups)
    os.remove(plan.ops[0].keeper)
    execute(plan, dry_run=False, trash=FakeTrash())
    assert plan.ops[0].status is OpStatus.SKIPPED
    assert "kept file" in plan.ops[0].message


def test_failed_trash_is_recorded(corpus: Path) -> None:
    result = ScanEngine().scan(str(corpus))
    plan = build_plan(result.groups)

    def boom(path: str) -> None:
        raise OSError("locked")

    execute(plan, dry_run=False, trash=boom)
    assert all(o.status is OpStatus.FAILED and o.message == "locked" for o in plan.ops)


def test_groups_needing_review_are_not_merged(tmp_path: Path) -> None:
    from file_analyzer.core.models import FileEntry

    g = DuplicateGroup(
        GroupKind.VARIANT,
        "k",
        [
            GroupMember(FileEntry(str(tmp_path / "a"), 1, 1), role=Role.KEEP),
            GroupMember(FileEntry(str(tmp_path / "b"), 1, 1), role=Role.REMOVE),
        ],
        state=GroupState.NEEDS_REVIEW,
    )
    plan = build_plan([g])
    assert plan.ops == [] and len(plan.skipped_groups) == 1
