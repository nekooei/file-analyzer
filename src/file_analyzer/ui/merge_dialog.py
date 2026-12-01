from __future__ import annotations

import uuid
from pathlib import Path

from PySide6.QtCore import QThread, Slot
from PySide6.QtWidgets import (
    QAbstractItemView,
    QButtonGroup,
    QDialog,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QMessageBox,
    QProgressBar,
    QPushButton,
    QRadioButton,
    QTableWidget,
    QTableWidgetItem,
    QVBoxLayout,
    QWidget,
)

from ..core.actions.executor import ExecuteResult
from ..core.actions.merge import (
    AdaptedPlan,
    PlannedView,
    PlanPreview,
    adapt_groups,
    hardlink_available,
)
from ..core.actions.models import MergeOptions, OthersDisposition
from ..core.models import DuplicateGroup, Status
from ..core.platform.fsops import FsOps
from .format import STATUS_COLORS, human_size
from .workers import MergeWorker

COLUMNS = ["Result", "File", "Size", "Kept copy", "Why", "Note"]
_STATUS_COLOR = {
    "planned": STATUS_COLORS[Status.UNSUPPORTED],
    "done": STATUS_COLORS[Status.OK],
    "skipped": STATUS_COLORS[Status.SUSPECT],
    "failed": STATUS_COLORS[Status.CORRUPT],
    "cancelled": STATUS_COLORS[Status.SUSPECT],
}
_VERB = {
    OthersDisposition.RECYCLE: "sent to the Recycle Bin",
    OthersDisposition.QUARANTINE: "moved to quarantine",
    OthersDisposition.HARDLINK: "replaced with a hardlink",
}
_DOING = {
    OthersDisposition.RECYCLE: "Sending files to the Recycle Bin…",
    OthersDisposition.QUARANTINE: "Moving files to quarantine…",
    OthersDisposition.HARDLINK: "Replacing copies with hardlinks…",
}
_BUTTON = {
    OthersDisposition.RECYCLE: "to the Recycle Bin",
    OthersDisposition.QUARANTINE: "to quarantine",
    OthersDisposition.HARDLINK: "with hardlinks",
}


def _counts_reclaimed(view: PlannedView) -> bool:
    return view.status == "done" and view.op != "quarantine_move"


def _counts_quarantined(view: PlannedView) -> bool:
    return view.status == "done" and view.op == "quarantine_move"


