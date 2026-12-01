"""Run the scan pipeline on a tree and print throughput numbers."""

from __future__ import annotations

import argparse
import resource
import sys
from pathlib import Path

from file_analyzer.core.platform.win.media_type import default_workers, detect_media_type
from file_analyzer.core.scanner.pipeline import ScanOptions, ScanPipeline


def peak_rss_bytes() -> int:
    rss = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
    if sys.platform == "darwin":
        return int(rss)
    return int(rss) * 1024


def database_size(path: Path) -> int:
    total = 0
    for candidate in (path, Path(str(path) + "-wal"), Path(str(path) + "-shm")):
        if candidate.is_file():
            total += candidate.stat().st_size
    return total


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Benchmark the headless scan pipeline")
    parser.add_argument("path", type=Path)
    parser.add_argument("--db", type=Path, default=None)
    parser.add_argument("--workers", type=int, default=None)
    parser.add_argument("--media", choices=("hdd", "ssd", "unknown"), default=None)
    parser.add_argument("--exclude", action="append", default=[])
    args = parser.parse_args(argv)
    root = args.path.resolve()
    if not root.exists():
        print(f"path does not exist: {root}", file=sys.stderr)
        return 2
    database = args.db
    if database is None:
        database = root.parent / f"{root.name}.catalog.db"
    media = detect_media_type(str(root))
    workers = args.workers if args.workers is not None else default_workers(args.media or media)
    options = ScanOptions(
        roots=(str(root),),
        db_path=str(database),
        exclusions=tuple(args.exclude),
        workers_per_disk=args.workers,
        media_override=args.media,
    )
    result = ScanPipeline(options).run()
    enum_rate = result.files / result.enumerate_seconds if result.enumerate_seconds > 0 else 0.0
    hash_mb = 0.0
    if result.hash_seconds > 0:
        hash_mb = (result.bytes_hashed / (1024 * 1024)) / result.hash_seconds
    print(f"enumerate_files_per_s={enum_rate:.1f}")
    print(f"hash_mb_per_s={hash_mb:.2f}")
    print(f"db_bytes={database_size(database)}")
    print(f"peak_rss_bytes={peak_rss_bytes()}")
    print(f"files={result.files}")
    print(f"files_hashed={result.files_hashed}")
    print(f"bytes_hashed={result.bytes_hashed}")
    print(f"hashes_reused={result.hashes_reused}")
    print(f"exact_groups={result.exact_groups}")
    print(f"variant_groups={result.variant_groups}")
    print(f"errors={result.errors}")
    print(f"elapsed_s={result.total_seconds:.3f}")
    print(f"enumerate_s={result.enumerate_seconds:.3f}")
    print(f"hash_s={result.hash_seconds:.3f}")
    print(f"status={result.status}")
    print(f"media_detected={media}")
    print(f"media_used={args.media or media}")
    print(f"workers={workers}")
    return 0 if result.status == "completed" else 1


if __name__ == "__main__":
    sys.exit(main())
