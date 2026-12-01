"""Background workers. Each runs in its own QThread and talks to the UI via signals."""

from __future__ import annotations

from pathlib import Path

from PySide6.QtCore import QObject, Signal, Slot

from ..core.actions.executor import CancelToken as ActionCancel
from ..core.actions.executor import Progress as ActionProgress
from ..core.actions.executor import execute
from ..core.actions.merge import AdaptedPlan, preview_plan
from ..core.actions.preflight import ExecutionRefused
from ..core.actions.undo import undo_plan
from ..core.cancel import CancelledError, CancelToken
from ..core.engine import Progress, ScanEngine, ScanOptions
from ..core.platform.fsops import FsOps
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
    finished = Signal(object)  # PlanPreview or ExecuteResult
    failed = Signal(str)

    def __init__(
        self,
        adapted: AdaptedPlan,
        dry_run: bool,
        log_dir: Path,
        db_path: Path,
        fsops: FsOps | None = None,
    ) -> None:
        super().__init__()
        self.adapted = adapted
        self.dry_run = dry_run
        self.log_dir = log_dir
        self.db_path = db_path
        self.fsops = fsops
        self.token = ActionCancel()

    def cancel(self) -> None:
        self.token.cancel()

    @Slot()
    def run(self) -> None:
        try:
            if self.dry_run:
                preview = preview_plan(self.adapted, fsops=self.fsops, log_dir=self.log_dir)
                self.finished.emit(preview)
                return
            catalog = Catalog(self.db_path)
            try:
                result = execute(
                    catalog.connection,
                    self.adapted.plan,
                    fsops=self.fsops,
                    logs_dir=str(self.log_dir),
                    progress=self._on_progress,
                    progress_interval=0.05,
                    cancel=self.token,
                )
            finally:
                catalog.close()
        except ExecutionRefused as exc:
            detail = "; ".join(issue.message for issue in exc.result.blocking) or str(exc)
            self.failed.emit(detail)
        except Exception as exc:
            self.failed.emit(f"{type(exc).__name__}: {exc}")
        else:
            self.finished.emit(result)

    def _on_progress(self, progress: ActionProgress) -> None:
        self.progress.emit(progress.completed, progress.total, progress.src or "")


class UndoWorker(QObject):
    progress = Signal(int, int, str)
    finished = Signal(object)  # UndoResult
    failed = Signal(str)

    def __init__(self, plan_id: str, db_path: Path, log_dir: Path, fsops: FsOps | None = None):
        super().__init__()
        self.plan_id = plan_id
        self.db_path = db_path
        self.log_dir = log_dir
        self.fsops = fsops
        self.token = ActionCancel()

    def cancel(self) -> None:
        self.token.cancel()

    @Slot()
    def run(self) -> None:
        catalog = Catalog(self.db_path)
        try:
            result = undo_plan(
                catalog.connection,
                self.plan_id,
                fsops=self.fsops,
                logs_dir=str(self.log_dir),
                progress=self._on_progress,
                progress_interval=0.05,
                cancel=self.token,
            )
        except Exception as exc:
            self.failed.emit(f"{type(exc).__name__}: {exc}")
        else:
            self.finished.emit(result)
        finally:
            catalog.close()

    def _on_progress(self, progress: ActionProgress) -> None:
        self.progress.emit(progress.completed, progress.total, progress.src or "")
