"""Turn decided groups into an explicit action plan, preview it, and execute it.

Nothing touches disk until ``execute`` is called with ``dry_run=False``, and
every operation re-checks the files right before acting on them.
"""

from __future__ import annotations

import enum
import json
import os
import time
import uuid
from collections.abc import Callable
from dataclasses import asdict, dataclass, field
from pathlib import Path

from ..cancel import CancelToken
from ..models import DuplicateGroup, GroupState, Role

TrashFn = Callable[[str], None]


class OpStatus(enum.StrEnum):
    PLANNED = "planned"
    DONE = "done"
    SKIPPED = "skipped"
    FAILED = "failed"


@dataclass(slots=True)
class MergeOp:
    op: str  # "recycle"
    path: str
    size: int
    mtime_ns: int
    keeper: str
    keeper_size: int
    keeper_mtime_ns: int
    group_kind: str
    reason: str
    status: OpStatus = OpStatus.PLANNED
    message: str = ""


@dataclass
class MergePlan:
    id: str = field(default_factory=lambda: time.strftime("%Y%m%d-%H%M%S-") + uuid.uuid4().hex[:6])
    ops: list[MergeOp] = field(default_factory=list)
    skipped_groups: list[tuple[str, str]] = field(default_factory=list)

    @property
    def reclaimable(self) -> int:
        return sum(o.size for o in self.ops if o.status in (OpStatus.PLANNED, OpStatus.DONE))

    def counts(self) -> dict[str, int]:
        out: dict[str, int] = {}
        for o in self.ops:
            out[o.status.value] = out.get(o.status.value, 0) + 1
        return out


def build_plan(groups: list[DuplicateGroup]) -> MergePlan:
    plan = MergePlan()
    for g in groups:
        keeper = g.keeper
        label = keeper.entry.path if keeper else (g.members[0].entry.path if g.members else g.key)
        if g.state is not GroupState.READY:
            plan.skipped_groups.append((label, g.note or g.state.value))
            continue
        if keeper is None:
            plan.skipped_groups.append((label, "No copy selected to keep"))
            continue
        for m in g.members:
            if m.role is not Role.REMOVE or m is keeper:
                continue
            plan.ops.append(
                MergeOp(
                    op="recycle",
                    path=m.entry.path,
                    size=m.entry.size,
                    mtime_ns=m.entry.mtime_ns,
                    keeper=keeper.entry.path,
                    keeper_size=keeper.entry.size,
                    keeper_mtime_ns=keeper.entry.mtime_ns,
                    group_kind=g.kind.value,
                    reason=m.reason,
                )
            )
    return plan


def _unchanged(path: str, size: int, mtime_ns: int) -> str | None:
    try:
        st = os.stat(path)
    except FileNotFoundError:
        return "no longer exists"
    except OSError as exc:
        return f"cannot stat: {exc}"
    if st.st_size != size or st.st_mtime_ns != mtime_ns:
        return "changed since the scan"
    return None


def preflight(op: MergeOp) -> str | None:
    """Return why ``op`` must not run, or None if it is safe."""
    if os.path.normcase(os.path.abspath(op.path)) == os.path.normcase(os.path.abspath(op.keeper)):
        return "target is the kept file"
    problem = _unchanged(op.keeper, op.keeper_size, op.keeper_mtime_ns)
    if problem:
        return f"kept file {problem}"
    problem = _unchanged(op.path, op.size, op.mtime_ns)
    if problem:
        return f"file {problem}"
    try:
        if os.path.samefile(op.path, op.keeper):
            return "file is a hardlink to the kept file"
    except OSError as exc:
        return f"cannot compare with kept file: {exc}"
    return None


def default_trash(path: str) -> None:
    from send2trash import send2trash

    send2trash(path)


def execute(
    plan: MergePlan,
    *,
    dry_run: bool = True,
    log_dir: str | os.PathLike[str] | None = None,
    trash: TrashFn | None = None,
    cancel: CancelToken | None = None,
    progress: Callable[[int, int, str], None] | None = None,
) -> Path | None:
    """Run (or simulate) the plan; returns the path of the written log, if any."""
    trash = trash or default_trash
    total = len(plan.ops)
    for i, op in enumerate(plan.ops, 1):
        if cancel is not None and cancel.cancelled:
            op.status, op.message = OpStatus.SKIPPED, "cancelled"
            continue
        problem = preflight(op)
        if problem:
            op.status, op.message = OpStatus.SKIPPED, problem
        elif dry_run:
            op.status, op.message = OpStatus.PLANNED, "dry run: would send to Recycle Bin"
        else:
            try:
                trash(op.path)
            except Exception as exc:
                op.status, op.message = OpStatus.FAILED, str(exc)
            else:
                op.status, op.message = OpStatus.DONE, "sent to Recycle Bin"
        if progress is not None:
            progress(i, total, op.path)
    if log_dir is None:
        return None
    return write_log(plan, Path(log_dir), dry_run)


def write_log(plan: MergePlan, log_dir: Path, dry_run: bool) -> Path:
    log_dir.mkdir(parents=True, exist_ok=True)
    suffix = "-dryrun" if dry_run else ""
    json_path = log_dir / f"merge-{plan.id}{suffix}.jsonl"
    with json_path.open("w", encoding="utf-8") as f:
        header = {"plan": plan.id, "dry_run": dry_run, "time": time.time(), **plan.counts()}
        f.write(json.dumps(header) + "\n")
        for op in plan.ops:
            row = asdict(op)
            row["status"] = op.status.value
            f.write(json.dumps(row, ensure_ascii=False) + "\n")
    text_path = json_path.with_suffix(".log")
    with text_path.open("w", encoding="utf-8") as f:
        mode = "DRY RUN" if dry_run else "EXECUTED"
        f.write(f"File Analyzer merge {plan.id} ({mode}) {time.strftime('%Y-%m-%d %H:%M:%S')}\n")
        f.write(f"Summary: {plan.counts()}\n\n")
        for op in plan.ops:
            f.write(f"[{op.status.value.upper():7}] {op.op} {op.path}\n")
            f.write(f"          keep: {op.keeper}\n          why: {op.reason}\n")
            if op.message:
                f.write(f"          note: {op.message}\n")
        for label, why in plan.skipped_groups:
            f.write(f"[GROUP SKIPPED] {label}: {why}\n")
    return json_path
