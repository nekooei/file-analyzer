from __future__ import annotations

import os
from pathlib import Path

import blake3
import pytest
import xxhash

from file_analyzer.core.scanner.hashing import (
    MIDDLE_THRESHOLD,
    PARTIAL_BYTES,
    HashJob,
    HashOutcome,
    full_hash,
    hash_jobs,
    partial_hash,
    partial_regions,
    prefix_hash,
    workers_for_disk,
)


def test_partial_regions_include_middle_past_one_gib() -> None:
    small = partial_regions(100)
    assert small == [(0, 100)]
    medium = partial_regions(PARTIAL_BYTES + 10)
    assert medium[0] == (0, PARTIAL_BYTES)
    assert medium[-1] == (10, PARTIAL_BYTES + 10)
    huge = partial_regions(2 * MIDDLE_THRESHOLD)
    assert len(huge) == 3
    assert huge[0] == (0, PARTIAL_BYTES)
    assert huge[-1][1] == 2 * MIDDLE_THRESHOLD


def test_partial_full_and_prefix_match_reference(tmp_path: Path) -> None:
    data = bytes((index * 17) % 251 for index in range(200_000))
    path = tmp_path / "blob.bin"
    path.write_bytes(data)
    digest, read = partial_hash(str(path))
    expect = xxhash.xxh3_64()
    expect.update(data[:PARTIAL_BYTES])
    expect.update(data[-PARTIAL_BYTES:])
    assert digest == expect.digest()
    assert read == PARTIAL_BYTES * 2

    lowered, _ = partial_hash(str(path), middle_after=1000, chunk=64)
    manual = xxhash.xxh3_64()
    for start, end in partial_regions(len(data), chunk=64, middle_after=1000):
        manual.update(data[start:end])
    assert lowered == manual.digest()

    full, nbytes = full_hash(str(path), chunk_size=1024)
    assert full == blake3.blake3(data).digest()
    assert nbytes == len(data)
    prefix, prefix_n = prefix_hash(str(path), 50, chunk_size=7)
    assert prefix == blake3.blake3(data[:50]).digest()
    assert prefix_n == 50
    assert prefix_hash(str(path), 0)[0] == blake3.blake3(b"").digest()


def test_hash_jobs_sorted_per_volume_and_record_errors(tmp_path: Path) -> None:
    paths = []
    for name in ("c.bin", "a.bin", "b.bin"):
        file_path = tmp_path / name
        file_path.write_bytes(b"xyz" * 20)
        paths.append(str(file_path))
    order: list[str] = []

    def spy(job: HashJob) -> HashOutcome:
        order.append(job.path)
        return HashOutcome(job.file_id, job.volume_id, job.file_ref, None, b"h", None, 3)

    jobs = [
        HashJob(file_id=index, path=path, size=60, volume_id=1, file_ref=index)
        for index, path in enumerate(paths)
    ]
    hash_jobs(jobs, workers_override=1, hasher=spy)
    assert order == sorted(paths)

    missing = HashJob(file_id=9, path=str(tmp_path / "nope"), size=4, volume_id=1, file_ref=9)
    outcome = hash_jobs([missing], workers_override=1)[0]
    assert outcome.read_error
    assert outcome.full_hash is None


def test_worker_override() -> None:
    assert workers_for_disk("/tmp", override=3) == 3
    with pytest.raises(ValueError):
        workers_for_disk("/tmp", override=0)
    if os.name != "nt":
        assert workers_for_disk("/tmp") == 2
