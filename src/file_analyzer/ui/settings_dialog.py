"""Rules and settings: exclusions, protected folders, keeper rules, I/O, theme."""

from __future__ import annotations

from collections.abc import Callable

from PySide6.QtCore import QSettings, Qt
from PySide6.QtWidgets import (
    QAbstractItemView,
    QApplication,
    QCheckBox,
    QComboBox,
    QDialog,
    QFormLayout,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QListWidget,
    QListWidgetItem,
    QPushButton,
    QSpinBox,
    QTabWidget,
    QVBoxLayout,
    QWidget,
)

from file_analyzer.core.actions.paths import BUILTIN_PROTECTED
from file_analyzer.core.decide.rules import KeeperRule, RuleKind

from .settings_store import UserSettings, load_settings, save_settings
from .theme import apply_theme

_RULE_LABELS = (
    (RuleKind.PREFER_FOLDER, "Prefer folder"),
    (RuleKind.NEVER_REMOVE, "Never remove from folder"),
    (RuleKind.PREFER_SHORTEST, "Prefer shortest path"),
    (RuleKind.PREFER_OLDEST, "Prefer oldest"),
    (RuleKind.PREFER_NEWEST, "Prefer newest"),
)
_NEEDS_PATTERN = frozenset({RuleKind.PREFER_FOLDER, RuleKind.NEVER_REMOVE})


def _rule_text(rule: KeeperRule) -> str:
    label = dict(_RULE_LABELS).get(rule.kind, rule.kind.value)
    if rule.kind in _NEEDS_PATTERN:
        return f"{label}: {rule.pattern}"
    return label


