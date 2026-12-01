"""Headless scan: enumerate, size-group, partial hash, full hash, variant match.

Hashes are reused when ``(volume_id, file_ref, size, mtime_ns)`` is unchanged.
``resume`` continues a paused, cancelled, or crashed session: files whose stage
is still below the target are the ones that get hashed. A completed enumerate
is not repeated. Exact and variant groups are rewritten at the end of a
successful run.
"""

from __future__ import annotations

import json
import os
import threading
import time
from collections import defaultdict
from collections.abc import Callable, Sequence
from dataclasses import dataclass

from file_analyzer.core.scanner import hashing
from file_analyzer.core.scanner.hashing import HashJob, HashOutcome
from file_analyzer.core.scanner.sizegroup import (
    build_exact_groups,
    physical_totals,
    sql_full_candidate_ids,
    sql_partial_candidate_ids,
)
from file_analyzer.core.scanner.variants import (
    VariantCluster,
    cluster_name_variants,
    cluster_size_variants,
    find_truncated_ids,
    normalize_filename,
    scan_zero_runs,
)
from file_analyzer.core.scanner.walk import CancelToken, FileEntry, WalkError, WalkProgress, walk
from file_analyzer.core.store.db import (
    Catalog,
    FileRow,
    FileStage,
    GroupInsert,
    HashUpdate,
    MemberInsert,
    NewFile,
    SessionRow,
    SessionStage,
    SessionStatus,
    find_resumable_session,
    load_files,
    load_session,
    load_variant_annotations,
    session_file_stats,
)

ProgressCallback = Callable[["ScanProgress"], None]
_AnnotationKey = tuple[str, tuple[tuple[int, int, int, bytes], ...]]


@dataclass(frozen=True)
class ScanOptions:
    """One catalog database belongs to one scan. A later run drops files that disappeared."""

    roots: tuple[str, ...]
    db_path: str
    exclusions: tuple[str, ...] = ()
    skip_reparse: bool = True
    workers_per_disk: int | None = None
    media_override: str | None = None
    size_tolerance: float = 1.0
    full_chunk_bytes: int = hashing.DEFAULT_FULL_CHUNK
    group_same_size_variants: bool = True
    progress_interval_s: float = 0.1
    batch_size: int = 8000

    def __post_init__(self) -> None:
        roots = tuple(os.path.abspath(root) for root in self.roots)
        if not roots or any(not root for root in roots):
            raise ValueError("at least one scan root is required")
        object.__setattr__(self, "roots", roots)
        object.__setattr__(self, "exclusions", tuple(self.exclusions))
        if not 0.0 <= self.size_tolerance <= 1.0:
            raise ValueError("size_tolerance must be between 0 and 1")
        if self.media_override not in (None, "hdd", "ssd", "unknown"):
            raise ValueError("media_override must be 'hdd', 'ssd', 'unknown', or None")
        if self.workers_per_disk is not None and self.workers_per_disk < 1:
            raise ValueError("workers_per_disk must be >= 1")
        if not hashing.MIN_FULL_CHUNK <= self.full_chunk_bytes <= hashing.MAX_FULL_CHUNK:
            raise ValueError("full_chunk_bytes must be between 1 MiB and 4 MiB")
        if self.progress_interval_s < 0:
            raise ValueError("progress_interval_s must be >= 0")
        if self.batch_size < 1:
            raise ValueError("batch_size must be >= 1")


@dataclass(frozen=True)
class ScanProgress:
    stage: str
    files_seen: int
    files_total: int
    bytes_hashed: int
    files_hashed: int
    hashes_reused: int
    exact_groups: int
    variant_groups: int
    errors: int
    zero_byte_files: int


@dataclass(frozen=True)
class ScanResult:
    session_id: int
    status: str
    files: int
    exact_groups: int
    variant_groups: int
    bytes_hashed: int
    bytes_inspected: int
    files_hashed: int
    hashes_reused: int
    errors: int
    zero_byte_files: int
    enumerate_seconds: float
    hash_seconds: float
    total_seconds: float


