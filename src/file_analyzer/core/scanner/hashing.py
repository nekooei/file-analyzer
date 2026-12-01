"""Partial xxHash3-64 and streaming BLAKE3.

Partial hash covers the first 64 KiB and the last 64 KiB, plus a middle 64 KiB
when the file is larger than 1 GiB. Regions are fed in that order, including
overlap on small files, so the digest is deterministic. Full and prefix hashes
are BLAKE3. Reads are grouped by volume, sorted by path, and run on a pool
sized for the disk: 1 for HDD, 4-16 for SSD, 2 when the media type is unknown.
"""

from __future__ import annotations

import os
import queue
import threading
from collections import defaultdict
from collections.abc import Callable, Sequence
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass

import blake3
import xxhash

from file_analyzer.core.platform.win.fileid import extended_path
from file_analyzer.core.platform.win.media_type import default_workers, detect_media_type
from file_analyzer.core.scanner.walk import CancelToken

PARTIAL_BYTES = 64 * 1024
MIDDLE_THRESHOLD = 1024 * 1024 * 1024
DEFAULT_FULL_CHUNK = 1024 * 1024
MIN_FULL_CHUNK = 1024 * 1024
MAX_FULL_CHUNK = 4 * 1024 * 1024


@dataclass(frozen=True)
class HashJob:
    file_id: int
    path: str
    size: int
    volume_id: int
    file_ref: int
    want_partial: bool = True
    want_full: bool = True
    chunk_size: int = DEFAULT_FULL_CHUNK
    middle_after: int = MIDDLE_THRESHOLD


@dataclass(frozen=True)
class HashOutcome:
    file_id: int
    volume_id: int
    file_ref: int
    partial_hash: bytes | None
    full_hash: bytes | None
    read_error: str | None
    bytes_read: int


def format_io_error(exc: OSError) -> str:
    detail = exc.strerror or str(exc)
    text = f"{exc.__class__.__name__}: {detail}"
    return text if len(text) <= 500 else text[:500]