class SettingsDialog(QDialog):
    def __init__(
        self,
        parent: QWidget | None = None,
        store: QSettings | None = None,
    ) -> None:
        super().__init__(parent)
        self.setWindowTitle("Settings")
        self.resize(720, 560)
        self._store = store
        self._prefs = load_settings(store)
        self._saved_theme = self._prefs.theme

        self.exclusions = QListWidget()
        self.exclusion_edit = QLineEdit()
        self.exclusion_edit.setPlaceholderText("Folder name, path prefix, or glob")
        self.protected = QListWidget()
        self.protected_edit = QLineEdit()
        self.protected_edit.setPlaceholderText(r"Extra folder prefix, for example D:\Archive")
        self.allow_appdata = QCheckBox("Allow changes under AppData")
        self.rules = QListWidget()
        self.rules.setDragDropMode(QAbstractItemView.DragDropMode.InternalMove)
        self.rules.setDefaultDropAction(Qt.DropAction.MoveAction)
        self.rule_kind = QComboBox()
        for kind, label in _RULE_LABELS:
            self.rule_kind.addItem(label, kind.value)
        self.rule_pattern = QLineEdit()
        self.rule_pattern.setPlaceholderText(r"Folder prefix or glob, for example D:\Photos")
        self.background = QCheckBox("Background priority (one file at a time)")
        self.workers = QSpinBox()
        self.workers.setRange(0, 32)
        self.workers.setSpecialValueText("Auto")
        self.theme = QComboBox()
        self.theme.addItem("System", "system")
        self.theme.addItem("Light", "light")
        self.theme.addItem("Dark", "dark")

        builtin = QLabel("\n".join(BUILTIN_PROTECTED))
        builtin.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        builtin_box = QVBoxLayout()
        builtin_box.addWidget(QLabel("Always protected (built in):"))
        builtin_box.addWidget(builtin)

        tabs = QTabWidget()
        tabs.addTab(
            self._list_page(self.exclusions, self.exclusion_edit, "Add exclusion"),
            "Exclusions",
        )
        protected_page = QWidget()
        protected_layout = QVBoxLayout(protected_page)
        protected_layout.addLayout(builtin_box)
        protected_layout.addWidget(self.allow_appdata)
        protected_layout.addWidget(QLabel("Extra protected folders:"))
        protected_layout.addWidget(self.protected, 1)
        protected_layout.addLayout(
            self._add_row(self.protected_edit, "Add folder", self._add_protected)
        )
        tabs.addTab(protected_page, "Protected folders")
        tabs.addTab(self._rules_page(), "Keeper rules")
        tabs.addTab(self._io_page(), "I/O and theme")

        self.save_btn = QPushButton("Save")
        self.cancel_btn = QPushButton("Cancel")
        buttons = QHBoxLayout()
        buttons.addStretch(1)
        buttons.addWidget(self.save_btn)
        buttons.addWidget(self.cancel_btn)
        layout = QVBoxLayout(self)
        layout.addWidget(
            QLabel(
                "Exclusions apply on the next scan. Protected folders are passed to merge "
                "and are never modified. An empty keeper-rule list keeps the default choice."
            )
        )
        layout.addWidget(tabs, 1)
        layout.addLayout(buttons)

        self.save_btn.clicked.connect(self._save)
        self.cancel_btn.clicked.connect(self.reject)
        self.rule_kind.currentIndexChanged.connect(self._sync_pattern)
        self.background.toggled.connect(self.workers.setDisabled)
        self.theme.currentIndexChanged.connect(self._preview_theme)
        self._load(self._prefs)
        self._sync_pattern()

    def reject(self) -> None:  # noqa: N802 (Qt override)
        self._apply_theme(self._saved_theme)
        super().reject()

    def _list_page(self, widget: QListWidget, edit: QLineEdit, button: str) -> QWidget:
        page = QWidget()
        layout = QVBoxLayout(page)
        note = QLabel(
            "One pattern per entry. Names such as $RECYCLE.BIN match a folder anywhere. "
            "A path or glob matches that location."
        )
        note.setWordWrap(True)
        layout.addWidget(note)
        layout.addWidget(widget, 1)
        layout.addLayout(self._add_row(edit, button, lambda: self._add_text(widget, edit)))
        return page

    def _rules_page(self) -> QWidget:
        page = QWidget()
        layout = QVBoxLayout(page)
        note = QLabel(
            "Higher rules win. Drag a row, or use the buttons. "
            "With no rules, the app still prefers a shorter path and an older file."
        )
        note.setWordWrap(True)
        layout.addWidget(note)
        layout.addWidget(self.rules, 1)
        form = QHBoxLayout()
        form.addWidget(self.rule_kind)
        form.addWidget(self.rule_pattern, 1)
        add = QPushButton("Add rule")
        add.clicked.connect(self._add_rule)
        form.addWidget(add)
        layout.addLayout(form)
        row = QHBoxLayout()
        up = QPushButton("Move up")
        down = QPushButton("Move down")
        remove = QPushButton("Remove")
        up.clicked.connect(lambda: self._move_rule(-1))
        down.clicked.connect(lambda: self._move_rule(1))
        remove.clicked.connect(self._remove_rule)
        row.addWidget(up)
        row.addWidget(down)
        row.addWidget(remove)
        row.addStretch(1)
        layout.addLayout(row)
        return page

    def _io_page(self) -> QWidget:
        page = QWidget()
        form = QFormLayout(page)
        form.addRow(self.background)
        form.addRow("Hashing threads", self.workers)
        form.addRow("Theme", self.theme)
        return page

    def _add_row(self, edit: QLineEdit, label: str, slot: Callable[[], None]) -> QHBoxLayout:
        row = QHBoxLayout()
        row.addWidget(edit, 1)
        button = QPushButton(label)
        button.clicked.connect(slot)
        edit.returnPressed.connect(slot)
        row.addWidget(button)
        remove = QPushButton("Remove")
        remove.clicked.connect(lambda: self._remove_current(edit))
        row.addWidget(remove)
        return row

    def _remove_current(self, edit: QLineEdit) -> None:
        widget = self.exclusions if edit is self.exclusion_edit else self.protected
        row = widget.currentRow()
        if row >= 0:
            widget.takeItem(row)

    def _add_text(self, widget: QListWidget, edit: QLineEdit) -> None:
        text = edit.text().strip()
        if not text:
            return
        widget.addItem(text)
        edit.clear()

    def _add_protected(self) -> None:
        self._add_text(self.protected, self.protected_edit)

    def _load(self, prefs: UserSettings) -> None:
        self.exclusions.clear()
        for pattern in prefs.exclusions:
            self.exclusions.addItem(pattern)
        self.protected.clear()
        self.protected.addItems(prefs.protected_folders)
        self.allow_appdata.setChecked(prefs.allow_appdata)
        self.rules.clear()
        for rule in prefs.keeper_rules:
            self._append_rule(rule)
        self.background.setChecked(prefs.background)
        self.workers.setValue(prefs.max_workers)
        self.workers.setEnabled(not prefs.background)
        index = self.theme.findData(prefs.theme)
        self.theme.setCurrentIndex(index if index >= 0 else 0)

    def _append_rule(self, rule: KeeperRule) -> None:
        item = QListWidgetItem(_rule_text(rule))
        item.setData(Qt.ItemDataRole.UserRole, (rule.kind.value, rule.pattern))
        self.rules.addItem(item)

    def _sync_pattern(self) -> None:
        kind = self._selected_kind()
        self.rule_pattern.setEnabled(kind in _NEEDS_PATTERN)

    def _selected_kind(self) -> RuleKind:
        value = self.rule_kind.currentData()
        if isinstance(value, str):
            try:
                return RuleKind(value)
            except ValueError:
                return RuleKind.PREFER_FOLDER
        return RuleKind.PREFER_FOLDER

    def _add_rule(self) -> None:
        kind = self._selected_kind()
        pattern = self.rule_pattern.text().strip()
        if kind in _NEEDS_PATTERN and not pattern:
            self.rule_pattern.setFocus()
            return
        if kind not in _NEEDS_PATTERN:
            pattern = ""
            for row in range(self.rules.count()):
                item = self.rules.item(row)
                stored = item.data(Qt.ItemDataRole.UserRole) if item is not None else None
                if isinstance(stored, tuple) and stored and stored[0] == kind.value:
                    return
        self._append_rule(KeeperRule(kind, pattern))
        self.rule_pattern.clear()

    def _move_rule(self, delta: int) -> None:
        row = self.rules.currentRow()
        target = row + delta
        if row < 0 or target < 0 or target >= self.rules.count():
            return
        item = self.rules.takeItem(row)
        if item is None:
            return
        self.rules.insertItem(target, item)
        self.rules.setCurrentRow(target)

    def _remove_rule(self) -> None:
        row = self.rules.currentRow()
        if row >= 0:
            self.rules.takeItem(row)

    def _collected_rules(self) -> tuple[KeeperRule, ...]:
        collected: list[KeeperRule] = []
        for row in range(self.rules.count()):
            item = self.rules.item(row)
            if item is None:
                continue
            stored = item.data(Qt.ItemDataRole.UserRole)
            if not isinstance(stored, (tuple, list)) or len(stored) != 2:
                continue
            kind_text, pattern = stored
            if not isinstance(kind_text, str) or not isinstance(pattern, str):
                continue
            try:
                kind = RuleKind(kind_text)
            except ValueError:
                continue
            collected.append(KeeperRule(kind, pattern))
        return tuple(collected)

    def _preview_theme(self) -> None:
        value = self.theme.currentData()
        if isinstance(value, str):
            self._apply_theme(value)

    def _apply_theme(self, mode: str) -> None:
        app = QApplication.instance()
        if isinstance(app, QApplication):
            apply_theme(app, mode)

    def _save(self) -> None:
        theme = self.theme.currentData()
        prefs = UserSettings(
            exclusions=self._texts(self.exclusions),
            protected_folders=self._texts(self.protected),
            allow_appdata=self.allow_appdata.isChecked(),
            keeper_rules=self._collected_rules(),
            max_workers=self.workers.value(),
            background=self.background.isChecked(),
            theme=theme if isinstance(theme, str) else "system",
        )
        save_settings(prefs, self._store)
        self._saved_theme = prefs.theme
        self._apply_theme(prefs.theme)
        self.accept()

    def _texts(self, widget: QListWidget) -> tuple[str, ...]:
        values: list[str] = []
        for row in range(widget.count()):
            item = widget.item(row)
            if item is None:
                continue
            text = item.text().strip()
            if text:
                values.append(text)
        return tuple(values)
