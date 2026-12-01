"""GUI entry point. ``--self-test`` is the headless smoke check used by CI."""

from __future__ import annotations

import argparse
import sqlite3
import sys
import traceback
from pathlib import Path

SELF_TEST_OK = "SELF-TEST OK"
_RESULT_NAME = "self-test-result.txt"


def _output_paths(explicit: Path | None) -> list[Path]:
    paths: list[Path] = []
    if explicit is not None:
        paths.append(explicit)
    # A windowed PyInstaller build has no console, so stdout is None and the
    # process exit code is the only signal a caller can wait on. Also drop a
    # result file beside the executable so CI can show what happened.
    if getattr(sys, "frozen", False):
        paths.append(Path(sys.executable).resolve().parent / _RESULT_NAME)
    unique: list[Path] = []
    seen: set[Path] = set()
    for path in paths:
        key = path.resolve()
        if key not in seen:
            seen.add(key)
            unique.append(path)
    return unique


def _publish(message: str, explicit: Path | None) -> None:
    text = message if message.endswith("\n") else f"{message}\n"
    for path in _output_paths(explicit):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
    stream = sys.stdout
    if stream is not None:
        stream.write(text)
        stream.flush()


def run_self_test(output: Path | None = None) -> int:
    """Import runtime dependencies, hash a sample, open an in-memory database."""
    import blake3
    import PySide6
    import xxhash
    from PySide6 import QtCore, QtWidgets

    # Static imports so PyInstaller can see the modules. importlib strings are
    # invisible to its analysis and drop out of the frozen build.
    import file_analyzer.core.actions
    import file_analyzer.core.decide
    import file_analyzer.core.platform.win
    import file_analyzer.core.scanner
    import file_analyzer.core.store
    import file_analyzer.core.validate

    imported = (
        file_analyzer.core.scanner.__name__,
        file_analyzer.core.validate.__name__,
        file_analyzer.core.decide.__name__,
        file_analyzer.core.actions.__name__,
        file_analyzer.core.store.__name__,
        file_analyzer.core.platform.win.__name__,
    )
    if any(not name.startswith("file_analyzer.core.") for name in imported):
        raise RuntimeError("core package import failed")

    payload = b"file-analyzer"
    blake_digest = blake3.blake3(payload).hexdigest()
    xx_digest = xxhash.xxh3_64(payload).hexdigest()
    if not blake_digest or not xx_digest:
        raise RuntimeError("hash libraries returned an empty digest")
    if not PySide6.__version__ or not QtCore.qVersion():
        raise RuntimeError("PySide6 did not report a version")
    # Touch the widgets module so a broken Qt install fails the smoke check
    # without opening a window.
    _ = QtWidgets.QApplication

    connection = sqlite3.connect(":memory:")
    try:
        connection.execute("CREATE TABLE self_test (ok INTEGER NOT NULL)")
        connection.execute("INSERT INTO self_test (ok) VALUES (1)")
        row = connection.execute("SELECT ok FROM self_test").fetchone()
        if row != (1,):
            raise RuntimeError("in-memory sqlite self-test failed")
    finally:
        connection.close()

    _publish(SELF_TEST_OK, output)
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="file-analyzer")
    parser.add_argument(
        "--self-test",
        action="store_true",
        help="import dependencies, hash a sample, open a database, and exit",
    )
    parser.add_argument(
        "--self-test-output",
        type=Path,
        default=None,
        help="also write the self-test result to this file",
    )
    args = parser.parse_args(argv)

    if args.self_test:
        try:
            return run_self_test(args.self_test_output)
        except Exception:
            _publish(f"SELF-TEST FAILED\n{traceback.format_exc()}", args.self_test_output)
            return 1

    from PySide6.QtWidgets import QApplication

    from file_analyzer.ui.main_window import MainWindow

    app = QApplication(sys.argv)
    window = MainWindow()
    window.show()
    return app.exec()


if __name__ == "__main__":
    # Required so a frozen Windows build can spawn helpers without re-entry.
    import multiprocessing

    multiprocessing.freeze_support()
    raise SystemExit(main())
