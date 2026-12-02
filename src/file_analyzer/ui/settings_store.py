"""QSettings persistence for exclusions, protected folders, keeper rules, and I/O."""

from __future__ import annotations

import json
from dataclasses import dataclass

from PySide6.QtCore import QSettings
from PySide6.QtWidgets import QApplication

from file_analyzer.core.decide.rules import (
    KeeperRule,
    KeeperRules,
    rules_from_json,
    rules_from_list,
    rules_to_json,
)
from file_analyzer.core.engine import worker_count
from file_analyzer.core.scanner.walk import (
    DEFAULT_EXCLUDES,
    WalkOptions,
    walk_options_from_patterns,
)

_THEMES = frozenset({"system", "light", "dark"})


def ensure_app_identity() -> None:
    app = QApplication.instance()
    if not isinstance(app, QApplication):
        return
    if not app.organizationName():
        app.setOrganizationName("FileAnalyzer")
    if not app.applicationName():
        app.setApplicationName("File Analyzer")


def open_settings(explicit: QSettings | None = None) -> QSettings:
    if explicit is not None:
        return explicit
    ensure_app_identity()
    return QSettings()


@dataclass(slots=True)
class UserSettings:
    exclusions: tuple[str, ...] = DEFAULT_EXCLUDES
    protected_folders: tuple[str, ...] = ()
    allow_appdata: bool = False
    keeper_rules: tuple[KeeperRule, ...] = ()
    max_workers: int = 0
    background: bool = False
    theme: str = "system"
    ai_gateway_url: str = ""
    ai_model: str = ""

    def walk(self) -> WalkOptions:
        return walk_options_from_patterns(self.exclusions)

    def rules(self) -> KeeperRules:
        return rules_from_list(self.keeper_rules)

    def workers(self) -> int:
        return worker_count(self.max_workers, background=self.background)


def load_settings(store: QSettings | None = None) -> UserSettings:
    settings = open_settings(store)
    theme = _text(settings, "theme", "system")
    if theme not in _THEMES:
        theme = "system"
    return UserSettings(
        exclusions=_strings(settings, "exclusions", DEFAULT_EXCLUDES),
        protected_folders=_strings(settings, "protected_folders", ()),
        allow_appdata=_bool(settings, "allow_appdata"),
        keeper_rules=rules_from_json(_text(settings, "keeper_rules", "[]")),
        max_workers=_int(settings, "max_workers"),
        background=_bool(settings, "background"),
        theme=theme,
        ai_gateway_url=_text(settings, "ai_gateway_url", "").strip(),
        ai_model=_text(settings, "ai_model", "").strip(),
    )


def save_settings(prefs: UserSettings, store: QSettings | None = None) -> None:
    settings = open_settings(store)
    settings.setValue("exclusions", json.dumps(list(prefs.exclusions)))
    settings.setValue("protected_folders", json.dumps(list(prefs.protected_folders)))
    settings.setValue("allow_appdata", prefs.allow_appdata)
    settings.setValue("keeper_rules", rules_to_json(prefs.keeper_rules))
    settings.setValue("max_workers", prefs.max_workers)
    settings.setValue("background", prefs.background)
    settings.setValue("theme", prefs.theme if prefs.theme in _THEMES else "system")
    settings.setValue("ai_gateway_url", prefs.ai_gateway_url.strip())
    settings.setValue("ai_model", prefs.ai_model.strip())
    settings.sync()


def _text(settings: QSettings, key: str, default: str) -> str:
    if not settings.contains(key):
        return default
    value = settings.value(key)
    return value if isinstance(value, str) else default


def _strings(settings: QSettings, key: str, default: tuple[str, ...]) -> tuple[str, ...]:
    if not settings.contains(key):
        return default
    value = settings.value(key)
    if not isinstance(value, str):
        return default
    try:
        data = json.loads(value)
    except json.JSONDecodeError:
        return default
    if not isinstance(data, list):
        return default
    return tuple(item.strip() for item in data if isinstance(item, str) and item.strip())


def _bool(settings: QSettings, key: str) -> bool:
    if not settings.contains(key):
        return False
    value = settings.value(key)
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        return value.lower() in {"1", "true", "yes"}
    return bool(value)


def _int(settings: QSettings, key: str) -> int:
    if not settings.contains(key):
        return 0
    value = settings.value(key)
    if isinstance(value, bool):
        return int(value)
    if isinstance(value, int):
        return max(0, value)
    if isinstance(value, str):
        try:
            return max(0, int(value))
        except ValueError:
            return 0
    return 0
