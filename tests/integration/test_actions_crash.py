"""Kill the executor mid-plan, then recover and undo back to the original tree."""

from __future__ import annotations

import os
import sqlite3
import subprocess
import sys
from pathlib import Path

from file_analyzer.core.actions.executor import execute
from file_analyzer.core.actions.hashing import hash_file
from file_analyzer.core.actions.models import Member, MergeGroup, MergeOptions, OthersDisposition
from file_analyzer.core.actions.plan import build_merge_plan
from file_analyzer.core.actions.undo import undo_plan
from file_analyzer.core.platform.fsops import PosixFsOps


def test_crash_during_op_then_recover_and_undo(tmp_path: Path) -> None:
    _assert_crash(tmp_path, "during:1")


def test_crash_after_op_then_recover_and_undo(tmp_path: Path) -> None:
    _assert_crash(tmp_path, "after:1")


def _assert_crash(root: Path, spec: str) -> None:
    _layout(root)
    before = _snapshot(root / "work")
    env = os.environ.copy()
    env["FA_ACTIONS_CRASH"] = spec
    src = str(Path(__file__).resolve().parents[2] / "src")
    env["PYTHONPATH"] = src + os.pathsep + env.get("PYTHONPATH", "")
    proc = subprocess.run(
        [sys.executable, str(Path(__file__).resolve()), str(root)],
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 86, proc.stdout + proc.stderr
    fsops = PosixFsOps(trash_root=str(root / "trash"))
    conn = sqlite3.connect(root / "plan.db")
    undone = undo_plan(conn, "crash", fsops=fsops, logs_dir=str(root / "logs"))
    assert undone.failed == (), undone
    assert _snapshot(root / "work") == before


def _layout(root: Path) -> None:
    work = root / "work"
    work.mkdir(parents=True)
    (work / "keep.txt").write_bytes(b"alpha-keeper")
    (work / "copy1.txt").write_bytes(b"alpha-keeper")
    (work / "copy2.txt").write_bytes(b"alpha-keeper")


def _snapshot(root: Path) -> dict[str, str]:
    found: dict[str, str] = {}
    for path in sorted(root.rglob("*")):
        if path.is_file():
            found[path.relative_to(root).as_posix()] = hash_file(str(path))
    return found


def _child(root: Path) -> None:
    work = root / "work"

    def member(name: str, role: str) -> Member:
        path = work / name
        info = path.stat()
        if role not in ("keep", "remove", "undecided"):
            raise AssertionError(role)
        return Member(str(path), hash_file(str(path)), info.st_size, info.st_mtime_ns, role, False)

    plan = build_merge_plan(
        [
            MergeGroup(
                "g",
                (
                    member("keep.txt", "keep"),
                    member("copy1.txt", "remove"),
                    member("copy2.txt", "remove"),
                ),
            )
        ],
        MergeOptions(others=OthersDisposition.QUARANTINE, quarantine_root=str(root / "q")),
        plan_id="crash",
    )
    assert len(plan.ops) >= 2
    fsops = PosixFsOps(trash_root=str(root / "trash"))
    conn = sqlite3.connect(root / "plan.db")
    try:
        execute(conn, plan, fsops=fsops, logs_dir=str(root / "logs"))
    finally:
        conn.close()


if __name__ == "__main__":
    _child(Path(sys.argv[1]))
