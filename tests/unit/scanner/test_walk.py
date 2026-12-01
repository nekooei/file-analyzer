from __future__ import annotations

import os
from pathlib import Path

import pytest

from file_analyzer.core.scanner.walk import (
    DEFAULT_EXCLUSIONS,
    CancelToken,
    FileEntry,
    WalkError,
    WalkProgress,
    compile_exclusions,
    is_excluded,
    resolve_exclusions,
    walk,
)


def _files(root: Path, **kwargs: object) -> list[FileEntry]:
    return [item for item in walk([str(root)], **kwargs) if isinstance(item, FileEntry)]  # type: ignore[arg-type]


def test_walk_nested_and_skips_symlinks(tmp_path: Path) -> None:
    nested = tmp_path / "a" / "b"
    nested.mkdir(parents=True)
    (nested / "keep.txt").write_text("k")
    real = tmp_path / "real"
    real.mkdir()
    (real / "inside.txt").write_text("i")
    (tmp_path / "loop").symlink_to(real, target_is_directory=True)
    (tmp_path / "file.link").symlink_to(nested / "keep.txt")
    found = {entry.name for entry in _files(tmp_path)}
    assert found == {"keep.txt", "inside.txt"}
    paths = [entry.path for entry in _files(tmp_path)]
    assert sum(path.endswith("inside.txt") for path in paths) == 1


def test_follow_reparse_does_not_loop(tmp_path: Path) -> None:
    real = tmp_path / "real"
    real.mkdir()
    (real / "a.txt").write_text("a")
    (real / "loop").symlink_to(real, target_is_directory=True)
    found = _files(tmp_path, skip_reparse=False)
    assert [entry.name for entry in found] == ["a.txt"]


def test_default_exclusions_and_user_globs(tmp_path: Path) -> None:
    assert "$RECYCLE.BIN" in DEFAULT_EXCLUSIONS
    (tmp_path / "$RECYCLE.BIN").mkdir()
    (tmp_path / "$RECYCLE.BIN" / "secret.txt").write_text("s")
    (tmp_path / "System Volume Information").mkdir()
    (tmp_path / "System Volume Information" / "y.txt").write_text("y")
    (tmp_path / "keep.txt").write_text("k")
    (tmp_path / "notes.log").write_text("l")
    names = {entry.name for entry in _files(tmp_path, exclusions=("*.log",))}
    assert names == {"keep.txt"}


def test_exclusion_component_and_glob() -> None:
    compiled = compile_exclusions(resolve_exclusions(("*.tmp", "skip/me")))
    assert is_excluded(compiled, root="/r", path="/r/skip/me/a", name="a")
    assert is_excluded(compiled, root="/r", path="/r/a.tmp", name="a.tmp")
    assert not is_excluded(compiled, root="/r", path="/r/a.txt", name="a.txt")


def test_permission_error_is_recorded(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    blocked = tmp_path / "blocked"
    blocked.mkdir()
    (blocked / "x.txt").write_text("x")
    (tmp_path / "ok.txt").write_text("ok")
    real = os.scandir

    def scandir(path: str | os.PathLike[str]) -> object:
        if str(path).endswith("blocked"):
            raise PermissionError(13, "denied", str(path))
        return real(path)

    monkeypatch.setattr(os, "scandir", scandir)
    items = list(walk([str(tmp_path)]))
    assert any(isinstance(item, WalkError) and item.path.endswith("blocked") for item in items)
    assert any(isinstance(item, FileEntry) and item.name == "ok.txt" for item in items)


def test_progress_is_throttled_and_cancel_stops(tmp_path: Path) -> None:
    for index in range(30):
        (tmp_path / f"f{index}.txt").write_text("x")
    calls: list[WalkProgress] = []
    list(walk([str(tmp_path)], on_progress=calls.append, progress_interval_s=1e9))
    assert len(calls) == 1
    assert calls[0].files == 30
    assert calls[0].completed is True

    calls.clear()
    list(walk([str(tmp_path)], on_progress=calls.append, progress_interval_s=0))
    assert len(calls) >= 30

    seen: list[FileEntry] = []

    def stop() -> bool:
        return len(seen) >= 3

    for item in walk([str(tmp_path)], stop=stop, on_progress=calls.append):
        if isinstance(item, FileEntry):
            seen.append(item)
    assert len(seen) < 30
    token = CancelToken()
    token.cancel()
    assert token.cancelled
    cancelled = [
        item for item in walk([str(tmp_path)], cancel=token) if isinstance(item, FileEntry)
    ]
    assert cancelled == []


def test_long_relative_path_and_root_file(tmp_path: Path) -> None:
    current = tmp_path
    for index in range(12):
        current = current / ("d" * 20 + str(index))
    current.mkdir(parents=True)
    target = current / ("f" * 40 + ".txt")
    target.write_text("hi")
    found = _files(tmp_path)
    assert any(entry.name.startswith("f" * 20) for entry in found)
    alone = tmp_path / "solo.txt"
    alone.write_text("s")
    solo = _files(alone)
    assert len(solo) == 1
    assert solo[0].size == 1
    assert solo[0].attrs != 0


def test_missing_root_is_an_error(tmp_path: Path) -> None:
    missing = tmp_path / "nope"
    items = list(walk([str(missing), str(tmp_path)]))
    assert any(isinstance(item, WalkError) for item in items)
