"""Preview an AI folder plan, then move files through the journaled executor."""

from __future__ import annotations

import os
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import Any

from PySide6.QtCore import QSettings, Qt, QThread, Slot
from PySide6.QtWidgets import (
    QAbstractItemView,
    QDialog,
    QFileDialog,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QLineEdit,
    QMessageBox,
    QProgressBar,
    QPushButton,
    QStackedWidget,
    QTableWidget,
    QTableWidgetItem,
    QTabWidget,
    QVBoxLayout,
    QWidget,
)

from file_analyzer.core.actions.executor import ExecuteResult
from file_analyzer.core.organize.errors import redact
from file_analyzer.core.organize.gateway import missing_gateway_settings
from file_analyzer.core.organize.propose import OrganizePreview
from file_analyzer.core.platform.credentials import (
    AI_GATEWAY_TARGET,
    CredentialStore,
    open_credential_store,
)

from .settings_dialog import SettingsDialog
from .settings_store import UserSettings, load_settings
from .workers import OrganizeApplyWorker, OrganizeProposeWorker

_PREVIEW_LIMIT = 200


def _missing_message(missing: Sequence[str]) -> str:
    if len(missing) == 1:
        listed = missing[0]
    else:
        listed = ", ".join(missing[:-1]) + " and " + missing[-1]
    return (
        f"Organize needs {listed}. Add them on the AI tab in Settings. "
        "The API key is not stored with the other settings. "
        "No request is sent until the gateway URL, API key, and model are all set."
    )


def _relative(root: str, path: str) -> str:
    try:
        rel = os.path.relpath(path, root)
    except ValueError:
        return path
    if rel.startswith(".."):
        return path
    return rel.replace("\\", "/")


