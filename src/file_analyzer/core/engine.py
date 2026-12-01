"""Scan pipeline: walk -> size groups -> partial hash -> full hash -> variants -> validate."""

from __future__ import annotations

import os
import time
from collections import defaultdict
from collections.abc import Callable, Iterable
from concurrent.futures import Future, ThreadPoolExecutor, as_completed
from dataclasses import dataclass, field
from typing import TypeVar

from .cancel import CancelledError, CancelToken
from .decide.rules import KeeperRules
from .decide.scoring import assign_roles
from .models import (
    DuplicateGroup,
    FileEntry,
    GroupKind,
    GroupMember,
    ScanResult,
    ScanStats,
    Status,
    ValidationResult,
)
from .scanner import hashing, variants
from .scanner.walk import WalkOptions, walk
from .store.catalog import CachedFile, Catalog
from .validate.base import Mode
from .validate.compare import compare_copies
from .validate.pool import validate_many
from .validate.registry import validator_version

T = TypeVar("T")
R = TypeVar("R")


def worker_count(requested: int, *, background: bool, cpu: int | None = None) -> int:
    """How many hash workers to use. ``requested`` of 0 keeps the default."""
    if background:
        return 1
    if requested > 0:
        return requested
    count = cpu if cpu is not None else (os.cpu_count() or 2)
    return min(8, count)


class Stage:
    ENUMERATE = "Scanning folders"
    PARTIAL = "Quick-hashing candidates"
    FULL = "Hashing candidates"
    VARIANTS = "Comparing similar files"
    VALIDATE = "Checking for corruption"
    DONE = "Done"


@dataclass(slots=True)
class Progress:
    stage: str
    done: int
    total: int  # 0 when unknown
    detail: str = ""


ProgressFn = Callable[[Progress], None]


@dataclass
class ScanOptions:
    walk: WalkOptions = field(default_factory=WalkOptions)
    workers: int = field(default_factory=lambda: min(8, (os.cpu_count() or 2)))
    detect_variants: bool = True
    validate: bool = True
    # Name buckets larger than this (e.g. thousands of "index.html") are skipped:
    # pairwise comparison would be quadratic and such names are rarely copies.
    max_variant_bucket: int = 32
    progress_interval: float = 0.1
    mode: Mode = Mode.QUICK
    validation_timeout: float = 30.0
    rules: KeeperRules | None = None


class _Throttle:
    def __init__(self, fn: ProgressFn | None, interval: float) -> None:
        self._fn = fn
        self._interval = interval
        self._last = 0.0

    def __call__(self, p: Progress, force: bool = False) -> None:
        if self._fn is None:
            return
        now = time.monotonic()
        if force or now - self._last >= self._interval:
            self._last = now
            self._fn(p)


