"""Light, dark, and Windows system theme. Applied before the main window is shown."""

from __future__ import annotations

import sys

from PySide6.QtGui import QColor, QPalette
from PySide6.QtWidgets import QApplication

_PERSONALIZE = r"Software\Microsoft\Windows\CurrentVersion\Themes\Personalize"


def apps_use_light_theme() -> bool | None:
    """Windows ``AppsUseLightTheme``. ``None`` off Windows or when the value is missing."""
    if sys.platform != "win32":
        return None
    try:
        import winreg

        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, _PERSONALIZE) as key:
            value, _kind = winreg.QueryValueEx(key, "AppsUseLightTheme")
    except OSError:
        return None
    try:
        return bool(int(value))
    except (TypeError, ValueError):
        return None


def resolve_theme(mode: str) -> str | None:
    """``light`` or ``dark`` to apply, or ``None`` to keep the palette already in effect."""
    if mode == "light":
        return "light"
    if mode == "dark":
        return "dark"
    preference = apps_use_light_theme()
    if preference is None:
        return None
    return "light" if preference else "dark"


def apply_theme(app: QApplication, mode: str) -> str | None:
    """Paint ``app``. System mode on non-Windows leaves the current palette alone."""
    resolved = resolve_theme(mode)
    if resolved is None:
        return None
    app.setStyle("Fusion")
    palette = _palette(resolved == "dark")
    app.setPalette(palette)
    for widget in app.topLevelWidgets():
        widget.setPalette(palette)
    return resolved


def apply_saved_theme(app: QApplication) -> None:
    from file_analyzer.ui.settings_store import load_settings

    apply_theme(app, load_settings().theme)


def _palette(dark: bool) -> QPalette:
    if dark:
        window = QColor(32, 33, 36)
        text = QColor(232, 234, 237)
        base = QColor(41, 42, 45)
        alternate = QColor(48, 49, 52)
        button = QColor(48, 49, 52)
        highlight = QColor(70, 130, 180)
        disabled = QColor(140, 142, 145)
    else:
        window = QColor(245, 245, 245)
        text = QColor(20, 20, 20)
        base = QColor(255, 255, 255)
        alternate = QColor(235, 235, 235)
        button = QColor(245, 245, 245)
        highlight = QColor(30, 110, 190)
        disabled = QColor(120, 120, 120)
    palette = QPalette()
    palette.setColor(QPalette.ColorRole.Window, window)
    palette.setColor(QPalette.ColorRole.WindowText, text)
    palette.setColor(QPalette.ColorRole.Base, base)
    palette.setColor(QPalette.ColorRole.AlternateBase, alternate)
    palette.setColor(QPalette.ColorRole.ToolTipBase, base)
    palette.setColor(QPalette.ColorRole.ToolTipText, text)
    palette.setColor(QPalette.ColorRole.Text, text)
    palette.setColor(QPalette.ColorRole.Button, button)
    palette.setColor(QPalette.ColorRole.ButtonText, text)
    palette.setColor(QPalette.ColorRole.BrightText, QColor(255, 80, 80))
    palette.setColor(QPalette.ColorRole.Highlight, highlight)
    palette.setColor(QPalette.ColorRole.HighlightedText, QColor(255, 255, 255))
    palette.setColor(QPalette.ColorRole.Link, highlight)
    palette.setColor(QPalette.ColorGroup.Disabled, QPalette.ColorRole.Text, disabled)
    palette.setColor(QPalette.ColorGroup.Disabled, QPalette.ColorRole.WindowText, disabled)
    palette.setColor(QPalette.ColorGroup.Disabled, QPalette.ColorRole.ButtonText, disabled)
    return palette
