"""Entry point: ``python -m file_analyzer`` opens the GUI.

``--scan PATH`` runs a headless scan and prints the groups found, and
``--self-test`` checks that the bundled dependencies load (used by CI).
"""

from __future__ import annotations

import argparse
import sys


def _headless_scan(path: str, use_cache: bool) -> int:
    from .core.engine import Progress, ScanEngine
    from .core.store.catalog import Catalog, default_data_dir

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


def _self_test() -> int:
    import blake3  # noqa: F401
    import olefile  # noqa: F401
    import pikepdf  # noqa: F401
    import py7zr  # noqa: F401
    import send2trash  # noqa: F401
    import xxhash  # noqa: F401
    from mutagen.mp3 import MP3  # noqa: F401
    from PIL import Image  # noqa: F401
    from pypdf import PdfReader  # noqa: F401
    from PySide6.QtWidgets import QApplication  # noqa: F401

    from .core.store.catalog import Catalog
    from .core.validate import validate_file  # noqa: F401
    from .core.validate.pool import validate_many  # noqa: F401

    Catalog(":memory:").close()
    print("self-test ok")
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="file-analyzer")
    parser.add_argument("--scan", metavar="PATH", help="scan without the GUI and print groups")
    parser.add_argument("--no-cache", action="store_true", help="with --scan: ignore the catalog")
    parser.add_argument("--self-test", action="store_true", help="check dependencies and exit")
    args = parser.parse_args(argv)
    if args.self_test:
        return _self_test()
    if args.scan:
        return _headless_scan(args.scan, not args.no_cache)

    from PySide6.QtWidgets import QApplication

    from .ui.main_window import MainWindow

    app = QApplication(sys.argv[:1])
    app.setApplicationName("File Analyzer")
    app.setOrganizationName("FileAnalyzer")
    window = MainWindow()
    window.show()
    return app.exec()


if __name__ == "__main__":
    # A frozen Windows build must register this before spawning validator workers.
    import multiprocessing

    multiprocessing.freeze_support()
    sys.exit(main())
