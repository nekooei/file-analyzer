"""Background workers. Each runs in its own QThread and talks to the UI via signals."""

from __future__ import annotations

from pathlib import Path

from PySide6.QtCore import QObject, Signal, Slot

from ..core.actions.merge import MergePlan, execute
from ..core.cancel import CancelledError, CancelToken
from ..core.engine import Progress, ScanEngine, ScanOptions
from ..core.store.catalog import Catalog


class ScanWorker(QObject):
    progress = Signal(object)  # Progress (already throttled by the engine)
    finished = Signal(object)  # ScanResult
    cancelled = Signal()
    failed = Signal(str)

    def __init__(self, root: str, db_path: Path | None, options: ScanOptions | None = None):
        super().__init__()
        self.root = root
        self.db_path = db_path
        self.options = options or ScanOptions()
        self.token = CancelToken()

    def cancel(self) -> None:
        self.token.cancel()

    @Slot()
    def run(self) -> None:
        catalog = None
        try:
            # SQLite connections belong to the thread that created them.
            catalog = Catalog(self.db_path) if self.db_path else None
            engine = ScanEngine(catalog, self.options)
            result = engine.scan(self.root, self.token, self._on_progress)
        except CancelledError:
            self.cancelled.emit()
        except Exception as exc:
            self.failed.emit(f"{type(exc).__name__}: {exc}")
        else:
            self.finished.emit(result)
        finally:
            if catalog is not None:
                catalog.close()

    def _on_progress(self, p: Progress) -> None:
        self.progress.emit(p)


class MergeWorker(QObject):
    progress = Signal(int, int, str)
    finished = Signal(object)  # Path of the log, or None
    failed = Signal(str)

    def __init__(self, plan: MergePlan, dry_run: bool, log_dir: Path):
        super().__init__()
        self.plan = plan
        self.dry_run = dry_run
        self.log_dir = log_dir
        self.token = CancelToken()

    def cancel(self) -> None:
        self.token.cancel()

    @Slot()
    def run(self) -> None:
        try:
            log = execute(
                self.plan,
                dry_run=self.dry_run,
                log_dir=self.log_dir,
                cancel=self.token,
                progress=self.progress.emit,
            )
        except Exception as exc:
            self.failed.emit(f"{type(exc).__name__}: {exc}")
        else:
            self.finished.emit(log)
