"""Entry point: ``python -m file_analyzer`` opens the GUI.

``--scan PATH`` runs a headless scan and prints the groups found, and
``--self-test`` checks that the bundled dependencies load (used by CI).
"""

from __future__ import annotations

import argparse
import sys
import tempfile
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
    import olefile  # noqa: F401
    import pikepdf  # noqa: F401
    import py7zr  # noqa: F401
    import xxhash  # noqa: F401
    from mutagen.mp3 import MP3  # noqa: F401
    from PIL import Image  # noqa: F401
    from pypdf import PdfReader  # noqa: F401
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
    import file_analyzer.core.decide.rules as keeper_rules
    import file_analyzer.core.decide.scoring as scoring
    import file_analyzer.core.engine as engine
    import file_analyzer.core.models as models
    import file_analyzer.core.organize.errors as organize_errors
    import file_analyzer.core.organize.gateway as organize_gateway
    import file_analyzer.core.organize.inventory as organize_inventory
    import file_analyzer.core.organize.plan as organize_plan
    import file_analyzer.core.organize.propose as organize_propose
    import file_analyzer.core.organize.rules as organize_rules
    import file_analyzer.core.platform.credentials as credentials
    import file_analyzer.core.platform.fsops as fsops
    import file_analyzer.core.platform.win.credentials as win_credentials
    import file_analyzer.core.platform.win.fileid as win_fileid
    import file_analyzer.core.platform.win.links as win_links
    import file_analyzer.core.platform.win.paths as win_paths
    import file_analyzer.core.platform.win.recycle as win_recycle
    import file_analyzer.core.platform.win.restart_manager as win_restart
    import file_analyzer.core.report as report
    import file_analyzer.core.scanner.hashing as hashing
    import file_analyzer.core.scanner.variants as variants
    import file_analyzer.core.scanner.walk as walk
    import file_analyzer.core.store.catalog as catalog_mod
    import file_analyzer.core.validate.archive as validate_archive
    import file_analyzer.core.validate.base as validate_base
    import file_analyzer.core.validate.compare as validate_compare
    import file_analyzer.core.validate.generic as generic
    import file_analyzer.core.validate.images as images
    import file_analyzer.core.validate.media as validate_media
    import file_analyzer.core.validate.office as validate_office
    import file_analyzer.core.validate.pdf as pdf
    import file_analyzer.core.validate.pool as validate_pool
    import file_analyzer.core.validate.registry as registry
    import file_analyzer.core.validate.schema as validate_schema
    import file_analyzer.core.validate.text as validate_text
    import file_analyzer.core.validate.zipfmt as zipfmt
    import file_analyzer.ui.history_dialog as history_dialog
    import file_analyzer.ui.main_window as main_window
    import file_analyzer.ui.merge_dialog as merge_dialog
    import file_analyzer.ui.organize_dialog as organize_dialog
    import file_analyzer.ui.settings_dialog as settings_dialog
    import file_analyzer.ui.settings_store as settings_store
    import file_analyzer.ui.theme as theme
    import file_analyzer.ui.workers as workers
    from file_analyzer.core.actions.journal import ACTIONS_SCHEMA_SQL
    from file_analyzer.core.store.catalog import Catalog
    from file_analyzer.core.validate import validate_file  # noqa: F401

    # A package __init__ may re-export a function under the submodule's name
    # (actions.preflight). The import above still loads the module; confirm
    # that, not the name the alias happens to be bound to.
    loaded = {
        "file_analyzer.core.actions.errors": action_errors,
        "file_analyzer.core.actions.executor": action_executor,
        "file_analyzer.core.actions.fsutil": action_fsutil,
        "file_analyzer.core.actions.hashing": action_hashing,
        "file_analyzer.core.actions.journal": action_journal,
        "file_analyzer.core.actions.merge": merge,
        "file_analyzer.core.actions.models": action_models,
        "file_analyzer.core.actions.paths": action_paths,
        "file_analyzer.core.actions.perform": action_perform,
        "file_analyzer.core.actions.plan": action_plan,
        "file_analyzer.core.actions.planlog": action_planlog,
        "file_analyzer.core.actions.preflight": action_preflight,
        "file_analyzer.core.actions.undo": action_undo,
        "file_analyzer.core.cancel": cancel,
        "file_analyzer.core.decide.rules": keeper_rules,
        "file_analyzer.core.decide.scoring": scoring,
        "file_analyzer.core.engine": engine,
        "file_analyzer.core.models": models,
        "file_analyzer.core.organize.errors": organize_errors,
        "file_analyzer.core.organize.gateway": organize_gateway,
        "file_analyzer.core.organize.inventory": organize_inventory,
        "file_analyzer.core.organize.plan": organize_plan,
        "file_analyzer.core.organize.propose": organize_propose,
        "file_analyzer.core.organize.rules": organize_rules,
        "file_analyzer.core.platform.credentials": credentials,
        "file_analyzer.core.platform.fsops": fsops,
        "file_analyzer.core.platform.win.credentials": win_credentials,
        "file_analyzer.core.platform.win.fileid": win_fileid,
        "file_analyzer.core.platform.win.links": win_links,
        "file_analyzer.core.platform.win.paths": win_paths,
        "file_analyzer.core.platform.win.recycle": win_recycle,
        "file_analyzer.core.platform.win.restart_manager": win_restart,
        "file_analyzer.core.report": report,
        "file_analyzer.core.scanner.hashing": hashing,
        "file_analyzer.core.scanner.variants": variants,
        "file_analyzer.core.scanner.walk": walk,
        "file_analyzer.core.store.catalog": catalog_mod,
        "file_analyzer.core.validate.archive": validate_archive,
        "file_analyzer.core.validate.base": validate_base,
        "file_analyzer.core.validate.compare": validate_compare,
        "file_analyzer.core.validate.generic": generic,
        "file_analyzer.core.validate.images": images,
        "file_analyzer.core.validate.media": validate_media,
        "file_analyzer.core.validate.office": validate_office,
        "file_analyzer.core.validate.pdf": pdf,
        "file_analyzer.core.validate.pool": validate_pool,
        "file_analyzer.core.validate.registry": registry,
        "file_analyzer.core.validate.schema": validate_schema,
        "file_analyzer.core.validate.text": validate_text,
        "file_analyzer.core.validate.zipfmt": zipfmt,
        "file_analyzer.ui.history_dialog": history_dialog,
        "file_analyzer.ui.main_window": main_window,
        "file_analyzer.ui.merge_dialog": merge_dialog,
        "file_analyzer.ui.organize_dialog": organize_dialog,
        "file_analyzer.ui.settings_dialog": settings_dialog,
        "file_analyzer.ui.settings_store": settings_store,
        "file_analyzer.ui.theme": theme,
        "file_analyzer.ui.workers": workers,
    }
    missing = [
        name
        for name in loaded
        if getattr(sys.modules.get(name), "__name__", "") != name
    ]
    if missing:
        raise RuntimeError(f"package import failed: {', '.join(missing)}")

    with Catalog(":memory:") as catalog:
        names = {
            row[0]
            for row in catalog.connection.execute(
                "SELECT name FROM sqlite_master WHERE type = 'table'"
            )
        }
    if "action_plan" not in names or "action_op" not in names:
        raise RuntimeError("action journal tables missing")
    if "scan_session" not in names:
        raise RuntimeError("scan session table missing")
    if "action_op" not in ACTIONS_SCHEMA_SQL:
        raise RuntimeError("action journal schema missing")
    _check_process_pool()
    _publish(SELF_TEST_OK, output)
    return 0


def _check_process_pool() -> None:
    """Validate one file in a spawn pool so a frozen build proves workers start."""
    from file_analyzer.core.models import Status
    from file_analyzer.core.validate.base import Mode
    from file_analyzer.core.validate.pool import validate_many

    with tempfile.TemporaryDirectory() as folder:
        sample = Path(folder) / "sample.txt"
        sample.write_text("file-analyzer pool check\n", encoding="utf-8")
        pooled = list(validate_many([sample], mode=Mode.QUICK, max_workers=1, timeout=60))
    if len(pooled) != 1:
        raise RuntimeError(f"process pool returned {len(pooled)} results")
    _path, result = pooled[0]
    if result.validator == "pool" or result.status is Status.ERROR:
        detail = result.detail or "no detail"
        raise RuntimeError(f"process pool validation failed: {result.status.value} {detail}")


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
    from file_analyzer.ui.theme import apply_saved_theme

    apply_saved_theme(app)
    window = MainWindow()
    window.show()
    return app.exec()


if __name__ == "__main__":
    # Required so a frozen build can spawn validator workers without re-entry.
    import multiprocessing

    multiprocessing.freeze_support()
    sys.exit(main())
