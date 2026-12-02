# -*- mode: python ; coding: utf-8 -*-
"""One-folder windowed build. UPX is disabled because packed Python exes trip antivirus."""

from pathlib import Path

from PyInstaller.utils.hooks import collect_dynamic_libs, collect_submodules

# SPECPATH is injected by PyInstaller and points at this file's directory.
root = Path(SPECPATH).parent
entry = root / "src" / "file_analyzer" / "__main__.py"

binaries = []
binaries += collect_dynamic_libs("blake3")
binaries += collect_dynamic_libs("xxhash")
binaries += collect_dynamic_libs("PIL")
binaries += collect_dynamic_libs("pikepdf")

# ctypes wrappers for the Recycle Bin, hardlinks, and Restart Manager. They
# have no extension module; listing them keeps a partial analysis from dropping
# the Windows-only call sites.
windows_hidden = [
    "file_analyzer.core.platform.win",
    "file_analyzer.core.platform.win.fileid",
    "file_analyzer.core.platform.win.links",
    "file_analyzer.core.platform.win.paths",
    "file_analyzer.core.platform.win.credentials",
    "file_analyzer.core.platform.win.recycle",
    "file_analyzer.core.platform.win.restart_manager",
]

hidden = [
    *collect_submodules("file_analyzer"),
    *collect_submodules("PIL"),
    *collect_submodules("pikepdf"),
    *collect_submodules("pypdf"),
    *collect_submodules("olefile"),
    *collect_submodules("mutagen"),
    *collect_submodules("py7zr"),
    *windows_hidden,
    "blake3",
    "xxhash",
    "pikepdf",
    "pypdf",
    "olefile",
    "mutagen",
    "py7zr",
    "PySide6.QtCore",
    "PySide6.QtGui",
    "PySide6.QtWidgets",
]

a = Analysis(
    [str(entry)],
    pathex=[str(root / "src")],
    binaries=binaries,
    datas=[],
    hiddenimports=hidden,
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    excludes=["tkinter"],
    noarchive=False,
)
pyz = PYZ(a.pure)

exe = EXE(
    pyz,
    a.scripts,
    [],
    exclude_binaries=True,
    name="FileAnalyzer",
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=False,
    console=False,
    # A windowed traceback opens a modal dialog. That would hang the CI
    # self-test, which has no desktop user to dismiss it.
    disable_windowed_traceback=True,
    argv_emulation=False,
    target_arch=None,
    codesign_identity=None,
    entitlements_file=None,
)
coll = COLLECT(
    exe,
    a.binaries,
    a.datas,
    strip=False,
    upx=False,
    upx_exclude=[],
    name="FileAnalyzer",
)