@dataclass
class _Counters:
    files: int = 0
    bytes_seen: int = 0
    errors: int = 0
    zero_byte_files: int = 0
    bytes_hashed: int = 0
    bytes_inspected: int = 0
    files_hashed: int = 0
    hashes_reused: int = 0
    exact_groups: int = 0
    variant_groups: int = 0
    hash_seconds: float = 0.0


@dataclass(frozen=True)
class _CacheHit:
    size: int
    mtime_ns: int
    partial_hash: bytes | None
    full_hash: bytes | None
    read_error: str | None


class ScanPipeline:
    def __init__(self, options: ScanOptions) -> None:
        self.options = options
        self.cancel_token = CancelToken()
        self._pause = threading.Event()
        self._lock = threading.Lock()
        self._last_emit = 0.0

    def pause(self) -> None:
        self._pause.set()

    def cancel(self) -> None:
        self.cancel_token.cancel()

    def run(self, on_progress: ProgressCallback | None = None) -> ScanResult:
        return self._execute(resume=False, session_id=None, on_progress=on_progress)

    def resume(
        self,
        session_id: int | None = None,
        on_progress: ProgressCallback | None = None,
    ) -> ScanResult:
        return self._execute(resume=True, session_id=session_id, on_progress=on_progress)

    def _stopped(self) -> bool:
        return self._control() is not None

    def _control(self) -> str | None:
        if self.cancel_token.cancelled:
            return SessionStatus.CANCELLED.value
        if self._pause.is_set():
            return SessionStatus.PAUSED.value
        return None

    def _execute(
        self,
        *,
        resume: bool,
        session_id: int | None,
        on_progress: ProgressCallback | None,
    ) -> ScanResult:
        started = time.monotonic()
        counters = _Counters()
        self._last_emit = time.monotonic()
        with Catalog(self.options.db_path, batch_size=self.options.batch_size) as catalog:
            session, session_stage, skip_walk, skip_hash = self._open_session(
                catalog, resume=resume, session_id=session_id, counters=counters
            )
            enumerate_seconds = 0.0
            if not skip_walk:
                enum_started = time.monotonic()
                finished = self._enumerate(catalog, session, counters, on_progress)
                enumerate_seconds = time.monotonic() - enum_started
                if not finished:
                    return self._stop(
                        catalog,
                        session.id,
                        session_stage,
                        counters,
                        on_progress,
                        started,
                        enumerate_seconds,
                    )
                session_stage = SessionStage.ENUMERATED.value
                self._persist(
                    catalog, session.id, SessionStatus.RUNNING.value, session_stage, counters, None
                )
            if (status := self._control()) is not None:
                return self._stop(
                    catalog,
                    session.id,
                    session_stage,
                    counters,
                    on_progress,
                    started,
                    enumerate_seconds,
                    status,
                )
            if not skip_hash:
                if not self._hash_stage(catalog, session.id, counters, on_progress):
                    return self._stop(
                        catalog,
                        session.id,
                        session_stage,
                        counters,
                        on_progress,
                        started,
                        enumerate_seconds,
                    )
                session_stage = SessionStage.HASHED.value
                self._persist(
                    catalog, session.id, SessionStatus.RUNNING.value, session_stage, counters, None
                )
            if (status := self._control()) is not None:
                return self._stop(
                    catalog,
                    session.id,
                    session_stage,
                    counters,
                    on_progress,
                    started,
                    enumerate_seconds,
                    status,
                )
            if not self._variant_stage(catalog, session.id, counters, on_progress):
                return self._stop(
                    catalog,
                    session.id,
                    session_stage,
                    counters,
                    on_progress,
                    started,
                    enumerate_seconds,
                )
            catalog.writer.mark_done(session.id, int(FileStage.DONE))
            session_stage = SessionStage.DONE.value
            self._persist(
                catalog,
                session.id,
                SessionStatus.COMPLETED.value,
                session_stage,
                counters,
                time.time_ns(),
            )
            self._emit("completed", counters, on_progress, force=True)
            return self._result(
                session.id, SessionStatus.COMPLETED.value, counters, started, enumerate_seconds
            )

    def _open_session(
        self,
        catalog: Catalog,
        *,
        resume: bool,
        session_id: int | None,
        counters: _Counters,
    ) -> tuple[SessionRow, str, bool, bool]:
        if not resume:
            now = time.time_ns()
            root_id = catalog.writer.create_root(self.options.roots[0], now)
            for root in self.options.roots[1:]:
                catalog.writer.create_root(root, now)
            new_id = catalog.writer.create_session(
                root_id=root_id,
                status=SessionStatus.RUNNING.value,
                stage=SessionStage.START.value,
                target_stage=int(FileStage.DONE),
                started_ns=now,
                options_json=self._options_json(),
            )
            created = self._require_session(catalog, new_id)
            return created, SessionStage.START.value, False, False

        conn = catalog.reader()
        try:
            found = (
                find_resumable_session(conn)
                if session_id is None
                else load_session(conn, session_id)
            )
        finally:
            conn.close()
        if found is None:
            raise ValueError("no resumable scan session")
        if found.status == SessionStatus.COMPLETED.value or found.stage == SessionStage.DONE.value:
            raise ValueError("session is already completed")
        skip_walk = found.stage != SessionStage.START.value
        if skip_walk:
            self._load_counts(catalog, found.id, counters)
        self._persist(
            catalog,
            found.id,
            SessionStatus.RUNNING.value,
            found.stage,
            counters,
            None,
        )
        skip_hash = found.stage == SessionStage.HASHED.value
        return found, found.stage, skip_walk, skip_hash

    def _load_counts(self, catalog: Catalog, session_id: int, counters: _Counters) -> None:
        conn = catalog.reader()
        try:
            files, nbytes, zeros, _errors = session_file_stats(conn, session_id)
            rows = load_files(conn, session_id=session_id)
        finally:
            conn.close()
        counters.files = files
        counters.bytes_seen = nbytes
        counters.zero_byte_files = zeros
        counters.hashes_reused = sum(
            1 for row in rows if row.partial_hash is not None or row.full_hash is not None
        )

    def _enumerate(
        self,
        catalog: Catalog,
        session: SessionRow,
        counters: _Counters,
        on_progress: ProgressCallback | None,
    ) -> bool:
        cache = self._load_cache(catalog)
        batch: list[NewFile] = []
        progress_box: dict[str, WalkProgress] = {}

        def on_walk(progress: WalkProgress) -> None:
            progress_box["last"] = progress

        def stop() -> bool:
            return self._stopped()

        for item in walk(
            self.options.roots,
            exclusions=self.options.exclusions,
            skip_reparse=self.options.skip_reparse,
            cancel=self.cancel_token,
            stop=stop,
            on_progress=on_walk,
            progress_interval_s=self.options.progress_interval_s,
        ):
            if isinstance(item, WalkError):
                counters.errors += 1
                self._emit("enumerate", counters, on_progress)
                if self._control() is not None:
                    self._submit_files(catalog, batch)
                    return False
                continue
            counters.files += 1
            counters.bytes_seen += item.size
            if item.size == 0:
                counters.zero_byte_files += 1
            batch.append(self._new_file(item, session.id, cache, counters))
            if len(batch) >= self.options.batch_size:
                catalog.writer.submit_files(batch)
                batch = []
            self._emit("enumerate", counters, on_progress)
            if self._control() is not None:
                self._submit_files(catalog, batch)
                return False
        self._submit_files(catalog, batch)
        last = progress_box.get("last")
        if self._control() is not None or last is None or not last.completed:
            return False
        catalog.writer.delete_stale(session.id)
        return True

    def _submit_files(self, catalog: Catalog, batch: list[NewFile]) -> None:
        if batch:
            catalog.writer.submit_files(batch)
            batch.clear()
        catalog.writer.flush()

    def _load_cache(self, catalog: Catalog) -> dict[tuple[int, int], _CacheHit]:
        conn = catalog.reader()
        try:
            rows = load_files(conn)
        finally:
            conn.close()
        cache: dict[tuple[int, int], _CacheHit] = {}
        for row in rows:
            key = (row.volume_id, row.file_ref)
            current = cache.get(key)
            if current is None or (current.full_hash is None and row.full_hash is not None):
                cache[key] = _CacheHit(
                    size=row.size,
                    mtime_ns=row.mtime_ns,
                    partial_hash=row.partial_hash,
                    full_hash=row.full_hash,
                    read_error=row.read_error,
                )
        return cache

    def _new_file(
        self,
        entry: FileEntry,
        session_id: int,
        cache: dict[tuple[int, int], _CacheHit],
        counters: _Counters,
    ) -> NewFile:
        key, ext = normalize_filename(entry.name)
        partial: bytes | None = None
        full: bytes | None = None
        stage = int(FileStage.DONE if entry.size == 0 else FileStage.ENUMERATED)
        if entry.size > 0:
            hit = cache.get((entry.volume_id, entry.file_ref))
            if (
                hit is not None
                and hit.size == entry.size
                and hit.mtime_ns == entry.mtime_ns
                and hit.read_error is None
                and (hit.full_hash is not None or hit.partial_hash is not None)
            ):
                partial = hit.partial_hash
                full = hit.full_hash
                stage = int(FileStage.FULL if full is not None else FileStage.PARTIAL)
                counters.hashes_reused += 1
        return NewFile(
            volume_id=entry.volume_id,
            file_ref=entry.file_ref,
            path=entry.path,
            name=entry.name,
            name_key=key,
            ext=ext,
            size=entry.size,
            mtime_ns=entry.mtime_ns,
            attrs=entry.attrs,
            stage=stage,
            partial_hash=partial,
            full_hash=full,
            read_error=None,
            last_seen_session=session_id,
        )

    def _hash_stage(
        self,
        catalog: Catalog,
        session_id: int,
        counters: _Counters,
        on_progress: ProgressCallback | None,
    ) -> bool:
        if not self._hash_kind(catalog, session_id, counters, on_progress, kind="partial"):
            return False
        return self._hash_kind(catalog, session_id, counters, on_progress, kind="full")

    def _hash_kind(
        self,
        catalog: Catalog,
        session_id: int,
        counters: _Counters,
        on_progress: ProgressCallback | None,
        *,
        kind: str,
    ) -> bool:
        conn = catalog.reader()
        try:
            files = load_files(conn, session_id=session_id)
            if kind == "partial":
                wanted = set(sql_partial_candidate_ids(conn, session_id))
            else:
                wanted = set(sql_full_candidate_ids(conn, session_id))
        finally:
            conn.close()
        selected = [row for row in files if row.id in wanted]
        return self._hash_rows(
            catalog,
            selected,
            counters,
            on_progress,
            want_partial=kind == "partial",
            want_full=kind == "full",
            stage=kind,
        )

    def _hash_rows(
        self,
        catalog: Catalog,
        rows: Sequence[FileRow],
        counters: _Counters,
        on_progress: ProgressCallback | None,
        *,
        want_partial: bool,
        want_full: bool,
        stage: str,
    ) -> bool:
        grouped: dict[tuple[int, int], list[FileRow]] = defaultdict(list)
        for row in rows:
            grouped[(row.volume_id, row.file_ref)].append(row)
        jobs: list[HashJob] = []
        copies: list[HashUpdate] = []
        members_of: dict[int, list[FileRow]] = {}
        for members in grouped.values():
            donor_partial = next((item.partial_hash for item in members if item.partial_hash), None)
            donor_full = next((item.full_hash for item in members if item.full_hash), None)
            need_partial = want_partial and donor_partial is None
            need_full = want_full and donor_full is None
            if not need_partial and not need_full:
                for member in members:
                    partial = (
                        member.partial_hash if member.partial_hash is not None else donor_partial
                    )
                    full = member.full_hash if member.full_hash is not None else donor_full
                    if (
                        partial == member.partial_hash
                        and full == member.full_hash
                        and member.read_error is None
                    ):
                        continue
                    hashed_stage = int(FileStage.FULL if full is not None else FileStage.PARTIAL)
                    copies.append(HashUpdate(member.id, hashed_stage, partial, full, None))
                continue
            primary = members[0]
            jobs.append(
                HashJob(
                    file_id=primary.id,
                    path=primary.path,
                    size=primary.size,
                    volume_id=primary.volume_id,
                    file_ref=primary.file_ref,
                    want_partial=need_partial,
                    want_full=need_full,
                    chunk_size=self.options.full_chunk_bytes,
                )
            )
            members_of[primary.id] = members
        if copies:
            catalog.writer.submit_hashes(copies)

        def on_result(outcome: HashOutcome) -> None:
            with self._lock:
                counters.bytes_hashed += outcome.bytes_read
                counters.files_hashed += 1
                if outcome.read_error:
                    counters.errors += 1
            self._emit(stage, counters, on_progress)

        started = time.monotonic()
        outcomes = hashing.hash_jobs(
            jobs,
            workers_override=self.options.workers_per_disk,
            media_override=self.options.media_override,
            cancel=self.cancel_token,
            stop=self._stopped,
            on_result=on_result,
        )
        counters.hash_seconds += time.monotonic() - started
        updates: list[HashUpdate] = []
        for outcome in outcomes:
            for member in members_of.get(outcome.file_id, []):
                updates.append(_merge_hash(member, outcome))
        if updates:
            catalog.writer.submit_hashes(updates)
        catalog.writer.flush()
        self._emit(stage, counters, on_progress, force=True)
        return self._control() is None

    def _variant_stage(
        self,
        catalog: Catalog,
        session_id: int,
        counters: _Counters,
        on_progress: ProgressCallback | None,
    ) -> bool:
        files, annotations = self._load_variant_inputs(catalog, session_id)
        missing = _rows_missing_full_hash(
            cluster_name_variants(files, tolerance=self.options.size_tolerance)
        )
        if missing and not self._hash_rows(
            catalog,
            missing,
            counters,
            on_progress,
            want_partial=False,
            want_full=True,
            stage="variants",
        ):
            return False
        if missing:
            files, annotations = self._load_variant_inputs(catalog, session_id)
        if self._control() is not None:
            return False
        name_clusters = cluster_name_variants(files, tolerance=self.options.size_tolerance)
        size_clusters = (
            cluster_size_variants(files) if self.options.group_same_size_variants else []
        )
        by_id = {row.id: row for row in files}
        groups: list[GroupInsert] = []
        for exact in build_exact_groups(files):
            ref_counts: dict[tuple[int, int], int] = defaultdict(int)
            for member in exact.members:
                ref_counts[(member.volume_id, member.file_ref)] += 1
            groups.append(
                GroupInsert(
                    session_id=session_id,
                    kind="exact",
                    key=exact.key,
                    total_size=exact.total_size,
                    reclaimable=exact.reclaimable,
                    members=tuple(
                        MemberInsert(
                            file_id=member.id,
                            role="undecided",
                            reason=(
                                "exact;hardlink"
                                if ref_counts[(member.volume_id, member.file_ref)] > 1
                                else "exact"
                            ),
                        )
                        for member in exact.members
                    ),
                )
            )
        for cluster in name_clusters:
            reasons = self._name_reasons(cluster.members, cluster.key, by_id, annotations, counters)
            total, reclaimable = physical_totals(cluster.members)
            groups.append(
                _variant_group(
                    session_id, cluster.key, total, reclaimable, cluster.members, reasons, "name"
                )
            )
        for cluster in size_clusters:
            reasons = _reused_or_base(cluster.members, cluster.key, by_id, annotations, "same-size")
            total, reclaimable = physical_totals(cluster.members)
            groups.append(
                _variant_group(
                    session_id,
                    cluster.key,
                    total,
                    reclaimable,
                    cluster.members,
                    reasons,
                    "same-size",
                )
            )
        if self._control() is not None:
            return False
        catalog.writer.replace_groups(groups)
        catalog.writer.flush()
        counters.exact_groups = sum(1 for group in groups if group.kind == "exact")
        counters.variant_groups = sum(1 for group in groups if group.kind == "variant")
        self._emit("variants", counters, on_progress, force=True)
        return True

    def _load_variant_inputs(
        self,
        catalog: Catalog,
        session_id: int,
    ) -> tuple[list[FileRow], dict[_AnnotationKey, dict[int, str]]]:
        conn = catalog.reader()
        try:
            return load_files(conn, session_id=session_id), load_variant_annotations(conn)
        finally:
            conn.close()

    def _name_reasons(
        self,
        members: Sequence[FileRow],
        key: str,
        by_id: dict[int, FileRow],
        annotations: dict[_AnnotationKey, dict[int, str]],
        counters: _Counters,
    ) -> dict[int, str]:
        reused = _lookup_reasons(members, key, by_id, annotations)
        if reused is not None:
            return reused
        current = [by_id[member.id] for member in members]

        def prefix_digest(path: str, nbytes: int) -> bytes:
            digest, read = hashing.prefix_hash(
                path, nbytes, chunk_size=self.options.full_chunk_bytes
            )
            counters.bytes_inspected += read
            return digest

        truncated = find_truncated_ids(current, prefix_digest=prefix_digest)
        zero_filled: set[int] = set()
        zero_run: set[int] = set()
        for member in current:
            if member.size <= 0 or member.read_error:
                continue
            try:
                report = scan_zero_runs(member.path)
            except OSError:
                counters.errors += 1
                continue
            counters.bytes_inspected += report.size
            if report.whole_file:
                zero_filled.add(member.id)
            elif report.longest_run_bytes >= 4096:
                zero_run.add(member.id)
        reasons: dict[int, str] = {}
        for member in current:
            parts = ["name"]
            if member.id in truncated:
                parts.append("truncated")
            if member.id in zero_filled:
                parts.append("zero-filled")
            elif member.id in zero_run:
                parts.append("zero-run")
            reasons[member.id] = ";".join(parts)
        return reasons

    def _stop(
        self,
        catalog: Catalog,
        session_id: int,
        stage: str,
        counters: _Counters,
        on_progress: ProgressCallback | None,
        started: float,
        enumerate_seconds: float,
        status: str | None = None,
    ) -> ScanResult:
        resolved = (
            status if status is not None else (self._control() or SessionStatus.CANCELLED.value)
        )
        self._persist(catalog, session_id, resolved, stage, counters, None)
        self._emit(resolved, counters, on_progress, force=True)
        return self._result(session_id, resolved, counters, started, enumerate_seconds)

    def _persist(
        self,
        catalog: Catalog,
        session_id: int,
        status: str,
        stage: str,
        counters: _Counters,
        finished_ns: int | None,
    ) -> None:
        catalog.writer.update_session(
            session_id=session_id,
            status=status,
            stage=stage,
            updated_ns=time.time_ns(),
            files_seen=counters.files,
            bytes_seen=counters.bytes_seen,
            error_count=counters.errors,
            finished_ns=finished_ns,
        )

    def _emit(
        self,
        stage: str,
        counters: _Counters,
        on_progress: ProgressCallback | None,
        *,
        force: bool = False,
    ) -> None:
        if on_progress is None:
            return
        now = time.monotonic()
        if (
            not force
            and self.options.progress_interval_s > 0
            and (now - self._last_emit) < self.options.progress_interval_s
        ):
            return
        self._last_emit = now
        on_progress(
            ScanProgress(
                stage=stage,
                files_seen=counters.files,
                files_total=counters.files,
                bytes_hashed=counters.bytes_hashed,
                files_hashed=counters.files_hashed,
                hashes_reused=counters.hashes_reused,
                exact_groups=counters.exact_groups,
                variant_groups=counters.variant_groups,
                errors=counters.errors,
                zero_byte_files=counters.zero_byte_files,
            )
        )

    def _result(
        self,
        session_id: int,
        status: str,
        counters: _Counters,
        started: float,
        enumerate_seconds: float,
    ) -> ScanResult:
        return ScanResult(
            session_id=session_id,
            status=status,
            files=counters.files,
            exact_groups=counters.exact_groups,
            variant_groups=counters.variant_groups,
            bytes_hashed=counters.bytes_hashed,
            bytes_inspected=counters.bytes_inspected,
            files_hashed=counters.files_hashed,
            hashes_reused=counters.hashes_reused,
            errors=counters.errors,
            zero_byte_files=counters.zero_byte_files,
            enumerate_seconds=enumerate_seconds,
            hash_seconds=counters.hash_seconds,
            total_seconds=time.monotonic() - started,
        )

    def _options_json(self) -> str:
        return json.dumps(
            {
                "roots": list(self.options.roots),
                "exclusions": list(self.options.exclusions),
                "size_tolerance": self.options.size_tolerance,
                "group_same_size_variants": self.options.group_same_size_variants,
            },
            sort_keys=True,
        )

    def _require_session(self, catalog: Catalog, session_id: int) -> SessionRow:
        conn = catalog.reader()
        try:
            found = load_session(conn, session_id)
        finally:
            conn.close()
        if found is None:
            raise RuntimeError(f"scan session {session_id} was not stored")
        return found


