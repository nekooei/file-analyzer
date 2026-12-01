from __future__ import annotations

import importlib.util
import json
import sys
from collections import defaultdict
from pathlib import Path
from types import ModuleType

from file_analyzer.core.scanner.pipeline import ScanOptions, ScanPipeline, ScanProgress
from file_analyzer.core.store.db import connect


def _load_generator() -> ModuleType:
    path = Path(__file__).resolve().parents[2] / "tools" / "gen_corpus.py"
    spec = importlib.util.spec_from_file_location("gen_corpus", path)
    if spec is None or spec.loader is None:
        raise RuntimeError(f"cannot load corpus generator from {path}")
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


_generator = _load_generator()
generate = _generator.generate
Manifest = _generator.Manifest


def _rel_groups(
    database: Path, root: Path
) -> tuple[set[frozenset[str]], set[frozenset[str]], dict[str, str]]:
    conn = connect(database)
    try:
        rows = conn.execute(
            """
            SELECT g.kind, g.key, f.path, m.reason
            FROM dup_group AS g
            JOIN dup_member AS m ON m.group_id = g.id
            JOIN file AS f ON f.id = m.file_id
            """
        ).fetchall()
    finally:
        conn.close()
    exact: dict[str, set[str]] = defaultdict(set)
    variants: dict[str, set[str]] = defaultdict(set)
    reasons: dict[str, str] = {}
    for kind, key, path, reason in rows:
        rel = Path(str(path)).resolve().relative_to(root.resolve()).as_posix()
        if kind == "exact":
            exact[str(key)].add(rel)
        elif str(key).startswith("name:"):
            variants[str(key)].add(rel)
            reasons[rel] = str(reason or "")
    return (
        {frozenset(paths) for paths in exact.values()},
        {frozenset(paths) for paths in variants.values()},
        reasons,
    )


def _assert_matches(database: Path, root: Path, manifest: Manifest) -> None:
    exact, variants, reasons = _rel_groups(database, root)
    assert exact == {frozenset(group) for group in manifest["exact"]}
    assert variants == {frozenset(group["paths"]) for group in manifest["variants"]}
    for group in manifest["variants"]:
        for rel in group["truncated"]:
            assert "truncated" in reasons[rel]
        for rel in group["zero_filled"]:
            assert "zero-filled" in reasons[rel]
    for pair in manifest["hardlink_only"]:
        assert frozenset(pair) not in exact
        assert all(path not in member for member in exact for path in pair)
    conn = connect(database)
    try:
        zeros = conn.execute("SELECT partial_hash, full_hash FROM file WHERE size = 0").fetchall()
        assert len(zeros) == len(manifest["zero_byte"])
        assert all(row[0] is None and row[1] is None for row in zeros)
        assert conn.execute("SELECT COUNT(*) FROM file").fetchone()[0] == manifest["file_count"]
    finally:
        conn.close()


def test_corpus_scan_cache_and_resume(tmp_path: Path) -> None:
    root = tmp_path / "corpus"
    manifest = generate(root, files=2500, dup_ratio=0.2, variant_ratio=0.08, seed=7)
    assert manifest["file_count"] >= 2500
    assert manifest["exact"]
    assert manifest["variants"]
    assert manifest["hardlink_only"]
    assert manifest["zero_byte"]
    written = root.parent / "corpus.manifest.json"
    written.write_text(json.dumps(manifest), encoding="utf-8")

    database = tmp_path / "catalog.db"
    options = ScanOptions(roots=(str(root),), db_path=str(database), progress_interval_s=0.05)
    first = ScanPipeline(options).run()
    assert first.status == "completed"
    assert first.files == manifest["file_count"]
    assert first.files_hashed > 0
    _assert_matches(database, root, manifest)

    second = ScanPipeline(options).run()
    assert second.status == "completed"
    assert second.files_hashed == 0
    assert second.bytes_hashed == 0
    assert second.bytes_inspected == 0
    assert second.hashes_reused > 0
    _assert_matches(database, root, manifest)

    resume_db = tmp_path / "resume.db"
    resume_options = ScanOptions(roots=(str(root),), db_path=str(resume_db), progress_interval_s=0)
    pipe = ScanPipeline(resume_options)

    def cancel_early(progress: ScanProgress) -> None:
        if progress.stage == "enumerate" and progress.files_seen >= 400:
            pipe.cancel()

    mid = pipe.run(cancel_early)
    assert mid.status == "cancelled"
    assert 0 < mid.files < manifest["file_count"]
    done = ScanPipeline(resume_options).resume()
    assert done.status == "completed"
    assert done.files == manifest["file_count"]
    _assert_matches(resume_db, root, manifest)
