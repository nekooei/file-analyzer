from __future__ import annotations

from pathlib import Path

from PySide6.QtCore import QThread, Slot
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

from ..core.actions.merge import MergePlan, OpStatus
from ..core.models import Status
from .format import STATUS_COLORS, human_size
from .workers import MergeWorker

COLUMNS = ["Result", "File to recycle", "Size", "Kept copy", "Why", "Note"]
_OP_COLORS = {
    OpStatus.PLANNED: STATUS_COLORS[Status.UNSUPPORTED],
    OpStatus.DONE: STATUS_COLORS[Status.OK],
    OpStatus.SKIPPED: STATUS_COLORS[Status.SUSPECT],
    OpStatus.FAILED: STATUS_COLORS[Status.CORRUPT],
}


class MergeDialog(QDialog):
    """Preview (dry run) a merge plan, then optionally execute it."""

    def __init__(self, plan: MergePlan, log_dir: Path, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setWindowTitle("Merge duplicates")
        self.resize(1100, 600)
        self.plan = plan
        self.log_dir = log_dir
        self.executed = False
        self.last_log: Path | None = None
        self._thread: QThread | None = None
        self._worker: MergeWorker | None = None
        self._dry_run = True

        self.info = QLabel()
        self.info.setWordWrap(True)
        self.table = QTableWidget(0, len(COLUMNS))
        self.table.setHorizontalHeaderLabels(COLUMNS)
        self.table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self.table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self.table.horizontalHeader().setSectionResizeMode(QHeaderView.ResizeMode.Interactive)
        self.table.horizontalHeader().setStretchLastSection(True)
        self.table.setColumnWidth(1, 380)
        self.table.setColumnWidth(3, 300)
        self.progress = QProgressBar()
        self.execute_btn = QPushButton("Send to Recycle Bin")
        self.execute_btn.setEnabled(False)
        self.close_btn = QPushButton("Close")

        buttons = QHBoxLayout()
        buttons.addStretch(1)
        buttons.addWidget(self.execute_btn)
        buttons.addWidget(self.close_btn)
        layout = QVBoxLayout(self)
        layout.addWidget(self.info)
        layout.addWidget(self.table, 1)
        layout.addWidget(self.progress)
        layout.addLayout(buttons)

        self.execute_btn.clicked.connect(self.confirm_and_execute)
        self.close_btn.clicked.connect(self.reject)

        self._fill_table()
        self._run(dry_run=True)

    def _fill_table(self) -> None:
        self.table.setRowCount(len(self.plan.ops))
        for row, op in enumerate(self.plan.ops):
            values = [
                op.status.value,
                op.path,
                human_size(op.size),
                op.keeper,
                op.reason,
                op.message,
            ]
            for col, value in enumerate(values):
                item = QTableWidgetItem(value)
                item.setToolTip(value)
                if col == 0:
                    item.setForeground(_OP_COLORS[op.status])
                self.table.setItem(row, col, item)

    def _summary(self, dry_run: bool) -> str:
        counts = self.plan.counts()
        planned = counts.get(OpStatus.PLANNED.value, 0)
        done = counts.get(OpStatus.DONE.value, 0)
        skipped = counts.get(OpStatus.SKIPPED.value, 0)
        failed = counts.get(OpStatus.FAILED.value, 0)
        size = human_size(self.plan.reclaimable)
        if dry_run:
            text = (
                f"<b>Dry run:</b> {planned:,} files ({size}) would be sent to the Recycle Bin; "
                f"{skipped:,} skipped by safety checks. Nothing has been changed yet."
            )
        else:
            text = (
                f"<b>Done:</b> {done:,} files ({size}) sent to the Recycle Bin, "
                f"{skipped:,} skipped, {failed:,} failed."
            )
        if self.plan.skipped_groups:
            text += (
                f"<br>{len(self.plan.skipped_groups):,} groups were left alone "
                "(need review or have no healthy copy)."
            )
        if self.last_log:
            text += f"<br>Log: {self.last_log}"
        return text

    def _run(self, dry_run: bool) -> None:
        self.execute_btn.setEnabled(False)
        self.progress.setRange(0, max(1, len(self.plan.ops)))
        self.progress.setValue(0)
        self.info.setText("Checking files…" if dry_run else "Sending files to the Recycle Bin…")
        self._dry_run = dry_run
        self._thread = QThread(self)
        self._worker = MergeWorker(self.plan, dry_run, self.log_dir)
        self._worker.moveToThread(self._thread)
        self._thread.started.connect(self._worker.run)
        # Connect to slots of this QObject (not lambdas) so they are queued onto the
        # GUI thread; a lambda would run on the worker thread and touch widgets there.
        self._worker.progress.connect(self._on_progress)
        self._worker.finished.connect(self._on_finished)
        self._worker.failed.connect(self._on_failed)
        self._worker.finished.connect(self._thread.quit)
        self._worker.failed.connect(self._thread.quit)
        self._thread.finished.connect(self._cleanup)
        self._thread.start()

    def is_busy(self) -> bool:
        return self._thread is not None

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
        self.progress.setValue(done)

    @Slot(object)
    def _on_finished(self, log: Path | None) -> None:
        self.last_log = log
        self._fill_table()
        self.info.setText(self._summary(self._dry_run))
        if self._dry_run:
            planned = self.plan.counts().get(OpStatus.PLANNED.value, 0)
            self.execute_btn.setEnabled(planned > 0)
            self.execute_btn.setText(
                f"Send {planned:,} files ({human_size(self.plan.reclaimable)}) to Recycle Bin"
            )
        else:
            self.executed = True
            self.execute_btn.setText("Done")

    @Slot(str)
    def _on_failed(self, message: str) -> None:
        self.info.setText(f"Merge failed: {message}")
        QMessageBox.critical(self, "Merge failed", message)

    @Slot()
    def confirm_and_execute(self) -> None:
        planned = self.plan.counts().get(OpStatus.PLANNED.value, 0)
        answer = QMessageBox.question(
            self,
            "Send to Recycle Bin?",
            f"Send {planned:,} duplicate or damaged files ({human_size(self.plan.reclaimable)}) "
            "to the Recycle Bin? One healthy copy of each group is kept. "
            "Files are re-checked right before each one is moved.",
        )
        if answer == QMessageBox.StandardButton.Yes:
            self.execute()

    def execute(self) -> None:
        self._run(dry_run=False)

    def reject(self) -> None:
        if self._worker is not None:
            self._worker.cancel()
        if self._thread is not None:
            self._thread.quit()
            self._thread.wait(10000)
        super().reject()