def _merge_hash(row: FileRow, outcome: HashOutcome) -> HashUpdate:
    partial = outcome.partial_hash if outcome.partial_hash is not None else row.partial_hash
    full = outcome.full_hash if outcome.full_hash is not None else row.full_hash
    if full is not None:
        stage = int(FileStage.FULL)
    elif partial is not None:
        stage = int(FileStage.PARTIAL)
    else:
        stage = row.stage
    return HashUpdate(
        file_id=row.id,
        stage=stage,
        partial_hash=partial,
        full_hash=full,
        read_error=outcome.read_error,
    )


def _rows_missing_full_hash(clusters: Sequence[VariantCluster]) -> list[FileRow]:
    missing: list[FileRow] = []
    seen_ids: set[int] = set()
    for cluster in clusters:
        for member in cluster.members:
            if member.id in seen_ids:
                continue
            if member.full_hash is not None or member.read_error is not None or member.size <= 0:
                continue
            seen_ids.add(member.id)
            missing.append(member)
    return missing


def _member_signature(
    members: Sequence[FileRow],
    by_id: dict[int, FileRow],
) -> tuple[tuple[int, int, int, bytes], ...] | None:
    parts: list[tuple[int, int, int, bytes]] = []
    for member in members:
        row = by_id[member.id]
        if row.full_hash is None:
            return None
        parts.append((row.id, row.size, row.mtime_ns, row.full_hash))
    return tuple(sorted(parts))


