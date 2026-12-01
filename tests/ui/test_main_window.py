from __future__ import annotations

import os
from pathlib import Path

import pytest

pytest.importorskip("PySide6.QtWidgets")

from file_analyzer.core.actions import merge  # noqa: E402
from file_analyzer.core.actions.merge import OpStatus, build_plan  # noqa: E402
from file_analyzer.ui.main_window import MainWindow  # noqa: E402
from file_analyzer.ui.merge_dialog import MergeDialog  # noqa: E402


@pytest.fixture
def window(qtbot, tmp_path: Path) -> MainWindow:
    w = MainWindow(data_dir=tmp_path / "appdata")
    qtbot.addWidget(w)
    return w


def _scan(qtbot, window: MainWindow, root: Path) -> None:
    window.path_edit.setText(str(root))
    window.start_scan()
    assert window.is_scanning()
    qtbot.waitUntil(lambda: not window.is_scanning(), timeout=30000)


def test_scan_populates_tree(qtbot, window: MainWindow, corpus: Path) -> None:
    assert window.deep_check.isChecked() is False
    _scan(qtbot, window, corpus)
    assert window.result is not None
    assert window.model.rowCount() == 3
    statuses = set()
    for row in range(window.model.rowCount()):
        group = window.model.item(row, 0)
        assert group.rowCount() >= 2
        for child in range(group.rowCount()):
            statuses.add(group.child(child, 2).text())
    assert "Corrupt" in statuses and "OK" in statuses
    assert window.merge_btn.isEnabled()
    assert window.scan_btn.isEnabled()
    assert (tmp := window.data_dir / "catalog.db").exists(), tmp


def test_deep_check_scans(qtbot, window: MainWindow, corpus: Path) -> None:
    window.deep_check.setChecked(True)
    _scan(qtbot, window, corpus)
    assert window.result is not None
    assert window.model.rowCount() == 3
    assert window.scan_btn.isEnabled()


def test_cancel_returns_to_idle(qtbot, window: MainWindow, corpus: Path) -> None:
    window.path_edit.setText(str(corpus))
    window.start_scan()
    window.cancel_scan()
    qtbot.waitUntil(lambda: not window.is_scanning(), timeout=30000)
    assert window.scan_btn.isEnabled()
    assert not window.cancel_btn.isEnabled()


def test_merge_dialog_dry_run_then_execute(
    qtbot, window: MainWindow, corpus: Path, monkeypatch
) -> None:
    trashed: list[str] = []

    def fake_trash(path: str) -> None:
        trashed.append(path)
        os.remove(path)

    monkeypatch.setattr(merge, "default_trash", fake_trash)
    _scan(qtbot, window, corpus)
    assert window.result is not None
    plan = build_plan(window.result.groups)
    dialog = MergeDialog(plan, window.data_dir / "logs", window)
    qtbot.addWidget(dialog)
    qtbot.waitUntil(lambda: not dialog.is_busy(), timeout=30000)
    assert trashed == []
    assert dialog.table.rowCount() == len(plan.ops)
    assert dialog.execute_btn.isEnabled()
    assert "Dry run" in dialog.info.text()

    dialog.execute()
    qtbot.waitUntil(lambda: not dialog.is_busy(), timeout=30000)
    assert dialog.executed
    assert sorted(trashed) == sorted(o.path for o in plan.ops)
    assert all(o.status is OpStatus.DONE for o in plan.ops)
    assert dialog.last_log is not None and dialog.last_log.exists()
    assert not (corpus / "Old" / "beach - Copy.jpg").exists()