class ScanEngine:
    def __init__(self, catalog: Catalog | None = None, options: ScanOptions | None = None):
        self.catalog = catalog
        self.options = options or ScanOptions()
        self._stage = Stage.ENUMERATE
        self._hash_buffer: list[FileEntry] = []

    def scan(
        self,
        root: str,
        cancel: CancelToken | None = None,
        progress: ProgressFn | None = None,
    ) -> ScanResult:
        cancel = cancel or CancelToken()
        emit = _Throttle(progress, self.options.progress_interval)
        result = ScanResult(root=os.path.abspath(root))
        stats = result.stats
        session_id = (
            self.catalog.begin_session(result.root, Stage.ENUMERATE) if self.catalog else None
        )
        self._stage = Stage.ENUMERATE
        self._hash_buffer = []
        try:
            self._scan_stages(root, cancel, emit, result, stats, session_id)
        except CancelledError:
            self._flush_hashes()
            if self.catalog is not None and session_id is not None:
                self.catalog.finish_session(session_id, "cancelled", self._stage)
            raise
        else:
            if self.catalog is not None and session_id is not None:
                self.catalog.finish_session(session_id, "completed", Stage.DONE)
        return result

    def _scan_stages(
        self,
        root: str,
        cancel: CancelToken,
        emit: _Throttle,
        result: ScanResult,
        stats: ScanStats,
        session_id: int | None,
    ) -> None:
        files: list[FileEntry] = []

        def on_dir(path: str) -> None:
            stats.dirs_seen += 1
            emit(Progress(Stage.ENUMERATE, stats.files_seen, 0, path))

        def on_error(path: str, exc: OSError) -> None:
            stats.walk_errors += 1
            result.errors.append((path, str(exc)))

        for entry in walk(root, self.options.walk, cancel, on_error, on_dir):
            files.append(entry)
            stats.files_seen += 1
            stats.bytes_seen += entry.size
        emit(Progress(Stage.ENUMERATE, stats.files_seen, stats.files_seen), force=True)
        self._touch(session_id, Stage.PARTIAL, stats)

        # 2. Size groups. Empty files are all "identical" but carry no data;
        # they are reported separately and never hashed.
        by_size: dict[int, list[FileEntry]] = defaultdict(list)
        for f in files:
            if f.size == 0:
                result.zero_length.append(f.path)
            else:
                by_size[f.size].append(f)
        candidates = [f for group in by_size.values() if len(group) > 1 for f in group]
        candidates = self._drop_hardlinks(candidates, result)

        cache = self.catalog.resolve(files) if self.catalog else {}
        self._apply_cache(candidates, cache, result)

        # 3. Partial hash.
        todo = [f for f in candidates if f.partial_hash is None]

        def on_partial(entry: FileEntry, value: str) -> None:
            entry.partial_hash = value
            stats.hashed_partial += 1
            self._note_hash(entry)

        for _entry, _value in self._parallel(
            todo,
            lambda f: hashing.partial_hash(f.path, f.size),
            Stage.PARTIAL,
            cancel,
            emit,
            result,
            on_result=on_partial,
        ):
            pass
        self._flush_hashes()
        by_partial: dict[tuple[int, str], list[FileEntry]] = defaultdict(list)
        for f in candidates:
            if f.partial_hash is not None:
                by_partial[(f.size, f.partial_hash)].append(f)
        survivors = [f for g in by_partial.values() if len(g) > 1 for f in g]

        # 4. Full hash.
        self._touch(session_id, Stage.FULL, stats)
        todo = [f for f in survivors if f.full_hash is None]

        def on_full(entry: FileEntry, value: str) -> None:
            entry.full_hash = value
            stats.hashed_full += 1
            self._note_hash(entry)

        for _entry, _value in self._parallel(
            todo,
            lambda f: hashing.full_hash(f.path, cancel),
            Stage.FULL,
            cancel,
            emit,
            result,
            on_result=on_full,
        ):
            pass
        self._flush_hashes()
        by_full: dict[str, list[FileEntry]] = defaultdict(list)
        for f in survivors:
            if f.full_hash is not None:
                by_full[f.full_hash].append(f)

        # Every distinct content is a "unit": one exact group, or one lone file.
        units: list[list[FileEntry]] = [g for g in by_full.values() if len(g) > 1]
        in_exact = {f.path for g in units for f in g}
        exact_count = len(units)
        units.extend([f] for f in files if f.size > 0 and f.path not in in_exact)

        # 5. Variants (damaged copies that are no longer byte-identical).
        self._touch(session_id, Stage.VARIANTS, stats)
        components: list[tuple[list[int], dict[tuple[int, int], variants.PairEvidence]]] = []
        if self.options.detect_variants:
            components = self._find_variants(units, cancel, emit, result)
        variant_units = {u for comp, _ in components for u in comp}

        groups: list[DuplicateGroup] = []
        for uid in range(exact_count):
            if uid in variant_units:
                continue
            members = [GroupMember(f, content_id=uid) for f in units[uid]]
            groups.append(DuplicateGroup(GroupKind.EXACT, units[uid][0].full_hash or "", members))
        for comp, evidence in components:
            members = [GroupMember(f, content_id=uid) for uid in comp for f in units[uid]]
            key = variants.name_key(os.path.basename(units[comp[0]][0].path))[0]
            group = DuplicateGroup(GroupKind.VARIANT, key, members)
            group.note = "; ".join(
                f"{os.path.basename(units[a][0].path)} {ev.detail}"
                for (a, _), ev in evidence.items()
            )
            groups.append(group)

        # 6. Validate one representative per distinct content.
        self._touch(session_id, Stage.VALIDATE, stats)
        if self.options.validate:
            self._validate(groups, units, components, cache, cancel, emit, result)

        for g in groups:
            assign_roles(g, self.options.rules)
        groups.sort(key=lambda g: (g.reclaimable, g.total_size), reverse=True)
        result.groups = groups
        self._touch(session_id, Stage.DONE, stats)
        emit(Progress(Stage.DONE, 1, 1), force=True)

    # -- helpers ---------------------------------------------------------------

    def _drop_hardlinks(self, candidates: list[FileEntry], result: ScanResult) -> list[FileEntry]:
        """Hardlinks share storage, so they are not duplicates worth merging."""
        seen: set[tuple[int, int]] = set()
        out: list[FileEntry] = []
        for f in candidates:
            try:
                st = os.stat(f.path)
            except OSError as exc:
                result.errors.append((f.path, str(exc)))
                continue
            ident = (st.st_dev, st.st_ino)
            if st.st_ino and ident in seen:
                result.stats.hardlinks_skipped += 1
                continue
            seen.add(ident)
            out.append(f)
        return out

    def _apply_cache(
        self, files: list[FileEntry], cache: dict[str, CachedFile], result: ScanResult
    ) -> None:
        for f in files:
            c = cache.get(f.path)
            if c is not None and c.matches(f.size, f.mtime_ns):
                f.partial_hash = c.partial_hash
                f.full_hash = c.full_hash
                if c.partial_hash or c.full_hash:
                    result.stats.cache_hits += 1

    def _note_hash(self, entry: FileEntry) -> None:
        self._hash_buffer.append(entry)
        if len(self._hash_buffer) >= 32:
            self._flush_hashes()

    def _flush_hashes(self) -> None:
        if self._hash_buffer:
            self._save_hashes(self._hash_buffer)
            self._hash_buffer = []

    def _touch(self, session_id: int | None, stage: str, stats: ScanStats) -> None:
        self._stage = stage
        if self.catalog is not None and session_id is not None:
            self.catalog.touch_session(session_id, stage, stats.files_seen, stats.hashed_full)

    def _save_hashes(self, files: list[FileEntry]) -> None:
        if self.catalog is not None and files:
            self.catalog.store_identity(
                (
                    f.path,
                    f.size,
                    f.mtime_ns,
                    f.partial_hash,
                    f.full_hash,
                    f.volume_id,
                    f.file_ref,
                )
                for f in files
            )

    def _parallel(
        self,
        items: list[T],
        fn: Callable[[T], R],
        stage: str,
        cancel: CancelToken,
        emit: _Throttle,
        result: ScanResult,
        key: Callable[[T], str] = lambda f: getattr(f, "path", str(f)),
        on_result: Callable[[T, R], None] | None = None,
    ) -> Iterable[tuple[T, R]]:
        total = len(items)
        out: list[tuple[T, R]] = []
        if not total:
            return out
        emit(Progress(stage, 0, total), force=True)
        ex = ThreadPoolExecutor(max_workers=self.options.workers)
        try:
            futures: dict[Future[R], T] = {ex.submit(fn, it): it for it in items}
            for done, fut in enumerate(as_completed(futures), 1):
                item = futures[fut]
                try:
                    value = fut.result()
                except OSError as exc:
                    result.errors.append((key(item), str(exc)))
                else:
                    if on_result is not None:
                        on_result(item, value)
                    out.append((item, value))
                emit(Progress(stage, done, total, key(item)))
                cancel.raise_if_cancelled()
        finally:
            # On cancel/error, drop queued work; running tasks see the token and stop.
            ex.shutdown(wait=True, cancel_futures=True)
        emit(Progress(stage, total, total), force=True)
        return out

    def _find_variants(
        self,
        units: list[list[FileEntry]],
        cancel: CancelToken,
        emit: _Throttle,
        result: ScanResult,
    ) -> list[tuple[list[int], dict[tuple[int, int], variants.PairEvidence]]]:
        buckets: dict[tuple[str, str], list[int]] = defaultdict(list)
        for uid, unit in enumerate(units):
            buckets[variants.name_key(os.path.basename(unit[0].path))].append(uid)
        work = [
            uids for uids in buckets.values() if 1 < len(uids) <= self.options.max_variant_bucket
        ]

        def compare_bucket(uids: list[int]) -> dict[tuple[int, int], variants.PairEvidence]:
            heads: dict[int, bytes] = {}

            def head(uid: int) -> bytes:
                if uid not in heads:
                    heads[uid] = variants.read_head(units[uid][0].path)
                return heads[uid]

            found: dict[tuple[int, int], variants.PairEvidence] = {}
            ordered = sorted(uids, key=lambda u: units[u][0].size)
            for i, a in enumerate(ordered):
                fa = units[a][0]
                for b in ordered[i + 1 :]:
                    cancel.raise_if_cancelled()
                    fb = units[b][0]
                    ev = variants.compare(
                        fa.path, fa.size, fb.path, fb.size, head(a), head(b), cancel
                    )
                    if ev is not None:
                        found[(a, b)] = ev
            return found

        pairs: dict[tuple[int, int], variants.PairEvidence] = {}
        for _, found in self._parallel(
            work,
            compare_bucket,
            Stage.VARIANTS,
            cancel,
            emit,
            result,
            key=lambda uids: units[uids[0]][0].path,
        ):
            pairs.update(found)

        parent = {u: u for pair in pairs for u in pair}

        def find(u: int) -> int:
            while parent[u] != u:
                parent[u] = parent[parent[u]]
                u = parent[u]
            return u

        for a, b in pairs:
            parent[find(a)] = find(b)
        comps: dict[int, list[int]] = defaultdict(list)
        for u in parent:
            comps[find(u)].append(u)
        out = []
        for comp in comps.values():
            members = set(comp)
            ev = {p: e for p, e in pairs.items() if p[0] in members}
            out.append((sorted(comp), ev))
        return out

    def _validate(
        self,
        groups: list[DuplicateGroup],
        units: list[list[FileEntry]],
        components: list[tuple[list[int], dict[tuple[int, int], variants.PairEvidence]]],
        cache: dict[str, CachedFile],
        cancel: CancelToken,
        emit: _Throttle,
        result: ScanResult,
    ) -> None:
        reps: dict[int, FileEntry] = {}
        for g in groups:
            for m in g.members:
                reps.setdefault(m.content_id, m.entry)

        verdicts: dict[int, ValidationResult] = {}
        todo: list[tuple[int, FileEntry]] = []
        for uid, f in reps.items():
            c = cache.get(f.path)
            if (
                c is not None
                and c.validation is not None
                and c.matches(f.size, f.mtime_ns)
                and c.validation.version == validator_version(f.path, self.options.mode)
            ):
                verdicts[uid] = c.validation
                result.stats.cache_hits += 1
            else:
                todo.append((uid, f))

        if todo:
            total = len(todo)
            emit(Progress(Stage.VALIDATE, 0, total), force=True)
            by_path = {f.path: uid for uid, f in todo}
            workers = max(1, min(4, self.options.workers))
            done = 0
            results = validate_many(
                (f.path for _uid, f in todo),
                mode=self.options.mode,
                timeout=self.options.validation_timeout,
                max_workers=workers,
                max_tasks_per_child=32,
            )
            try:
                for path, verdict in results:
                    cancel.raise_if_cancelled()
                    content_id = by_path.get(str(path))
                    if content_id is None:
                        content_id = by_path.get(os.path.abspath(path))
                    if content_id is None:
                        result.errors.append((str(path), "validation result had no matching file"))
                        continue
                    verdicts[content_id] = verdict
                    result.stats.validated += 1
                    done += 1
                    emit(Progress(Stage.VALIDATE, done, total, str(path)))
            finally:
                results.close()
            for uid, f in todo:
                if uid not in verdicts:
                    verdicts[uid] = ValidationResult(
                        Status.ERROR,
                        "pool",
                        "validation produced no result",
                        validator_version(f.path, self.options.mode),
                        ("validation produced no result",),
                    )
            emit(Progress(Stage.VALIDATE, total, total), force=True)
        if self.catalog is not None and todo:
            self.catalog.store_validations(
                (f.path, f.size, f.mtime_ns, verdicts[uid]) for uid, f in todo if uid in verdicts
            )

        # Relative evidence from siblings can only make a verdict worse.
        relative: dict[int, list[ValidationResult]] = defaultdict(list)
        prefix_of: dict[int, set[int]] = defaultdict(set)
        for _, evidence in components:
            for (a, b), ev in evidence.items():
                va, vb = verdicts.get(a), verdicts.get(b)
                name_b = os.path.basename(units[b][0].path)
                name_a = os.path.basename(units[a][0].path)
                if ev.relation is variants.Relation.TRUNCATED:
                    prefix_of[a].add(b)
                    if va is None or vb is None or vb.status.rank >= va.status.rank:
                        relative[a].append(
                            ValidationResult(
                                Status.CORRUPT, "compare", f"Truncated copy of {name_b}"
                            )
                        )
                elif ev.zeroed_a and ev.zeroed_a == ev.diff_blocks:
                    relative[a].append(
                        ValidationResult(
                            Status.CORRUPT,
                            "compare",
                            f"{ev.zeroed_a} blocks zero-filled where {name_b} has data",
                        )
                    )
                elif ev.zeroed_b and ev.zeroed_b == ev.diff_blocks:
                    relative[b].append(
                        ValidationResult(
                            Status.CORRUPT,
                            "compare",
                            f"{ev.zeroed_b} blocks zero-filled where {name_a} has data",
                        )
                    )

        for g in groups:
            _apply_copy_comparison(g, verdicts, relative, prefix_of)

        for g in groups:
            for m in g.members:
                found = [v for v in (verdicts.get(m.content_id),) if v] + relative[m.content_id]
                if found:
                    m.validation = ValidationResult.worst(found)
                m.prefix_of = prefix_of.get(m.content_id, set())


