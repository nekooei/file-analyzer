from __future__ import annotations

import os
import sys
from pathlib import Path

from PySide6.QtCore import QModelIndex, QPoint, Qt, QThread, QUrl, Slot
from PySide6.QtGui import (
    QAction,
    QCloseEvent,
    QDesktopServices,
    QGuiApplication,
    QStandardItem,
    QStandardItemModel,
)
from PySide6.QtWidgets import (
    QAbstractItemView,
    QCheckBox,
    QFileDialog,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QLineEdit,
    QMainWindow,
    QMenu,
    QMessageBox,
    QProgressBar,
    QPushButton,
    QTreeView,
    QVBoxLayout,
    QWidget,
)

from .. import __version__
from ..core.engine import Progress, ScanOptions, Stage
from ..core.models import DuplicateGroup, GroupKind, GroupState, Role, ScanResult, Status
from ..core.store.catalog import Catalog, default_data_dir
from ..core.validate.base import Mode
from .format import STATE_LABELS, STATUS_COLORS, STATUS_LABELS, human_size
from .history_dialog import HistoryDialog
from .merge_dialog import MergeDialog
from .workers import ScanWorker

COLUMNS = ["File", "Size", "Status", "Action", "Details"]
PATH_ROLE = Qt.ItemDataRole.UserRole + 1
SORT_ROLE = Qt.ItemDataRole.UserRole + 2