class MergeDialog(QDialog):
    """Preview (dry run) a merge plan, then optionally execute it."""

    def __init__(
        self,
        groups: list[DuplicateGroup],
        log_dir: Path,
        db_path: Path,
        parent: QWidget | None = None,
        *,
        quarantine_root: str | None = None,
        fsops: FsOps | None = None,
        protected_paths: tuple[str, ...] = (),
        allow_appdata: bool = False,
    ) -> None:
        super().__init__(parent)
        self.setWindowTitle("Merge duplicates")
        self.resize(1100, 640)
        self.groups = groups
        self.log_dir = log_dir
        self.db_path = db_path
        self.quarantine_root = quarantine_root
        self.fsops = fsops
        self.protected_paths = protected_paths
        self.allow_appdata = allow_appdata
        self.executed = False
        self.last_log: Path | None = None
        self.adapted: AdaptedPlan | None = None
        self.preview: PlanPreview | None = None
        self._thread: QThread | None = None
        self._worker: MergeWorker | None = None
        self._dry_run = True
        self._ready = False

        self.info = QLabel()
        self.info.setWordWrap(True)
        self.recycle_radio = QRadioButton("Recycle Bin")
        self.quarantine_radio = QRadioButton("Quarantine folder")
        self.hardlink_radio = QRadioButton("Replace with hardlink")
        self.recycle_radio.setChecked(True)
        self._modes = QButtonGroup(self)
        self._modes.addButton(self.recycle_radio)
        self._modes.addButton(self.quarantine_radio)
        self._modes.addButton(self.hardlink_radio)
        allowed, hint = hardlink_available(groups, fsops)
        self.hardlink_radio.setEnabled(allowed)
        self.hardlink_radio.setToolTip(hint)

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

        choices = QHBoxLayout()
        choices.addWidget(QLabel("Removed copies:"))
        choices.addWidget(self.recycle_radio)
        choices.addWidget(self.quarantine_radio)
        choices.addWidget(self.hardlink_radio)
        choices.addStretch(1)
        buttons = QHBoxLayout()
        buttons.addStretch(1)
        buttons.addWidget(self.execute_btn)
        buttons.addWidget(self.close_btn)
        layout = QVBoxLayout(self)
        layout.addWidget(self.info)
        layout.addLayout(choices)
        layout.addWidget(self.table, 1)
        layout.addWidget(self.progress)
        layout.addLayout(buttons)

        self.execute_btn.clicked.connect(self.confirm_and_execute)
        self.close_btn.clicked.connect(self.reject)
        self.recycle_radio.toggled.connect(self._on_disposition)
        self.quarantine_radio.toggled.connect(self._on_disposition)
        self.hardlink_radio.toggled.connect(self._on_disposition)

        self._ready = True
        self._run(dry_run=True)

    def disposition(self) -> OthersDisposition:
        if self.hardlink_radio.isChecked():
            return OthersDisposition.HARDLINK
        if self.quarantine_radio.isChecked():
            return OthersDisposition.QUARANTINE
        return OthersDisposition.RECYCLE

    def _options(self) -> MergeOptions:
        return MergeOptions(
            others=self.disposition(),
            quarantine_root=self.quarantine_root,
            protected_paths=self.protected_paths,
            allow_appdata=self.allow_appdata,
        )

    def _fill_preview(self, preview: PlanPreview) -> None:
        self.table.setRowCount(len(preview.views))
        for row, view in enumerate(preview.views):
            values = [
                view.status,
                view.path,
                human_size(view.size),
                view.keeper,
                view.reason,
                view.message,
            ]
            for col, value in enumerate(values):
                item = QTableWidgetItem(value)
                item.setToolTip(value)
                if col == 0:
                    item.setForeground(_STATUS_COLOR.get(view.status, _STATUS_COLOR["planned"]))
                self.table.setItem(row, col, item)

    def _summary(self, preview: PlanPreview, *, done: bool) -> str:
        counts = preview.counts()
        planned = counts.get("done", 0) if done else counts.get("planned", 0)
        skipped = counts.get("skipped", 0)
        failed = counts.get("failed", 0)
        mode = self.disposition()
        if mode is OthersDisposition.QUARANTINE:
            amount = preview.quarantined
        else:
            amount = preview.reclaimable
        verb = _VERB[mode]
        if done:
            text = (
                f"<b>Done:</b> {planned:,} files ({human_size(amount)}) {verb}, "
                f"{skipped:,} skipped, {failed:,} failed."
            )
        else:
            text = (
                f"<b>Dry run:</b> {planned:,} files ({human_size(amount)}) would be {verb}; "
                f"{skipped:,} skipped by safety checks. Nothing has been changed yet."
            )
        if preview.skipped_groups:
            text += (
                f"<br>{len(preview.skipped_groups):,} groups were left alone "
                "(need review or have no healthy copy)."
            )
        if preview.warnings:
            text += "<br>" + "<br>".join(preview.warnings)
        if preview.blocking:
            text += "<br><b>Cannot run:</b> " + "; ".join(preview.blocking)
        if self.last_log:
            text += f"<br>Log: {self.last_log}"
        return text

    def _run(self, dry_run: bool) -> None:
        self._set_busy(True)
        self.adapted = adapt_groups(
            self.groups,
            self._options(),
            fsops=self.fsops,
            plan_id=uuid.uuid4().hex,
        )
        self.progress.setRange(0, max(1, len(self.adapted.plan.ops)))
        self.progress.setValue(0)
        self.info.setText("Checking files…" if dry_run else _DOING[self.disposition()])
        self._dry_run = dry_run
        self._thread = QThread(self)
        self._worker = MergeWorker(
            self.adapted, dry_run, self.log_dir, self.db_path, self.fsops
        )
        self._worker.moveToThread(self._thread)
        self._thread.started.connect(self._worker.run)
        self._worker.progress.connect(self._on_progress)
        self._worker.finished.connect(self._on_finished)
        self._worker.failed.connect(self._on_failed)
        self._worker.finished.connect(self._thread.quit)
        self._worker.failed.connect(self._thread.quit)
        self._thread.finished.connect(self._cleanup)
        self._thread.start()

    def _set_busy(self, busy: bool) -> None:
        self.execute_btn.setEnabled(False)
        self.recycle_radio.setEnabled(not busy)
        self.quarantine_radio.setEnabled(not busy)
        if not busy:
            allowed, hint = hardlink_available(self.groups, self.fsops)
            self.hardlink_radio.setEnabled(allowed)
            self.hardlink_radio.setToolTip(hint)
        else:
            self.hardlink_radio.setEnabled(False)

    def is_busy(self) -> bool:
        return self._thread is not None

    @Slot(bool)
    def _on_disposition(self, checked: bool) -> None:
        if not checked or not self._ready or self.is_busy() or self.executed:
            return
        self._run(dry_run=True)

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
        self.progress.setMaximum(max(1, total))
        self.progress.setValue(done)

    @Slot(object)
    def _on_finished(self, result: object) -> None:
        if isinstance(result, PlanPreview):
            self.preview = result
            self.last_log = Path(result.log_path) if result.log_path else None
            self._fill_preview(result)
            self.info.setText(self._summary(result, done=False))
            planned = result.counts().get("planned", 0)
            blocked = bool(result.blocking)
            self._set_busy(False)
            self.execute_btn.setEnabled(planned > 0 and not blocked)
            where = _BUTTON[self.disposition()]
            if self.disposition() is OthersDisposition.QUARANTINE:
                amount = result.quarantined
            else:
                amount = result.reclaimable
            self.execute_btn.setText(f"Apply {planned:,} files ({human_size(amount)}) {where}")
            return
        if isinstance(result, ExecuteResult):
            self.executed = True
            self.last_log = Path(result.log_path) if result.log_path else self.last_log
            self._apply_result(result)
            self._set_busy(False)
            self.execute_btn.setEnabled(False)
            self.execute_btn.setText("Done")
            self.recycle_radio.setEnabled(False)
            self.quarantine_radio.setEnabled(False)
            self.hardlink_radio.setEnabled(False)
            return
        self._set_busy(False)
        self.info.setText("Merge finished without a result.")

    def _apply_result(self, result: ExecuteResult) -> None:
        from ..core.actions.journal import list_ops
        from ..core.store.catalog import Catalog

        messages: dict[int, tuple[str, str]] = {}
        with Catalog(self.db_path) as catalog:
            for record in list_ops(catalog.connection, result.plan_id):
                messages[record.seq] = (record.status, record.error or "")
        if self.preview is None or self.adapted is None:
            self.info.setText(f"<b>{result.status}</b>")
            return
        views = []
        for view in self.preview.views:
            status, note = messages.get(view.seq, (view.status, view.message))
            shown = "done" if status == "done" else status
            views.append(
                type(view)(
                    view.seq,
                    view.op,
                    shown,
                    view.path,
                    view.size,
                    view.keeper,
                    view.reason,
                    note or view.message,
                )
            )
        updated = PlanPreview(
            plan_id=result.plan_id,
            views=tuple(views),
            skipped_groups=self.preview.skipped_groups,
            warnings=self.preview.warnings,
            blocking=(),
            log_path=result.log_path,
            json_log_path=result.json_log_path,
            reclaimable=sum(view.size for view in views if _counts_reclaimed(view)),
            quarantined=sum(view.size for view in views if _counts_quarantined(view)),
        )
        self.preview = updated
        self._fill_preview(updated)
        text = self._summary(updated, done=True)
        if result.error:
            text += f"<br><b>Stopped:</b> {result.error}"
        self.info.setText(text)

    @Slot(str)
    def _on_failed(self, message: str) -> None:
        self._set_busy(False)
        self.info.setText(f"Merge failed: {message}")
        QMessageBox.critical(self, "Merge failed", message)

    @Slot()
    def confirm_and_execute(self) -> None:
        if self.preview is None:
            return
        planned = self.preview.counts().get("planned", 0)
        mode = self.disposition()
        amount = (
            self.preview.quarantined
            if mode is OthersDisposition.QUARANTINE
            else self.preview.reclaimable
        )
        answer = QMessageBox.question(
            self,
            "Merge duplicates?",
            f"Apply {planned:,} files ({human_size(amount)}) so removed copies are "
            f"{_VERB[mode]}? One healthy copy of each group is kept. "
            "Files are re-checked right before each one is changed.",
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
