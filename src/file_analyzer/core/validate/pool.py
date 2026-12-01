"""Process-pool runner with a per-file timeout.

A timeout or a dead worker becomes :class:`~file_analyzer.core.validate.base.Status`.ERROR.
It is never reported as a clean file.
"""

from __future__ import annotations

import multiprocessing as mp
import os
import time
from collections.abc import Callable, Generator, Iterable
from concurrent.futures import FIRST_COMPLETED, Future, ProcessPoolExecutor, wait
from concurrent.futures.process import BrokenProcessPool
from pathlib import Path

from .base import Mode, ValidationResult, make_result
from .registry import validate_file

Worker = Callable[[str, str], ValidationResult]
_DEFAULT_TIMEOUT = 30.0


def validate_many(
    paths: Iterable[Path | str],
    *,
    mode: Mode = Mode.QUICK,
    timeout: float = _DEFAULT_TIMEOUT,
    max_workers: int | None = None,
    worker: Worker | None = None,
    max_tasks_per_child: int | None = 1,
) -> Generator[tuple[Path, ValidationResult], None, None]:
    """Validate files in a process pool, yielding ``(path, result)`` as they finish.

    ``timeout`` is a per-file deadline in seconds (default 30). The deadline
    includes worker startup. On timeout the worker processes are killed and the
    file is yielded as ``error``; remaining files are resubmitted.
    """
    if timeout <= 0:
        raise ValueError("timeout must be positive")
    pending = [Path(path) for path in paths]
    if not pending:
        return
    workers = max_workers or min(4, os.cpu_count() or 1)
    workers = max(1, workers)
    context = mp.get_context("spawn")
    fn = worker or _validate_path_worker
    executor = ProcessPoolExecutor(
        max_workers=workers, mp_context=context, max_tasks_per_child=max_tasks_per_child
    )
    inflight: dict[Future[ValidationResult], tuple[Path, float]] = {}

    def submit(path: Path) -> None:
        future = executor.submit(fn, str(path), mode.value)
        inflight[future] = (path, time.monotonic())

    try:
        while pending or inflight:
            while pending and len(inflight) < workers:
                submit(pending.pop(0))
            if not inflight:
                break
            done, _ = wait(set(inflight), timeout=0.05, return_when=FIRST_COMPLETED)
            now = time.monotonic()
            broken = False
            for future in done:
                path, _started = inflight.pop(future)
                try:
                    yield path, future.result()
                except BrokenProcessPool as exc:
                    yield path, _crash_result(exc)
                    broken = True
                except Exception as exc:
                    yield path, _crash_result(exc)
            if broken:
                leftovers = [path for path, _started in inflight.values()]
                inflight.clear()
                executor = _replace(executor, context, workers, max_tasks_per_child)
                pending = leftovers + pending
                continue
            timed_out = [
                (future, path)
                for future, (path, started) in inflight.items()
                if now - started >= timeout
            ]
            if not timed_out:
                continue
            expired = {future for future, _path in timed_out}
            leftovers = [
                path for future, (path, _started) in inflight.items() if future not in expired
            ]
            for future, path in timed_out:
                inflight.pop(future, None)
                yield path, _timeout_result(timeout)
            inflight.clear()
            executor = _replace(executor, context, workers, max_tasks_per_child)
            pending = leftovers + pending
    finally:
        _terminate(executor)


def _validate_path_worker(path_str: str, mode_value: str) -> ValidationResult:
    try:
        return validate_file(path_str, Mode(mode_value))
    except Exception as exc:
        from .base import Status

        return make_result(
            Status.ERROR,
            "pool",
            "1",
            [f"validator raised {type(exc).__name__}: {exc}"],
            score=0,
        )


def _debug_sleep_worker(path_str: str, mode_value: str) -> ValidationResult:
    """Test hook: sleep long enough for the pool timeout to fire."""
    del path_str, mode_value
    time.sleep(30)
    return _timeout_result(30)


def _debug_crash_worker(path_str: str, mode_value: str) -> ValidationResult:
    """Test hook: exit the worker without returning a result."""
    del path_str, mode_value
    os._exit(86)


def _timeout_result(timeout: float) -> ValidationResult:
    from .base import Status

    return make_result(
        Status.ERROR,
        "pool",
        "1",
        [f"validation timed out after {timeout:.0f}s"],
        score=0,
        details={"timeout": True},
    )


def _crash_result(exc: BaseException) -> ValidationResult:
    from .base import Status

    return make_result(
        Status.ERROR,
        "pool",
        "1",
        [f"worker crashed: {type(exc).__name__}: {exc}"],
        score=0,
        details={"crashed": True},
    )


def _replace(
    executor: ProcessPoolExecutor,
    context: mp.context.BaseContext,
    workers: int,
    max_tasks_per_child: int | None,
) -> ProcessPoolExecutor:
    _terminate(executor)
    return ProcessPoolExecutor(
        max_workers=workers, mp_context=context, max_tasks_per_child=max_tasks_per_child
    )


def _terminate(executor: ProcessPoolExecutor) -> None:
    processes = getattr(executor, "_processes", None)
    if isinstance(processes, dict):
        for process in list(processes.values()):
            try:
                process.kill()
            except Exception:
                continue
    try:
        executor.shutdown(wait=False, cancel_futures=True)
    except TypeError:
        executor.shutdown(wait=False)