def partial_regions(
    size: int,
    *,
    chunk: int = PARTIAL_BYTES,
    middle_after: int = MIDDLE_THRESHOLD,
) -> list[tuple[int, int]]:
    """Byte ranges ``(start, end)`` hashed for a file of ``size`` bytes."""
    if size <= 0 or chunk <= 0:
        return []
    regions = [(0, min(chunk, size))]
    if size > middle_after:
        middle = max(0, size // 2 - chunk // 2)
        regions.append((middle, middle + chunk))
    if size > chunk:
        regions.append((max(0, size - chunk), size))
    return regions


def partial_hash(
    path: str,
    *,
    size: int | None = None,
    chunk: int = PARTIAL_BYTES,
    middle_after: int = MIDDLE_THRESHOLD,
) -> tuple[bytes, int]:
    """xxHash3-64 of the partial regions. Returns ``(digest, bytes_read)``."""
    if size is None:
        size = os.path.getsize(extended_path(path))
    if size < 0:
        raise ValueError("size must be >= 0")
    hasher = xxhash.xxh3_64()
    read = _feed_regions(
        path, partial_regions(size, chunk=chunk, middle_after=middle_after), hasher
    )
    return hasher.digest(), read


def full_hash(path: str, *, chunk_size: int = DEFAULT_FULL_CHUNK) -> tuple[bytes, int]:
    """Streaming BLAKE3 of the whole file. Returns ``(digest, bytes_read)``."""
    if chunk_size < 1:
        raise ValueError("chunk_size must be >= 1")
    hasher = blake3.blake3()
    total = 0
    with open(extended_path(path), "rb", buffering=chunk_size) as handle:
        while True:
            data = handle.read(chunk_size)
            if not data:
                break
            hasher.update(data)
            total += len(data)
    return hasher.digest(), total


def prefix_hash(
    path: str,
    nbytes: int,
    *,
    chunk_size: int = DEFAULT_FULL_CHUNK,
) -> tuple[bytes, int]:
    """BLAKE3 of the first ``nbytes`` bytes. Short files hash whatever exists."""
    if nbytes < 0:
        raise ValueError("nbytes must be >= 0")
    if chunk_size < 1:
        raise ValueError("chunk_size must be >= 1")
    hasher = blake3.blake3()
    if nbytes == 0:
        return hasher.digest(), 0
    total = 0
    remaining = nbytes
    with open(extended_path(path), "rb", buffering=min(chunk_size, nbytes)) as handle:
        while remaining > 0:
            data = handle.read(min(chunk_size, remaining))
            if not data:
                break
            hasher.update(data)
            total += len(data)
            remaining -= len(data)
    return hasher.digest(), total


def workers_for_disk(
    sample_path: str,
    *,
    override: int | None = None,
    media_override: str | None = None,
    cpu_count: int | None = None,
) -> int:
    if override is not None:
        if override < 1:
            raise ValueError("workers override must be >= 1")
        return override
    media = media_override if media_override is not None else detect_media_type(sample_path)
    if media not in ("hdd", "ssd", "unknown"):
        media = "unknown"
    return default_workers(media, cpu_count=cpu_count)


def hash_jobs(
    jobs: Sequence[HashJob],
    *,
    workers_override: int | None = None,
    media_override: str | None = None,
    cancel: CancelToken | None = None,
    stop: Callable[[], bool] | None = None,
    hasher: Callable[[HashJob], HashOutcome] | None = None,
    on_result: Callable[[HashOutcome], None] | None = None,
) -> list[HashOutcome]:
    """Hash ``jobs``, one pool per volume, reading paths in sorted order."""
    if not jobs:
        return []
    run = hasher if hasher is not None else _hash_job
    by_volume: dict[int, list[HashJob]] = defaultdict(list)
    for job in jobs:
        by_volume[job.volume_id].append(job)
    for group in by_volume.values():
        group.sort(key=lambda item: item.path)

    def run_volume(group: list[HashJob]) -> list[HashOutcome]:
        workers = workers_for_disk(
            group[0].path,
            override=workers_override,
            media_override=media_override,
        )
        return _run_volume(
            group,
            workers=workers,
            hasher=run,
            cancel=cancel,
            stop=stop,
            on_result=on_result,
        )

    if len(by_volume) == 1:
        return run_volume(next(iter(by_volume.values())))
    outcomes: list[HashOutcome] = []
    with ThreadPoolExecutor(max_workers=len(by_volume), thread_name_prefix="hash-disk") as pool:
        futures = [pool.submit(run_volume, group) for group in by_volume.values()]
        for future in futures:
            outcomes.extend(future.result())
    return outcomes


def _hash_job(job: HashJob) -> HashOutcome:
    read = 0
    partial: bytes | None = None
    full: bytes | None = None
    try:
        if job.want_partial:
            partial, nbytes = partial_hash(job.path, size=job.size, middle_after=job.middle_after)
            read += nbytes
        if job.want_full:
            full, nbytes = full_hash(job.path, chunk_size=job.chunk_size)
            read += nbytes
    except OSError as exc:
        return HashOutcome(
            job.file_id,
            job.volume_id,
            job.file_ref,
            partial,
            full,
            format_io_error(exc),
            read,
        )
    return HashOutcome(job.file_id, job.volume_id, job.file_ref, partial, full, None, read)


def _run_volume(
    group: Sequence[HashJob],
    *,
    workers: int,
    hasher: Callable[[HashJob], HashOutcome],
    cancel: CancelToken | None,
    stop: Callable[[], bool] | None,
    on_result: Callable[[HashOutcome], None] | None,
) -> list[HashOutcome]:
    def halted() -> bool:
        if cancel is not None and cancel.cancelled:
            return True
        return bool(stop is not None and stop())

    if workers <= 1:
        outcomes: list[HashOutcome] = []
        for job in group:
            if halted():
                break
            outcome = hasher(job)
            outcomes.append(outcome)
            if on_result is not None:
                on_result(outcome)
        return outcomes

    pending: queue.Queue[HashJob] = queue.Queue()
    for job in group:
        pending.put(job)
    results: list[HashOutcome] = []
    lock = threading.Lock()

    def worker() -> None:
        while True:
            if halted():
                return
            try:
                job = pending.get_nowait()
            except queue.Empty:
                return
            outcome = hasher(job)
            with lock:
                results.append(outcome)
            if on_result is not None:
                on_result(outcome)

    with ThreadPoolExecutor(max_workers=workers, thread_name_prefix="hash-io") as pool:
        futures = [pool.submit(worker) for _ in range(workers)]
        for future in futures:
            future.result()
    return results


def _feed_regions(
    path: str,
    regions: Sequence[tuple[int, int]],
    hasher: xxhash.xxh3_64,
) -> int:
    if not regions:
        return 0
    total = 0
    with open(extended_path(path), "rb", buffering=0) as handle:
        for start, end in regions:
            handle.seek(start)
            remaining = end - start
            while remaining > 0:
                data = handle.read(remaining)
                if not data:
                    raise OSError(f"unexpected EOF reading {path} at offset {start}")
                hasher.update(data)
                total += len(data)
                remaining -= len(data)
    return total
