"""Sniffing, mismatch evidence, and a few format-specific messages."""

from __future__ import annotations

from pathlib import Path

from file_analyzer.core.validate.base import Mode, Status
from file_analyzer.core.validate.registry import validate_file
from file_analyzer.core.validate.schema import VALIDATION_SCHEMA_SQL, validation_row


def test_extension_mismatch_is_suspect(tmp_path: Path) -> None:
    from PIL import Image

    image = Image.new("RGB", (24, 24), (30, 60, 90))
    path = tmp_path / "photo.txt"
    image.save(path, format="JPEG")
    result = validate_file(path, Mode.QUICK)
    assert result.status is Status.SUSPECT
    assert any("does not match sniffed type jpeg" in line for line in result.evidence)


def test_missing_jpeg_eoi_is_corrupt(tmp_path: Path) -> None:
    from PIL import Image

    image = Image.new("RGB", (24, 24), (30, 60, 90))
    path = tmp_path / "photo.jpg"
    image.save(path, format="JPEG")
    data = path.read_bytes()
    index = data.rfind(b"\xff\xd9")
    path.write_bytes(data[:index])
    result = validate_file(path, Mode.QUICK)
    assert result.status is Status.CORRUPT
    assert any("EOI" in line for line in result.evidence)


def test_unreadable_file_is_corrupt(tmp_path: Path) -> None:
    missing = tmp_path / "nope.bin"
    result = validate_file(missing, Mode.QUICK)
    assert result.status is Status.CORRUPT
    assert any("unreadable" in line for line in result.evidence)


def test_whole_file_zero_is_corrupt(tmp_path: Path) -> None:
    path = tmp_path / "empty.jpg"
    path.write_bytes(b"\x00" * 64)
    result = validate_file(path, Mode.QUICK)
    assert result.status is Status.CORRUPT
    assert any("zero-filled" in line for line in result.evidence)


def test_schema_round_trip(tmp_path: Path) -> None:
    path = tmp_path / "note.json"
    path.write_text('{"a": 1}\n')
    result = validate_file(path, Mode.DEEP)
    assert result.status is Status.OK
    row = validation_row(7, result, checked_at="2026-01-01T00:00:00+00:00")
    assert "CREATE TABLE IF NOT EXISTS validation" in VALIDATION_SCHEMA_SQL
    assert "details_json" in VALIDATION_SCHEMA_SQL
    assert row["file_id"] == 7
    assert row["status"] == "ok"
    assert row["validator"]
    assert isinstance(row["details_json"], str)
