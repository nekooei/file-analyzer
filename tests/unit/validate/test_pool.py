"""Process-pool timeout and crash handling."""

from __future__ import annotations

from pathlib import Path

from file_analyzer.core.validate.base import Mode, Status
from file_analyzer.core.validate.pool import _debug_crash_worker, _debug_sleep_worker, validate_many


def test_timeout_is_error_not_ok(tmp_path: Path) -> None:
    target = tmp_path / "slow.txt"
    target.write_text("hello\n")
    results = list(
        validate_many(
            [target],
            mode=Mode.QUICK,
            timeout=1.5,
            max_workers=1,
            worker=_debug_sleep_worker,
        )
    )
    assert len(results) == 1
    _path, result = results[0]
    assert result.status is Status.ERROR
    assert any("timed out" in line for line in result.evidence)


def test_worker_crash_is_error(tmp_path: Path) -> None:
    target = tmp_path / "boom.txt"
    target.write_text("hello\n")
    results = list(
        validate_many(
            [target],
            mode=Mode.QUICK,
            timeout=15,
            max_workers=1,
            worker=_debug_crash_worker,
        )
    )
    assert len(results) == 1
    _path, result = results[0]
    assert result.status is Status.ERROR
    assert any("crashed" in line for line in result.evidence)


def test_pool_validates_a_real_text_file(tmp_path: Path) -> None:
    target = tmp_path / "note.txt"
    target.write_text("plain\n")
    results = dict(validate_many([target], mode=Mode.QUICK, timeout=30, max_workers=1))
    assert results[target].status is Status.OK