def _lookup_reasons(
    members: Sequence[FileRow],
    key: str,
    by_id: dict[int, FileRow],
    annotations: dict[_AnnotationKey, dict[int, str]],
) -> dict[int, str] | None:
    signature = _member_signature(members, by_id)
    if signature is None:
        return None
    found = annotations.get((key, signature))
    if found is None:
        return None
    if set(found) != {member.id for member in members}:
        return None
    return {member.id: found.get(member.id, "name") for member in members}


def _reused_or_base(
    members: Sequence[FileRow],
    key: str,
    by_id: dict[int, FileRow],
    annotations: dict[_AnnotationKey, dict[int, str]],
    base: str,
) -> dict[int, str]:
    found = _lookup_reasons(members, key, by_id, annotations)
    if found is not None:
        return found
    return {member.id: base for member in members}


def _variant_group(
    session_id: int,
    key: str,
    total: int,
    reclaimable: int,
    members: Sequence[FileRow],
    reasons: dict[int, str],
    default_reason: str,
) -> GroupInsert:
    return GroupInsert(
        session_id=session_id,
        kind="variant",
        key=key,
        total_size=total,
        reclaimable=reclaimable,
        members=tuple(
            MemberInsert(
                file_id=member.id,
                role="undecided",
                reason=reasons.get(member.id, default_reason),
            )
            for member in members
        ),
    )