def _apply_copy_comparison(
    group: DuplicateGroup,
    verdicts: dict[int, ValidationResult],
    relative: dict[int, list[ValidationResult]],
    prefix_of: dict[int, set[int]],
) -> None:
    """Majority vote, 64 KiB block diffs, and image similarity across a variant group."""
    if group.kind is not GroupKind.VARIANT or len(group.members) < 2:
        return
    paths = [m.entry.path for m in group.members]
    content_of = {m.entry.path: m.content_id for m in group.members}
    statuses = {
        m.entry.path: verdicts[m.content_id].status
        for m in group.members
        if m.content_id in verdicts
    }
    try:
        findings = compare_copies(paths, statuses=statuses)
    except OSError:
        return
    for finding in findings:
        content = content_of.get(finding.path)
        if content is None:
            continue
        if finding.truncated_of:
            other = content_of.get(finding.truncated_of)
            if other is not None:
                prefix_of[content].add(other)
            name = os.path.basename(finding.truncated_of)
            relative[content].append(
                ValidationResult(
                    Status.CORRUPT,
                    "compare",
                    f"Truncated copy of {name}",
                    evidence=finding.evidence,
                )
            )
        if finding.zero_or_pattern_chunks:
            n = len(finding.zero_or_pattern_chunks)
            relative[content].append(
                ValidationResult(
                    Status.CORRUPT,
                    "compare",
                    f"{n} blocks zero-filled or repetitive where a sibling has data",
                    evidence=finding.evidence,
                )
            )
        if finding.minority_chunks:
            n = len(finding.minority_chunks)
            relative[content].append(
                ValidationResult(
                    Status.SUSPECT,
                    "compare",
                    f"Disagrees with the majority of copies in {n} blocks",
                    evidence=finding.evidence,
                )
            )
        if finding.image_decode_failed:
            relative[content].append(
                ValidationResult(
                    Status.CORRUPT,
                    "compare",
                    "Image decode failed while another copy was compared",
                    evidence=finding.evidence,
                )
            )
        if finding.image_band_damage:
            relative[content].append(
                ValidationResult(
                    Status.SUSPECT,
                    "compare",
                    "Image has a uniform gray or black band along the bottom",
                    evidence=finding.evidence,
                )
            )
        if finding.garbage_appended:
            relative[content].append(
                ValidationResult(
                    Status.CORRUPT,
                    "compare",
                    "Trailing bytes after a valid shorter copy",
                    evidence=finding.evidence,
                )
            )
