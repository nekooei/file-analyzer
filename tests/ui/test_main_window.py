from __future__ import annotations

from pathlib import Path

import pytest
from PySide6.QtCore import Qt, QTimer
from PySide6.QtWidgets import QApplication, QMessageBox, QPushButton

pytest.importorskip("PySide6.QtWidgets")

from file_analyzer.core.models import GroupState, Role  # noqa: E402
from file_analyzer.ui.history_dialog import HistoryDialog  # noqa: E402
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


def test_merge_dialog_dry_run_then_execute(qtbot, window: MainWindow, corpus: Path) -> None:
    _scan(qtbot, window, corpus)
    assert window.result is not None
    before = {path for path in corpus.rglob("*") if path.is_file()}
    dialog = MergeDialog(
        window.result.groups,
        window.data_dir / "logs",
        window.data_dir / "catalog.db",
        window,
    )
    qtbot.addWidget(dialog)
    qtbot.waitUntil(lambda: not dialog.is_busy(), timeout=30000)
    assert dialog.preview is not None
    assert {path for path in corpus.rglob("*") if path.is_file()} == before
    assert dialog.table.rowCount() == len(dialog.preview.views)
    assert dialog.execute_btn.isEnabled()
    assert "Dry run" in dialog.info.text()
    assert dialog.recycle_radio.isChecked()

    dialog.execute()
    qtbot.waitUntil(lambda: not dialog.is_busy(), timeout=30000)
    assert dialog.executed
    assert dialog.preview is not None
    assert all(view.status == "done" for view in dialog.preview.views)
    assert dialog.last_log is not None and dialog.last_log.exists()
    removed = [
        member.entry.path
        for group in window.result.groups
        if group.state is GroupState.READY
        for member in group.members
        if member.role is Role.REMOVE
    ]
    assert removed
    assert all(not Path(path).exists() for path in removed)
    assert not (corpus / "Old" / "beach - Copy.jpg").exists()


def test_quarantine_history_undo_restores_tree(qtbot, window: MainWindow, corpus: Path) -> None:
    original = {
        path.relative_to(corpus).as_posix(): path.read_bytes()
        for path in corpus.rglob("*")
        if path.is_file()
    }
    _scan(qtbot, window, corpus)
    assert window.result is not None
    assert window.history_action.text().startswith("History")
    dialog = MergeDialog(
        window.result.groups,
        window.data_dir / "logs",
        window.data_dir / "catalog.db",
        window,
        quarantine_root=str(window.data_dir.parent / "quarantine"),
    )
    dialog.show()
    qtbot.addWidget(dialog)
    qtbot.waitUntil(lambda: not dialog.is_busy(), timeout=30000)
    qtbot.mouseClick(dialog.quarantine_radio, Qt.MouseButton.LeftButton)
    qtbot.waitUntil(lambda: not dialog.is_busy(), timeout=30000)
    assert dialog.quarantine_radio.isChecked()
    assert "quarantine" in dialog.info.text()
    dialog.execute()
    qtbot.waitUntil(lambda: not dialog.is_busy(), timeout=30000)
    assert dialog.executed
    assert not (corpus / "Old" / "beach - Copy.jpg").exists()

    history = HistoryDialog(window.data_dir / "catalog.db", window.data_dir / "logs", window)
    history.show()
    qtbot.addWidget(history)
    assert history.table.rowCount() == 1
    log_button = history.table.cellWidget(0, 4)
    undo_button = history.table.cellWidget(0, 5)
    assert isinstance(log_button, QPushButton) and log_button.isEnabled()
    assert isinstance(undo_button, QPushButton) and undo_button.isEnabled()
    plan = history.plan_at(0)
    assert plan.log_path is not None and Path(plan.log_path).is_file()

    def _accept_yes() -> None:
        app = QApplication.instance()
        if app is None:
            return
        for widget in app.topLevelWidgets():
            if isinstance(widget, QMessageBox) and widget.isVisible():
                yes = widget.button(QMessageBox.StandardButton.Yes)
                if yes is not None:
                    yes.click()
                return
        QTimer.singleShot(50, _accept_yes)

    QTimer.singleShot(50, _accept_yes)
    undo_button.click()
    qtbot.waitUntil(lambda: not history.is_busy(), timeout=30000)
    restored = {
        path.relative_to(corpus).as_posix(): path.read_bytes()
        for path in corpus.rglob("*")
        if path.is_file()
    }
    assert restored == original
