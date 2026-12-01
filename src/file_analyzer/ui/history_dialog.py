from __future__ import annotations

from pathlib import Path

from PySide6.QtCore import QThread, QUrl, Slot
from PySide6.QtGui import QDesktopServices
from PySide6.QtWidgets import (
    QAbstractItemView,
    QDialog,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QMessageBox,
    QProgressBar,
    QPushButton,
    QTableWidget,
    QTableWidgetItem,
    QVBoxLayout,
    QWidget,
)

from ..core.actions.journal import PlanSummary, list_plans
from ..core.actions.undo import UndoResult
from ..core.platform.fsops import FsOps
from ..core.store.catalog import Catalog
from .format import human_size
from .workers import UndoWorker

COLUMNS = ["When", "Status", "Still undoable", "Size", "Log", "Undo"]


class HistoryDialog(QDialog):
    """Past merge plans, with per-plan undo and a link to the plan log."""

    def __init__(
        self,
        db_path: Path,
        log_dir: Path,
        parent: QWidget | None = None,
        *,
        fsops: FsOps | None = None,
    ) -> None:
        super().__init__(parent)
        self.setWindowTitle("Merge history")
        self.resize(900, 480)
        self.db_path = db_path
        self.log_dir = log_dir
        self.fsops = fsops
        self.undone = False
        self._plans: list[PlanSummary] = []
        self._thread: QThread | None = None
        self._worker: UndoWorker | None = None

        self.info = QLabel("Past merges. Undo puts files back and checks their contents.")
        self.info.setWordWrap(True)
        self.table = QTableWidget(0, len(COLUMNS))
        self.table.setHorizontalHeaderLabels(COLUMNS)
        self.table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self.table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self.table.horizontalHeader().setSectionResizeMode(QHeaderView.ResizeMode.Interactive)
        self.table.horizontalHeader().setStretchLastSection(True)
        self.progress = QProgressBar()
        self.progress.setRange(0, 1)
        self.close_btn = QPushButton("Close")
        buttons = QHBoxLayout()
        buttons.addStretch(1)
        buttons.addWidget(self.close_btn)
        layout = QVBoxLayout(self)
        layout.addWidget(self.info)
        layout.addWidget(self.table, 1)
        layout.addWidget(self.progress)
        layout.addLayout(buttons)
        self.close_btn.clicked.connect(self.reject)
        self.reload()

    def reload(self) -> None:
        with Catalog(self.db_path) as catalog:
            self._plans = list(list_plans(catalog.connection))
        self.table.setRowCount(len(self._plans))
        for row, plan in enumerate(self._plans):
            values = [
                plan.created_at,
                plan.status,
                str(plan.done_count),
                human_size(plan.bytes_reclaimed),
            ]
            for col, value in enumerate(values):
                item = QTableWidgetItem(value)
                item.setToolTip(plan.plan_id)
                self.table.setItem(row, col, item)
            log_btn = QPushButton("Open log")
            log_btn.setEnabled(bool(plan.log_path) and Path(plan.log_path or "").is_file())
            log_btn.clicked.connect(lambda _checked=False, path=plan.log_path: self._open_log(path))
            undo_btn = QPushButton("Undo")
            undo_btn.setEnabled(plan.done_count > 0)
            undo_btn.clicked.connect(
                lambda _checked=False, plan_id=plan.plan_id: self.confirm_undo(plan_id)
            )
            self.table.setCellWidget(row, 4, log_btn)
            self.table.setCellWidget(row, 5, undo_btn)

    def plan_at(self, row: int) -> PlanSummary:
        return self._plans[row]

    def is_busy(self) -> bool:
        return self._thread is not None

    def _open_log(self, path: str | None) -> None:
        if not path:
            return
        QDesktopServices.openUrl(QUrl.fromLocalFile(path))

    @Slot()
    def confirm_undo(self, plan_id: str) -> None:
        if self.is_busy():
            return
        answer = QMessageBox.question(
            self,
            "Undo merge?",
            "Put the files from this merge back, and check that their contents still match? "
            "Files sent to the Recycle Bin can only come back if the bin still has them.",
        )
        if answer == QMessageBox.StandardButton.Yes:
            self.undo(plan_id)

    def undo(self, plan_id: str) -> None:
        if self.is_busy():
            return
        self.info.setText(f"Undoing {plan_id}…")
        self.progress.setRange(0, 0)
        self._thread = QThread(self)
        self._worker = UndoWorker(plan_id, self.db_path, self.log_dir, self.fsops)
        self._worker.moveToThread(self._thread)
        self._thread.started.connect(self._worker.run)
        self._worker.progress.connect(self._on_progress)
        self._worker.finished.connect(self._on_finished)
        self._worker.failed.connect(self._on_failed)
        self._worker.finished.connect(self._thread.quit)
        self._worker.failed.connect(self._thread.quit)
        self._thread.finished.connect(self._cleanup)
        self._thread.start()

    @Slot()
    def _cleanup(self) -> None:
        if self._worker is not None:
            self._worker.deleteLater()
        if self._thread is not None:
            self._thread.deleteLater()
        self._worker = None
        self._thread = None

    @Slot(int, int, str)
    def _on_progress(self, done: int, total: int, path: str) -> None:
        self.progress.setRange(0, max(1, total))
        self.progress.setValue(done)

    @Slot(object)
    def _on_finished(self, result: object) -> None:
        self.progress.setRange(0, 1)
        self.progress.setValue(1)
        self.reload()
        if not isinstance(result, UndoResult):
            self.info.setText("Undo finished.")
            return
        self.undone = result.undone > 0
        if result.failed:
            detail = "; ".join(f"step {seq}: {message}" for seq, message in result.failed)
            self.info.setText(f"Undo incomplete ({result.status}). {detail}")
            QMessageBox.warning(self, "Undo incomplete", detail)
            return
        self.info.setText(f"Undo {result.status}: {result.undone:,} steps reversed.")

    @Slot(str)
    def _on_failed(self, message: str) -> None:
        self.progress.setRange(0, 1)
        self.progress.setValue(0)
        self.info.setText(f"Undo failed: {message}")
        QMessageBox.critical(self, "Undo failed", message)

    def reject(self) -> None:
        if self._worker is not None:
            self._worker.cancel()
        if self._thread is not None:
            self._thread.quit()
            self._thread.wait(10000)
        super().reject()
