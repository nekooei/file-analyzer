"""Copy comparison: prefixes, block diffs, majority, and image bands."""

from __future__ import annotations

import hashlib
import io
from pathlib import Path

from file_analyzer.core.validate.base import Status
from file_analyzer.core.validate.compare import compare_copies


def _sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def test_truncated_prefix_uses_precomputed_hashes(tmp_path: Path) -> None:
    payload = b"abcdefghijklmnopqrstuvwxyz" * 100
    short = tmp_path / "short.bin"
    full = tmp_path / "full.bin"
    short.write_bytes(payload[:80])
    full.write_bytes(payload)
    hashes = {
        str(short): {80: _sha(payload[:80])},
        str(full): {80: _sha(payload[:80])},
    }
    findings = compare_copies([short, full], prefix_hashes=hashes, block_size=32)
    by_path = {item.path: item for item in findings}
    assert by_path[str(short)].truncated_of == str(full)
    assert any("truncated prefix" in line for line in by_path[str(short)].evidence)
    assert by_path[str(full)].truncated_of is None


def test_garbage_appended_does_not_blame_the_short_copy(tmp_path: Path) -> None:
    good = b"healthy-prefix-content"
    short = tmp_path / "a.bin"
    long = tmp_path / "b.bin"
    short.write_bytes(good)
    long.write_bytes(good + b"\xff" * 40)
    findings = compare_copies(
        [short, long],
        block_size=16,
        statuses={str(short): Status.OK, str(long): Status.CORRUPT},
    )
    by_path = {item.path: item for item in findings}
    assert by_path[str(short)].truncated_of is None
    assert by_path[str(long)].garbage_appended is True


def test_zero_block_is_blamed_on_the_pattern_copy(tmp_path: Path) -> None:
    block = 64
    base = bytes((index % 251) + 1 for index in range(block * 4))
    damaged = bytearray(base)
    damaged[block : block * 2] = b"\x00" * block
    good = tmp_path / "good.bin"
    bad = tmp_path / "bad.bin"
    good.write_bytes(base)
    bad.write_bytes(damaged)
    findings = compare_copies([good, bad], block_size=block)
    by_path = {item.path: item for item in findings}
    assert by_path[str(bad)].zero_or_pattern_chunks == (1,)
    assert by_path[str(good)].zero_or_pattern_chunks == ()


def test_majority_vote_flags_the_odd_copy(tmp_path: Path) -> None:
    block = 32
    common = b"A" * block + b"B" * block + b"C" * block
    odd = b"A" * block + b"Z" * block + b"C" * block
    paths = []
    for index, data in enumerate((common, common, odd)):
        path = tmp_path / f"c{index}.bin"
        path.write_bytes(data)
        paths.append(path)
    findings = compare_copies(paths, block_size=block)
    by_name = {Path(item.path).name: item for item in findings}
    assert by_name["c2.bin"].minority_chunks == (1,)
    assert by_name["c0.bin"].majority_agree is True
    assert by_name["c1.bin"].majority_agree is True
    assert by_name["c2.bin"].majority_agree is False


def test_image_bottom_band_is_the_damaged_copy(tmp_path: Path) -> None:
    from PIL import Image

    clean = Image.new("RGB", (32, 40))
    pixels = clean.load()
    assert pixels is not None
    for y in range(40):
        for x in range(32):
            pixels[x, y] = ((x * 7) % 200 + 10, (y * 3) % 180 + 20, 90)
    damaged = clean.copy()
    band = damaged.load()
    assert band is not None
    for y in range(32, 40):
        for x in range(32):
            band[x, y] = (0, 0, 0)
    good = tmp_path / "good.png"
    bad = tmp_path / "bad.png"
    clean.save(good, format="PNG")
    damaged.save(bad, format="PNG")
    findings = compare_copies([good, bad], block_size=64)
    by_name = {Path(item.path).name: item for item in findings}
    assert by_name["bad.png"].image_band_damage is True
    assert by_name["good.png"].image_band_damage is False


def test_failed_image_decode_is_flagged(tmp_path: Path) -> None:
    from PIL import Image

    image = Image.new("RGB", (16, 16), (20, 40, 60))
    good = tmp_path / "ok.jpg"
    bad = tmp_path / "cut.jpg"
    handle = io.BytesIO()
    image.save(handle, format="JPEG")
    data = handle.getvalue()
    good.write_bytes(data)
    bad.write_bytes(data[:24])
    findings = compare_copies([good, bad], block_size=16)
    by_name = {Path(item.path).name: item for item in findings}
    assert by_name["cut.jpg"].image_decode_failed is True
    assert by_name["ok.jpg"].image_decode_failed is False
