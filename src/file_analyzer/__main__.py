"""Entry point: ``python -m file_analyzer`` opens the GUI.

``--scan PATH`` runs a headless scan and prints the groups found, and
``--self-test`` checks that the bundled dependencies load (used by CI).
"""

from __future__ import annotations

import argparse
import sys
import traceback
from pathlib import Path

# Kept as the success line the unfrozen CLI already prints. The packaged
# self-test matches it case-insensitively.
SELF_TEST_OK = "self-test ok"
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


def _headless_scan(path: str, use_cache: bool) -> int:
    from file_analyzer.core.engine import Progress, ScanEngine
    from file_analyzer.core.store.catalog import Catalog, default_data_dir

    def show(p: Progress) -> None:
        total = f"/{p.total:,}" if p.total else ""
        print(f"\r{p.stage}: {p.done:,}{total}".ljust(70), end="", file=sys.stderr, flush=True)

    catalog = Catalog(default_data_dir() / "catalog.db") if use_cache else None
    try:
        result = ScanEngine(catalog).scan(path, progress=show)
    finally:
        if catalog is not None:
            catalog.close()
    print(file=sys.stderr)
    for g in result.groups:
        print(f"[{g.kind.value} | {g.state.value}] reclaimable={g.reclaimable:,} {g.note}")
        for m in g.members:
            detail = m.validation.detail if m.validation else ""
            print(f"    {m.role.value:9} {m.status.value:11} {m.entry.path}  {detail}")
    s = result.stats
    print(
        f"{s.files_seen:,} files, {len(result.groups):,} groups, "
        f"{sum(g.reclaimable for g in result.groups):,} bytes reclaimable, "
        f"{len(result.errors):,} errors"
    )
    return 0


def _self_test(output: Path | None = None) -> int:
    import blake3  # noqa: F401
    import xxhash  # noqa: F401
    from PIL import Image  # noqa: F401
    from PySide6.QtWidgets import QApplication  # noqa: F401

    # Static imports so PyInstaller can see the modules. importlib strings
    # are invisible to its analysis and drop out of the frozen build.
    import file_analyzer.core.actions.errors as action_errors
    import file_analyzer.core.actions.executor as action_executor
    import file_analyzer.core.actions.fsutil as action_fsutil
    import file_analyzer.core.actions.hashing as action_hashing
    import file_analyzer.core.actions.journal as action_journal
    import file_analyzer.core.actions.merge as merge
    import file_analyzer.core.actions.models as action_models
    import file_analyzer.core.actions.paths as action_paths
    import file_analyzer.core.actions.perform as action_perform
    import file_analyzer.core.actions.plan as action_plan
    import file_analyzer.core.actions.planlog as action_planlog
    import file_analyzer.core.actions.preflight as action_preflight
    import file_analyzer.core.actions.undo as action_undo
    import file_analyzer.core.cancel as cancel
    import file_analyzer.core.decide.scoring as scoring
    import file_analyzer.core.engine as engine
    import file_analyzer.core.models as models
    import file_analyzer.core.platform.fsops as fsops
    import file_analyzer.core.platform.win.links as win_links
    import file_analyzer.core.platform.win.paths as win_paths
    import file_analyzer.core.platform.win.recycle as win_recycle
    import file_analyzer.core.platform.win.restart_manager as win_restart
    import file_analyzer.core.scanner.hashing as hashing
    import file_analyzer.core.scanner.variants as variants
    import file_analyzer.core.scanner.walk as walk
    import file_analyzer.core.store.catalog as catalog_mod
    import file_analyzer.core.validate.generic as generic
    import file_analyzer.core.validate.images as images
    import file_analyzer.core.validate.pdf as pdf
    import file_analyzer.core.validate.registry as registry
    import file_analyzer.core.validate.zipfmt as zipfmt
    import file_analyzer.ui.history_dialog as history_dialog
    import file_analyzer.ui.main_window as main_window
    import file_analyzer.ui.merge_dialog as merge_dialog
    import file_analyzer.ui.workers as workers

    imported = (
        action_errors,
        action_executor,
        action_fsutil,
        action_hashing,
        action_journal,
        merge,
        action_models,
        action_paths,
        action_perform,
        action_plan,
        action_planlog,
        action_preflight,
        action_undo,
        cancel,
        scoring,
        engine,
        models,
        fsops,
        win_links,
        win_paths,
        win_recycle,
        win_restart,
        hashing,
        variants,
        walk,
        catalog_mod,
        generic,
        images,
        pdf,
        registry,
        zipfmt,
        history_dialog,
        main_window,
        merge_dialog,
        workers,
    )
    if any(not module.__name__.startswith("file_analyzer.") for module in imported):
        raise RuntimeError("package import failed")

    from file_analyzer.core.actions.journal import ACTIONS_SCHEMA_SQL
    from file_analyzer.core.store.catalog import Catalog
    from file_analyzer.core.validate import validate_file  # noqa: F401

    with Catalog(":memory:") as catalog:
        names = {
            row[0]
            for row in catalog.connection.execute(
                "SELECT name FROM sqlite_master WHERE type = 'table'"
            )
        }
    if "action_plan" not in names or "action_op" not in names:
        raise RuntimeError("action journal tables missing")
    if "action_op" not in ACTIONS_SCHEMA_SQL:
        raise RuntimeError("action journal schema missing")
    _publish(SELF_TEST_OK, output)
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="file-analyzer")
    parser.add_argument("--scan", metavar="PATH", help="scan without the GUI and print groups")
    parser.add_argument("--no-cache", action="store_true", help="with --scan: ignore the catalog")
    parser.add_argument("--self-test", action="store_true", help="check dependencies and exit")
    parser.add_argument(
        "--self-test-output",
        type=Path,
        default=None,
        help="also write the self-test result to this file",
    )
    args = parser.parse_args(argv)
    if args.self_test:
        try:
            return _self_test(args.self_test_output)
        except Exception:
            _publish(f"SELF-TEST FAILED\n{traceback.format_exc()}", args.self_test_output)
            return 1
    if args.scan:
        return _headless_scan(args.scan, not args.no_cache)

    from PySide6.QtWidgets import QApplication

    from file_analyzer.ui.main_window import MainWindow

    app = QApplication(sys.argv[:1])
    app.setApplicationName("File Analyzer")
    app.setOrganizationName("FileAnalyzer")
    window = MainWindow()
    window.show()
    return app.exec()


if __name__ == "__main__":
    # Required so a frozen Windows build can spawn helpers without re-entry.
    import multiprocessing

    multiprocessing.freeze_support()
    sys.exit(main())
