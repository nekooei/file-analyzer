from __future__ import annotations

import json
import os
from pathlib import Path

import pytest

from file_analyzer.core.actions.executor import execute
from file_analyzer.core.actions.journal import get_op
from file_analyzer.core.actions.merge import adapt_groups, preview_plan
from file_analyzer.core.actions.preflight import ExecutionRefused
from file_analyzer.core.engine import ScanEngine
from file_analyzer.core.models import DuplicateGroup, GroupKind, GroupMember, GroupState, Role
from file_analyzer.core.platform.fsops import PosixFsOps, RecycleTicket
from file_analyzer.core.store.catalog import Catalog


def _fs(tmp_path: Path) -> PosixFsOps:
    return PosixFsOps(trash_root=str(tmp_path / "trash"))


def test_dry_run_touches_nothing(corpus: Path, tmp_path: Path) -> None:
    result = ScanEngine().scan(str(corpus))
    adapted = adapt_groups(result.groups)
    before = sorted(p for p in corpus.rglob("*"))
    preview = preview_plan(adapted, fsops=_fs(tmp_path), log_dir=tmp_path / "logs")
    assert sorted(p for p in corpus.rglob("*")) == before
    assert preview.views and all(view.status == "planned" for view in preview.views)
    assert preview.log_path is not None and preview.json_log_path is not None
    assert Path(preview.log_path).exists() and Path(preview.json_log_path).exists()
    payload = json.loads(Path(preview.json_log_path).read_text(encoding="utf-8"))
    assert payload["events"][0]["dry_run"] is True


def test_execute_keeps_one_healthy_copy_per_group(corpus: Path, tmp_path: Path) -> None:
    result = ScanEngine().scan(str(corpus))
    adapted = adapt_groups(result.groups)
    fsops = _fs(tmp_path)
    with Catalog(tmp_path / "catalog.db") as catalog:
        outcome = execute(
            catalog.connection,
            adapted.plan,
            fsops=fsops,
            logs_dir=str(tmp_path / "logs"),
        )
    assert outcome.status == "completed"
    assert outcome.failed == 0
    assert outcome.completed == len(adapted.plan.ops)
    for group in result.groups:
        keeper = group.keeper
        assert keeper is not None and Path(keeper.entry.path).exists()
        for member in group.members:
            removable = member.role is Role.REMOVE and group.state is GroupState.READY
            if member is not keeper and removable:
                assert not Path(member.entry.path).exists()
    assert not (corpus / "Old" / "beach - Copy.jpg").exists()
    assert not (corpus / "USB" / "report.pdf").exists()
    assert (corpus / "Docs" / "report.pdf").exists()
    assert (corpus / "cam1" / "IMG_0001.jpg").exists()
    assert (corpus / "cam2" / "IMG_0001.jpg").exists()
    assert Path(outcome.log_path).exists()
    assert ScanEngine().scan(str(corpus)).groups == []


def test_preflight_skips_changed_files(corpus: Path, tmp_path: Path) -> None:
    result = ScanEngine().scan(str(corpus))
    adapted = adapt_groups(result.groups)
    victim = adapted.plan.ops[0]
    Path(victim.src).write_bytes(b"changed after scan")
    with Catalog(tmp_path / "catalog.db") as catalog:
        outcome = execute(
            catalog.connection,
            adapted.plan,
            fsops=_fs(tmp_path),
            logs_dir=str(tmp_path / "logs"),
        )
        row = get_op(catalog.connection, adapted.plan.plan_id, victim.seq)
    assert outcome.skipped >= 1
    assert row is not None and row.status == "skipped"
    assert row.error is not None and "changed" in row.error
    assert Path(victim.src).exists()


def test_preflight_refuses_when_keeper_missing(corpus: Path, tmp_path: Path) -> None:
    result = ScanEngine().scan(str(corpus))
    adapted = adapt_groups(result.groups)
    victim = adapted.plan.ops[0]
    assert victim.anchor_path is not None
    os.remove(victim.anchor_path)
    with Catalog(tmp_path / "catalog.db") as catalog, pytest.raises(ExecutionRefused) as raised:
        execute(
            catalog.connection,
            adapted.plan,
            fsops=_fs(tmp_path),
            logs_dir=str(tmp_path / "logs"),
        )
    assert any(issue.code == "anchor_missing" for issue in raised.value.result.blocking)
    assert Path(victim.src).exists()


def test_failed_recycle_is_recorded(corpus: Path, tmp_path: Path) -> None:
    result = ScanEngine().scan(str(corpus))
    adapted = adapt_groups(result.groups)

    class LockedFs(PosixFsOps):
        def recycle(self, path: str) -> RecycleTicket:
            raise OSError("locked")

    with Catalog(tmp_path / "catalog.db") as catalog:
        outcome = execute(
            catalog.connection,
            adapted.plan,
            fsops=LockedFs(trash_root=str(tmp_path / "trash")),
            logs_dir=str(tmp_path / "logs"),
        )
        row = get_op(catalog.connection, adapted.plan.plan_id, adapted.plan.ops[0].seq)
    assert outcome.status == "failed"
    assert outcome.failed == 1
    assert outcome.error is not None and "locked" in outcome.error
    assert row is not None and row.status == "failed" and row.error == "locked"
    assert Path(adapted.plan.ops[0].src).exists()
    assert outcome.completed == 0


def test_groups_needing_review_are_not_merged(tmp_path: Path) -> None:
    from file_analyzer.core.models import FileEntry

    group = DuplicateGroup(
        GroupKind.VARIANT,
        "k",
        [
            GroupMember(FileEntry(str(tmp_path / "a"), 1, 1), role=Role.KEEP),
            GroupMember(FileEntry(str(tmp_path / "b"), 1, 1), role=Role.REMOVE),
        ],
        state=GroupState.NEEDS_REVIEW,
    )
    plan = adapt_groups([group]).plan
    assert plan.ops == () and len(plan.skipped_groups) == 1
    assert plan.skipped_groups[0].reason == "needs_review"