class MainWindow(QMainWindow):
    def __init__(self, data_dir: Path | None = None) -> None:
        super().__init__()
        self.setWindowTitle(f"File Analyzer {__version__}")
        self.resize(1200, 720)
        self.data_dir = data_dir or default_data_dir()
        self.result: ScanResult | None = None
        self._thread: QThread | None = None
        self._worker: ScanWorker | None = None

        self.path_edit = QLineEdit()
        self.path_edit.setPlaceholderText("Choose a folder or drive to scan…")
        self.browse_btn = QPushButton("Browse…")
        self.scan_btn = QPushButton("Scan")
        self.deep_check = QCheckBox("Deep check")
        self.deep_check.setToolTip(
            "Fully decode media and verify FLAC checksums. Leave off for a quicker scan."
        )
        self.cancel_btn = QPushButton("Cancel")
        self.cancel_btn.setEnabled(False)
        self.merge_btn = QPushButton("Merge duplicates…")
        self.merge_btn.setEnabled(False)

        self.progress_bar = QProgressBar()
        self.progress_bar.setTextVisible(True)
        self.stage_label = QLabel("Ready")
        self.stage_label.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        self.summary_label = QLabel("")

        self.model = QStandardItemModel(0, len(COLUMNS))
        self.model.setHorizontalHeaderLabels(COLUMNS)
        self.model.setSortRole(SORT_ROLE)
        self.tree = QTreeView()
        self.tree.setModel(self.model)
        self.tree.setSortingEnabled(True)
        self.tree.setUniformRowHeights(True)
        self.tree.setAlternatingRowColors(True)
        self.tree.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self.tree.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        header = self.tree.header()
        header.setSectionResizeMode(0, QHeaderView.ResizeMode.Interactive)
        header.resizeSection(0, 520)
        header.setStretchLastSection(True)

        top = QHBoxLayout()
        top.addWidget(self.path_edit, 1)
        top.addWidget(self.browse_btn)
        top.addWidget(self.deep_check)
        top.addWidget(self.scan_btn)
        top.addWidget(self.cancel_btn)
        bottom = QHBoxLayout()
        bottom.addWidget(self.summary_label, 1)
        bottom.addWidget(self.merge_btn)
        layout = QVBoxLayout()
        layout.addLayout(top)
        layout.addWidget(self.progress_bar)
        layout.addWidget(self.stage_label)
        layout.addWidget(self.tree, 1)
        layout.addLayout(bottom)
        central = QWidget()
        central.setLayout(layout)
        self.setCentralWidget(central)

        self.browse_btn.clicked.connect(self.choose_folder)
        self.scan_btn.clicked.connect(self.start_scan)
        self.cancel_btn.clicked.connect(self.cancel_scan)
        self.merge_btn.clicked.connect(self.open_merge)
        self.path_edit.returnPressed.connect(self.start_scan)
        self.tree.customContextMenuRequested.connect(self._context_menu)
        self.tree.doubleClicked.connect(self._open_location)
        self.history_action = QAction("History…", self)
        self.history_action.triggered.connect(self.open_history)
        self.menuBar().addAction(self.history_action)
        self._recover_journal()

    # -- scanning --------------------------------------------------------------

    @Slot()
    def choose_folder(self) -> None:
        folder = QFileDialog.getExistingDirectory(
            self, "Choose folder or drive", self.path_edit.text()
        )
        if folder:
            self.path_edit.setText(os.path.normpath(folder))

    @Slot()
    def start_scan(self) -> None:
        root = self.path_edit.text().strip()
        if not root or not os.path.isdir(root):
            QMessageBox.warning(self, "File Analyzer", "Choose an existing folder to scan.")
            return
        if self._thread is not None:
            return
        self.model.removeRows(0, self.model.rowCount())
        self.result = None
        self.merge_btn.setEnabled(False)
        self.summary_label.setText("")
        self._set_busy(True)

        self._thread = QThread(self)
        options = ScanOptions(
            mode=Mode.DEEP if self.deep_check.isChecked() else Mode.QUICK
        )
        self._worker = ScanWorker(root, self.data_dir / "catalog.db", options)
        self._worker.moveToThread(self._thread)
        self._thread.started.connect(self._worker.run)
        self._worker.progress.connect(self._on_progress)
        self._worker.finished.connect(self._on_finished)
        self._worker.cancelled.connect(self._on_cancelled)
        self._worker.failed.connect(self._on_failed)
        for sig in (self._worker.finished, self._worker.cancelled, self._worker.failed):
            sig.connect(self._thread.quit)
        self._thread.finished.connect(self._cleanup_thread)
        self._thread.start()

    @Slot()
    def cancel_scan(self) -> None:
        if self._worker is not None:
            self._worker.cancel()
            self.cancel_btn.setEnabled(False)
            self.stage_label.setText("Cancelling…")

    def is_scanning(self) -> bool:
        return self._thread is not None

    def _set_busy(self, busy: bool) -> None:
        self.scan_btn.setEnabled(not busy)
        self.browse_btn.setEnabled(not busy)
        self.deep_check.setEnabled(not busy)
        self.path_edit.setEnabled(not busy)
        self.cancel_btn.setEnabled(busy)
        if busy:
            self.progress_bar.setRange(0, 0)
            self.stage_label.setText(Stage.ENUMERATE)

    @Slot(object)
    def _on_progress(self, p: Progress) -> None:
        if p.total:
            self.progress_bar.setRange(0, p.total)
            self.progress_bar.setValue(p.done)
            text = f"{p.stage}: {p.done:,} / {p.total:,}"
        else:
            self.progress_bar.setRange(0, 0)
            text = f"{p.stage}: {p.done:,} files found"
        if p.detail:
            text += f"  —  {p.detail}"
        self.stage_label.setText(text)

    @Slot(object)
    def _on_finished(self, result: ScanResult) -> None:
        self.result = result
        self.progress_bar.setRange(0, 1)
        self.progress_bar.setValue(1)
        s = result.stats
        self.stage_label.setText(
            f"Scanned {s.files_seen:,} files ({human_size(s.bytes_seen)}) "
            f"in {s.dirs_seen:,} folders. Hashed {s.hashed_full:,}, "
            f"validated {s.validated:,}, cache hits {s.cache_hits:,}, "
            f"errors {len(result.errors):,}."
        )
        self.populate(result)

    @Slot()
    def _on_cancelled(self) -> None:
        self.progress_bar.setRange(0, 1)
        self.progress_bar.setValue(0)
        self.stage_label.setText("Scan cancelled.")

    @Slot(str)
    def _on_failed(self, message: str) -> None:
        self.progress_bar.setRange(0, 1)
        self.progress_bar.setValue(0)
        self.stage_label.setText(f"Scan failed: {message}")
        QMessageBox.critical(self, "Scan failed", message)

    @Slot()
    def _cleanup_thread(self) -> None:
        if self._worker is not None:
            self._worker.deleteLater()
        if self._thread is not None:
            self._thread.deleteLater()
        self._worker = None
        self._thread = None
        self._set_busy(False)

    # -- results ---------------------------------------------------------------

    def populate(self, result: ScanResult) -> None:
        self.tree.setSortingEnabled(False)
        self.tree.setUpdatesEnabled(False)
        self.model.removeRows(0, self.model.rowCount())
        root = self.model.invisibleRootItem()
        for group in result.groups:
            root.appendRow(self._group_row(group))
        self.tree.setUpdatesEnabled(True)
        self.tree.setSortingEnabled(True)
        self.tree.sortByColumn(1, Qt.SortOrder.DescendingOrder)

        ready = [g for g in result.groups if g.state is GroupState.READY]
        reclaim = sum(g.reclaimable for g in ready)
        corrupt = sum(1 for g in result.groups for m in g.members if m.status is Status.CORRUPT)
        review = sum(1 for g in result.groups if g.state is not GroupState.READY)
        self.summary_label.setText(
            f"{len(result.groups):,} duplicate groups · {human_size(reclaim)} reclaimable · "
            f"{corrupt:,} corrupt copies · {review:,} need review · "
            f"{len(result.zero_length):,} empty files (not merged)"
        )
        self.merge_btn.setEnabled(bool(ready) and reclaim > 0)

    def _group_row(self, g: DuplicateGroup) -> list[QStandardItem]:
        kind = "Identical copies" if g.kind is GroupKind.EXACT else "Damaged / partial copies"
        keeper = g.keeper or g.members[0]
        title = f"{os.path.basename(keeper.entry.path)} — {kind} ({len(g.members)} files)"
        worst = min((m.status for m in g.members), key=lambda s: s.rank)
        items = [
            _item(title, sort=title.lower()),
            _item(f"{human_size(g.reclaimable)} reclaimable", sort=g.reclaimable),
            _item(
                STATUS_LABELS[worst] if worst.rank < Status.UNSUPPORTED.rank else "",
                sort=worst.rank,
            ),
            _item(STATE_LABELS[g.state], sort=g.state.value),
            _item(g.note),
        ]
        font = items[0].font()
        font.setBold(True)
        items[0].setFont(font)
        if worst.rank < Status.UNSUPPORTED.rank:
            items[2].setForeground(STATUS_COLORS[worst])
        if g.state is not GroupState.READY:
            items[3].setForeground(STATUS_COLORS[Status.SUSPECT])
        for m in g.members:
            action = {Role.KEEP: "Keep", Role.REMOVE: "Recycle", Role.UNDECIDED: "—"}[m.role]
            detail = m.validation.detail if m.validation else ""
            if m.reason and m.reason not in detail:
                detail = f"{m.reason}. {detail}" if detail else m.reason
            child = [
                _item(m.entry.path, sort=m.entry.path.lower(), path=m.entry.path),
                _item(human_size(m.entry.size), sort=m.entry.size),
                _item(STATUS_LABELS[m.status], sort=m.status.rank),
                _item(action, sort=m.role.value),
                _item(detail),
            ]
            child[2].setForeground(STATUS_COLORS[m.status])
            if m.role is Role.KEEP:
                f = child[3].font()
                f.setBold(True)
                child[3].setFont(f)
            items[0].appendRow(child)
        return items

    # -- merge -----------------------------------------------------------------

    def _quarantine_root(self) -> str | None:
        if sys.platform == "win32":
            return None
        root = self.data_dir / "quarantine"
        root.mkdir(parents=True, exist_ok=True)
        return str(root)

    def _recover_journal(self) -> None:
        try:
            with Catalog(self.data_dir / "catalog.db") as catalog:
                catalog.recover_actions()
        except OSError:
            return

    @Slot()
    def open_history(self) -> None:
        dialog = HistoryDialog(self.data_dir / "catalog.db", self.data_dir / "logs", self)
        dialog.exec()
        if dialog.undone and self.result is not None and not self.is_scanning():
            self.start_scan()

    @Slot()
    def open_merge(self) -> None:
        if self.result is None or self.is_scanning():
            return
        dialog = MergeDialog(
            self.result.groups,
            self.data_dir / "logs",
            self.data_dir / "catalog.db",
            self,
            quarantine_root=self._quarantine_root(),
        )
        dialog.exec()
        if dialog.executed:
            # Cached hashes make the rescan cheap; it refreshes the view from disk.
            self.start_scan()

    # -- context menu ----------------------------------------------------------

    def _path_at(self, index: QModelIndex) -> str | None:
        if not index.isValid():
            return None
        item = self.model.itemFromIndex(index.siblingAtColumn(0))
        if item is None:
            return None
        value = item.data(PATH_ROLE)
        return value if isinstance(value, str) else None

    @Slot(QPoint)
    def _context_menu(self, pos: QPoint) -> None:
        path = self._path_at(self.tree.indexAt(pos))
        if not path:
            return
        menu = QMenu(self)
        open_action = QAction("Open containing folder", menu)
        open_action.triggered.connect(lambda: _reveal(path))
        copy_action = QAction("Copy path", menu)
        copy_action.triggered.connect(lambda: QGuiApplication.clipboard().setText(path))
        menu.addAction(open_action)
        menu.addAction(copy_action)
        menu.exec(self.tree.viewport().mapToGlobal(pos))

    @Slot(QModelIndex)
    def _open_location(self, index: QModelIndex) -> None:
        path = self._path_at(index)
        if path:
            _reveal(path)

    def closeEvent(self, event: QCloseEvent) -> None:  # noqa: N802 (Qt override)
        if self._worker is not None and self._thread is not None:
            self._worker.cancel()
            self._thread.quit()
            self._thread.wait(5000)
        super().closeEvent(event)


def _item(text: str, sort: object = None, path: str | None = None) -> QStandardItem:
    it = QStandardItem(text)
    it.setData(sort if sort is not None else text, SORT_ROLE)
    if path is not None:
        it.setData(path, PATH_ROLE)
        it.setToolTip(path)
    elif text:
        it.setToolTip(text)
    return it


def _reveal(path: str) -> None:
    if os.name == "nt" and os.path.exists(path):
        import subprocess

        subprocess.Popen(["explorer", "/select,", os.path.normpath(path)])
    else:
        QDesktopServices.openUrl(QUrl.fromLocalFile(os.path.dirname(path)))
