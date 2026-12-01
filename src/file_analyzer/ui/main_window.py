"""Top-level application window."""

from __future__ import annotations

from PySide6.QtCore import Qt
from PySide6.QtWidgets import QLabel, QMainWindow, QVBoxLayout, QWidget


class MainWindow(QMainWindow):
    def __init__(self) -> None:
        super().__init__()
        self.setWindowTitle("File Analyzer")
        self.resize(1024, 700)

        central = QWidget()
        layout = QVBoxLayout(central)
        placeholder = QLabel("No scan loaded")
        placeholder.setAlignment(Qt.AlignmentFlag.AlignCenter)
        layout.addWidget(placeholder)
        self.setCentralWidget(central)
