"""Smoke test for the empty main window."""

from __future__ import annotations

from PySide6.QtWidgets import QLabel

from file_analyzer.ui.main_window import MainWindow


def test_main_window_constructs_with_title(qtbot) -> None:
    window = MainWindow()
    qtbot.addWidget(window)
    assert window.windowTitle() == "File Analyzer"
    central = window.centralWidget()
    assert central is not None
    assert central.findChild(QLabel) is not None
