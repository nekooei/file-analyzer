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

# send2trash's Windows package cannot be imported on other platforms
# (platform.version() is not numeric), but the source still has to ship in
# the Windows bundle. PyInstaller follows the platform branches when it
# analyzes the import; list them as well so a partial analysis cannot drop them.
send2trash_hidden = [
    "send2trash",
    "send2trash.exceptions",
    "send2trash.util",
    "send2trash.plat_gio",
    "send2trash.plat_other",
    "send2trash.win",
    "send2trash.win.legacy",
    "send2trash.win.modern",
    "send2trash.win.IFileOperationProgressSink",
    "send2trash.mac",
    "send2trash.mac.legacy",
    "send2trash.mac.modern",
]

hidden = [
    *collect_submodules("file_analyzer"),
    *collect_submodules("PIL"),
    *send2trash_hidden,
    "blake3",
    "xxhash",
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
