"""Organize dialog stays offline until a gateway is configured."""

from __future__ import annotations

from pathlib import Path

import pytest
from PySide6.QtCore import QSettings
from PySide6.QtWidgets import QLineEdit

pytest.importorskip("PySide6.QtWidgets")

from file_analyzer.core.platform.credentials import (  # noqa: E402
    AI_GATEWAY_TARGET,
    MemoryCredentialStore,
)
from file_analyzer.ui.main_window import MainWindow  # noqa: E402
from file_analyzer.ui.organize_dialog import OrganizeDialog  # noqa: E402
from file_analyzer.ui.settings_dialog import SettingsDialog  # noqa: E402
from file_analyzer.ui.settings_store import load_settings  # noqa: E402


def test_organize_empty_settings_does_not_request(qtbot, tmp_path: Path) -> None:
    calls: list[object] = []

    def transport(*args: object, **kwargs: object) -> object:
        calls.append(args)
        raise AssertionError("request started")

    store = QSettings(str(tmp_path / "empty.ini"), QSettings.Format.IniFormat)
    window = MainWindow(data_dir=tmp_path / "data")
    qtbot.addWidget(window)
    assert window.organize_action.text() == "Organize…"
    dialog = OrganizeDialog(
        window.data_dir / "catalog.db",
        window.data_dir / "logs",
        window,
        settings_store=store,
        credentials=MemoryCredentialStore(),
        urlopen=transport,
    )
    qtbot.addWidget(dialog)
    dialog.show()
    qtbot.waitUntil(lambda: dialog.open_settings_btn.isVisible())
    assert dialog.open_settings_btn.text() == "Open Settings"
    dialog.preview_btn.click()
    assert calls == []


def test_ai_settings_round_trip_keeps_key_out_of_qsettings(qtbot, tmp_path: Path) -> None:
    ini = tmp_path / "app.ini"
    store = QSettings(str(ini), QSettings.Format.IniFormat)
    creds = MemoryCredentialStore()
    dialog = SettingsDialog(store=store, credentials=creds)
    qtbot.addWidget(dialog)
    assert dialog.gateway_url.placeholderText() == "https://api.openai.com/v1"
    assert dialog.model_name.placeholderText() == "gpt-4.1-mini"
    assert dialog.api_key.echoMode() == QLineEdit.EchoMode.Password
    dialog.gateway_url.setText("https://example.test/v1")
    dialog.model_name.setText("gpt-4.1-mini")
    dialog.api_key.setText("super-secret-key")
    dialog.key_toggle.click()
    assert dialog.key_toggle.text() == "Hide"
    assert dialog.api_key.echoMode() == QLineEdit.EchoMode.Normal
    dialog._save()

    text = ini.read_text(encoding="utf-8")
    assert "super-secret-key" not in text
    prefs = load_settings(store)
    assert prefs.ai_gateway_url == "https://example.test/v1"
    assert prefs.ai_model == "gpt-4.1-mini"
    assert creds.load(AI_GATEWAY_TARGET) == "super-secret-key"

    again = SettingsDialog(store=store, credentials=creds)
    qtbot.addWidget(again)
    assert again.api_key.text() == "super-secret-key"
    assert again.api_key.echoMode() == QLineEdit.EchoMode.Password
    again.api_key.clear()
    again._save()
    assert creds.load(AI_GATEWAY_TARGET) is None
    assert "super-secret-key" not in ini.read_text(encoding="utf-8")