class OrganizeDialog(QDialog):
    """Ask for folder rules, show the preview, and apply MOVE operations."""

    def __init__(
        self,
        db_path: Path,
        log_dir: Path,
        parent: QWidget | None = None,
        *,
        default_folder: str = "",
        settings_store: QSettings | None = None,
        credentials: CredentialStore | None = None,
        urlopen: Callable[..., Any] | None = None,
    ) -> None:
        super().__init__(parent)
        self.setWindowTitle("Organize")
        self.resize(980, 680)
        self.db_path = db_path
        self.log_dir = log_dir
        self._settings_store = settings_store
        self._credentials = credentials if credentials is not None else open_credential_store()
        self._urlopen = urlopen
        self.executed = False
        self._preview: OrganizePreview | None = None
        self._folder = ""
        self._protected: tuple[str, ...] = ()
        self._allow_appdata = False
        self._prefs = load_settings(settings_store)
        self._key = ""
        self._thread: QThread | None = None
        self._propose: OrganizeProposeWorker | None = None
        self._apply: OrganizeApplyWorker | None = None

        self._stack = QStackedWidget()
        self._stack.addWidget(self._build_missing())
        self._stack.addWidget(self._build_ready(default_folder))
        layout = QVBoxLayout(self)
        layout.addWidget(self._stack)
        self._show_gate()

    def open_settings_button(self) -> QPushButton:
        return self.open_settings_btn

    def _build_missing(self) -> QWidget:
        page = QWidget()
        layout = QVBoxLayout(page)
        self.missing_label = QLabel()
        self.missing_label.setWordWrap(True)
        self.open_settings_btn = QPushButton("Open Settings")
        self.open_settings_btn.setObjectName("openSettingsButton")
        self.open_settings_btn.clicked.connect(self._open_settings)
        close = QPushButton("Close")
        close.clicked.connect(self.reject)
        buttons = QHBoxLayout()
        buttons.addStretch(1)
        buttons.addWidget(self.open_settings_btn)
        buttons.addWidget(close)
        layout.addWidget(self.missing_label)
        layout.addStretch(1)
        layout.addLayout(buttons)
        return page

    def _build_ready(self, default_folder: str) -> QWidget:
        page = QWidget()
        self.folder_edit = QLineEdit()
        self.folder_edit.setPlaceholderText("Folder to organize")
        if default_folder and os.path.isdir(default_folder):
            self.folder_edit.setText(os.path.normpath(default_folder))
        browse = QPushButton("Browse…")
        browse.clicked.connect(self._browse)
        self.preview_btn = QPushButton("Preview")
        self.preview_btn.clicked.connect(self._preview_clicked)
        self.apply_btn = QPushButton("Apply")
        self.apply_btn.setEnabled(False)
        self.apply_btn.clicked.connect(self._confirm_apply)
        close = QPushButton("Close")
        close.clicked.connect(self.reject)
        folder_row = QHBoxLayout()
        folder_row.addWidget(self.folder_edit, 1)
        folder_row.addWidget(browse)
        folder_row.addWidget(self.preview_btn)
        buttons = QHBoxLayout()
        buttons.addStretch(1)
        buttons.addWidget(self.apply_btn)
        buttons.addWidget(close)

        self.summary = QLabel("Choose a folder, then preview. Nothing is moved yet.")
        self.summary.setWordWrap(True)
        self.summary.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        self.rules_table = self._table(["Use", "Extensions", "Destination", "Why"])
        self.counts_table = self._table(["Folder", "Files"])
        self.moves_table = self._table(["From", "To"])
        self.collisions_table = self._table(["Destination", "Files left in place"])
        tabs = QTabWidget()
        tabs.addTab(self.rules_table, "Rules")
        tabs.addTab(self.counts_table, "Folders")
        tabs.addTab(self.moves_table, "Moves")
        tabs.addTab(self.collisions_table, "Collisions")
        self.progress = QProgressBar()
        self.progress.setRange(0, 1)
        self.progress.setValue(0)

        layout = QVBoxLayout(page)
        layout.addLayout(folder_row)
        layout.addWidget(self.summary)
        layout.addWidget(tabs, 1)
        layout.addWidget(self.progress)
        layout.addLayout(buttons)
        self.folder_edit.textChanged.connect(self._folder_changed)
        return page

    def _table(self, headers: list[str]) -> QTableWidget:
        table = QTableWidget(0, len(headers))
        table.setHorizontalHeaderLabels(headers)
        table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        table.horizontalHeader().setSectionResizeMode(QHeaderView.ResizeMode.Interactive)
        table.horizontalHeader().setStretchLastSection(True)
        return table

    def _show_gate(self) -> None:
        prefs = load_settings(self._settings_store)
        self._protected = prefs.protected_folders
        self._allow_appdata = prefs.allow_appdata
        key = self._load_key()
        missing = missing_gateway_settings(prefs.ai_gateway_url, key, prefs.ai_model)
        self._prefs = prefs
        self._key = key or ""
        if missing:
            self.missing_label.setText(_missing_message(missing))
            self._stack.setCurrentIndex(0)
            return
        self._stack.setCurrentIndex(1)

    def _load_key(self) -> str | None:
        try:
            return self._credentials.load(AI_GATEWAY_TARGET)
        except OSError:
            return None

    def _prefs_ready(self) -> UserSettings | None:
        prefs = load_settings(self._settings_store)
        key = self._load_key()
        if missing_gateway_settings(prefs.ai_gateway_url, key, prefs.ai_model):
            return None
        self._prefs = prefs
        self._key = key or ""
        self._protected = prefs.protected_folders
        self._allow_appdata = prefs.allow_appdata
        return prefs

    @Slot()
    def _open_settings(self) -> None:
        dialog = SettingsDialog(self, store=self._settings_store, credentials=self._credentials)
        dialog.exec()
        self._show_gate()

    @Slot()
    def _browse(self) -> None:
        current = self.folder_edit.text()
        folder = QFileDialog.getExistingDirectory(self, "Choose folder to organize", current)
        if folder:
            self.folder_edit.setText(os.path.normpath(folder))

    @Slot(str)
    def _folder_changed(self, _text: str) -> None:
        self._clear_preview()

    def _clear_preview(self) -> None:
        self._preview = None
        self._folder = ""
        self.apply_btn.setEnabled(False)
        tables = (self.rules_table, self.counts_table, self.moves_table, self.collisions_table)
        for table in tables:
            table.setRowCount(0)
        if self._stack.currentIndex() == 1 and not self.is_busy():
            self.summary.setText("Choose a folder, then preview. Nothing is moved yet.")

    @Slot()
    def _preview_clicked(self) -> None:
        if self.is_busy():
            return
        if self._prefs_ready() is None:
            self._show_gate()
            return
        folder = self.folder_edit.text().strip()
        if not folder or not os.path.isdir(folder):
            self.summary.setText("Choose an existing folder.")
            return
        self._set_busy(True)
        self.summary.setText("Reading the folder and asking the model…")
        self.progress.setRange(0, 0)
        self._thread = QThread(self)
        self._propose = OrganizeProposeWorker(
            folder,
            self._prefs.ai_gateway_url,
            self._key,
            self._prefs.ai_model,
            self._allow_appdata,
            self._protected,
            self._urlopen,
        )
        self._propose.moveToThread(self._thread)
        self._thread.started.connect(self._propose.run)
        self._propose.finished.connect(self._on_preview)
        self._propose.failed.connect(self._on_failed)
        self._propose.finished.connect(self._thread.quit)
        self._propose.failed.connect(self._thread.quit)
        self._thread.finished.connect(self._cleanup)
        self._thread.start()

    @Slot()
    def _confirm_apply(self) -> None:
        if self._preview is None or not self._preview.moves or self.is_busy():
            return
        count = len(self._preview.moves)
        answer = QMessageBox.question(
            self,
            "Organize files?",
            f"Move {count:,} files? History can undo this and put the files back.",
        )
        if answer != QMessageBox.StandardButton.Yes:
            return
        self._start_apply()

    def _start_apply(self) -> None:
        if self._preview is None:
            return
        warnings: list[str] = []
        if self._preview.collisions:
            warnings.append(f"{len(self._preview.collisions)} collisions were left in place")
        if self._preview.skipped_protected:
            warnings.append(f"{self._preview.skipped_protected} protected paths were left in place")
        self._set_busy(True)
        self.summary.setText("Moving files…")
        self.progress.setRange(0, max(1, len(self._preview.moves)))
        self.progress.setValue(0)
        self._thread = QThread(self)
        self._apply = OrganizeApplyWorker(
            self._preview.moves,
            self.db_path,
            self.log_dir,
            self._allow_appdata,
            self._protected,
            tuple(warnings),
        )
        self._apply.moveToThread(self._thread)
        self._thread.started.connect(self._apply.run)
        self._apply.progress.connect(self._on_progress)
        self._apply.finished.connect(self._on_applied)
        self._apply.failed.connect(self._on_failed)
        self._apply.finished.connect(self._thread.quit)
        self._apply.failed.connect(self._thread.quit)
        self._thread.finished.connect(self._cleanup)
        self._thread.start()

    def _set_busy(self, busy: bool) -> None:
        self.preview_btn.setEnabled(not busy)
        can_apply = self._preview is not None and bool(self._preview.moves)
        self.apply_btn.setEnabled(not busy and can_apply)
        self.folder_edit.setEnabled(not busy)

    def is_busy(self) -> bool:
        return self._thread is not None

    @Slot(object)
    def _on_preview(self, result: object) -> None:
        if not isinstance(result, OrganizePreview):
            self._set_busy(False)
            self.summary.setText("Preview finished without a result.")
            return
        self._preview = result
        self._folder = self.folder_edit.text().strip()
        self._fill(result)
        self.progress.setRange(0, 1)
        self.progress.setValue(1)
        self._set_busy(False)
        self.apply_btn.setEnabled(bool(result.moves))

    def _fill(self, preview: OrganizePreview) -> None:
        lines = [preview.summary.strip() or "No summary."]
        if preview.omitted_folders:
            lines.append(
                f"{preview.omitted_folders} immediate folders were left out of the prompt."
            )
        lines.append(
            f"{len(preview.moves):,} files would move into "
            f"{len(preview.counts):,} folders. "
            f"{len(preview.collisions):,} collisions skipped. "
            f"{preview.skipped_in_place:,} already in place. "
            f"{preview.skipped_protected:,} protected paths skipped."
        )
        lines.append("Nothing has been moved.")
        self.summary.setText("\n".join(lines))
        self._fill_rules(preview)
        self._fill_counts(preview)
        self._fill_moves(preview)
        self._fill_collisions(preview)

    def _fill_rules(self, preview: OrganizePreview) -> None:
        self.rules_table.setRowCount(len(preview.rules) + len(preview.rejected))
        for row, rule in enumerate(preview.rules):
            values = ["Apply", ", ".join(rule.extensions), rule.destination, rule.reason]
            self._row(self.rules_table, row, values)
        offset = len(preview.rules)
        for index, rejected in enumerate(preview.rejected):
            values = ["Ignored", "", rejected.destination, rejected.detail]
            self._row(self.rules_table, offset + index, values)

    def _fill_counts(self, preview: OrganizePreview) -> None:
        self.counts_table.setRowCount(len(preview.counts))
        for row, (folder, count) in enumerate(preview.counts):
            self._row(self.counts_table, row, [folder, str(count)])

    def _fill_moves(self, preview: OrganizePreview) -> None:
        shown = preview.moves[:_PREVIEW_LIMIT]
        extra = len(preview.moves) - len(shown)
        self.moves_table.setRowCount(len(shown) + (1 if extra else 0))
        root = self._folder
        for row, move in enumerate(shown):
            self._row(
                self.moves_table,
                row,
                [_relative(root, move.src), _relative(root, move.dst)],
            )
        if extra:
            self._row(
                self.moves_table,
                len(shown),
                [f"{extra:,} more moves are not listed", ""],
            )

    def _fill_collisions(self, preview: OrganizePreview) -> None:
        shown = preview.collisions[:_PREVIEW_LIMIT]
        self.collisions_table.setRowCount(len(shown))
        root = self._folder
        for row, collision in enumerate(shown):
            sources = ", ".join(_relative(root, path) for path in collision.sources)
            self._row(
                self.collisions_table,
                row,
                [_relative(root, collision.destination), sources],
            )

    def _row(self, table: QTableWidget, row: int, values: list[str]) -> None:
        for col, value in enumerate(values):
            item = QTableWidgetItem(value)
            item.setToolTip(value)
            table.setItem(row, col, item)

    @Slot(int, int, str)
    def _on_progress(self, done: int, total: int, _path: str) -> None:
        self.progress.setRange(0, max(1, total))
        self.progress.setValue(done)

    @Slot(object)
    def _on_applied(self, result: object) -> None:
        self.progress.setRange(0, 1)
        self.progress.setValue(1)
        if not isinstance(result, ExecuteResult):
            self._set_busy(False)
            self.summary.setText("Move finished without a result.")
            return
        self.executed = result.completed > 0
        text = (
            f"Moved {result.completed:,} files ({result.status}). "
            "History can undo this plan."
        )
        if result.error:
            text += f"\nStopped: {redact(result.error, self._key)}"
        self.summary.setText(text)
        self._set_busy(False)
        self.apply_btn.setEnabled(False)

    @Slot(str)
    def _on_failed(self, message: str) -> None:
        cleaned = redact(message, self._key)
        self.progress.setRange(0, 1)
        self.progress.setValue(0)
        self._set_busy(False)
        self.summary.setText(cleaned)
        QMessageBox.critical(self, "Organize", cleaned)

    def _cleanup(self) -> None:
        if self._propose is not None:
            self._propose.deleteLater()
        if self._apply is not None:
            self._apply.deleteLater()
        if self._thread is not None:
            self._thread.deleteLater()
        self._propose = None
        self._apply = None
        self._thread = None

    def reject(self) -> None:  # noqa: N802
        if self._thread is not None:
            self._thread.quit()
            self._thread.wait(70000)
        super().reject()
