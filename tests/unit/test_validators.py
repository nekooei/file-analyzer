from __future__ import annotations

from pathlib import Path

import pytest

from conftest import make_docx, make_jpeg, make_pdf, make_png, make_zip, write
from file_analyzer.core.models import Status
from file_analyzer.core.validate import validate_file

GOOD = {
    "photo.jpg": make_jpeg,
    "pic.png": make_png,
    "archive.zip": make_zip,
    "letter.docx": make_docx,
    "paper.pdf": make_pdf,
}


@pytest.mark.parametrize("name", sorted(GOOD))
def test_good_files_are_ok(tmp_path: Path, name: str) -> None:
    # False positives are the costly mistake: they could make us discard the good copy.
    p = write(tmp_path / name, GOOD[name]())
    assert validate_file(str(p)).status is Status.OK


@pytest.mark.parametrize("name", sorted(GOOD))
@pytest.mark.parametrize("fraction", [0.1, 0.5, 0.9])
def test_truncated_files_are_corrupt(tmp_path: Path, name: str, fraction: float) -> None:
    data = GOOD[name]()
    p = write(tmp_path / name, data[: int(len(data) * fraction)])
    assert validate_file(str(p)).status is Status.CORRUPT


@pytest.mark.parametrize("name", sorted(GOOD))
def test_zero_filled_files_are_corrupt(tmp_path: Path, name: str) -> None:
    data = GOOD[name]()
    p = write(tmp_path / name, b"\x00" * len(data))
    r = validate_file(str(p))
    assert r.status is Status.CORRUPT
    assert "zero" in r.detail


def test_empty_known_type_is_corrupt(tmp_path: Path) -> None:
    p = write(tmp_path / "x.jpg", b"")
    assert validate_file(str(p)).status is Status.CORRUPT


def test_empty_unknown_type_is_suspect(tmp_path: Path) -> None:
    p = write(tmp_path / "x.dat", b"")
    assert validate_file(str(p)).status is Status.SUSPECT


def test_unknown_type_is_unsupported(tmp_path: Path) -> None:
    p = write(tmp_path / "notes.dat", b"hello")
    assert validate_file(str(p)).status is Status.UNSUPPORTED


def test_plain_text_is_ok(tmp_path: Path) -> None:
    p = write(tmp_path / "notes.txt", b"hello")
    assert validate_file(str(p)).status is Status.OK


def test_wrong_header_is_corrupt(tmp_path: Path) -> None:
    p = write(tmp_path / "fake.png", b"this is not a png at all" * 10)
    r = validate_file(str(p))
    assert r.status is Status.CORRUPT
    assert "signature" in r.detail


def test_zip_crc_mismatch_detected(tmp_path: Path) -> None:
    data = bytearray(make_zip({"a.bin": bytes(range(256)) * 64}))
    # Flip a byte inside the stored member data (after the 30-byte local header + name).
    data[40] ^= 0xFF
    p = write(tmp_path / "bad.zip", bytes(data))
    assert validate_file(str(p)).status is Status.CORRUPT


def test_docx_without_content_types_is_corrupt(tmp_path: Path) -> None:
    p = write(tmp_path / "bad.docx", make_zip({"word/document.xml": b"<x/>"}))
    r = validate_file(str(p))
    assert r.status is Status.CORRUPT
    assert "Content_Types" in r.detail


def test_jpeg_body_damage_detected(tmp_path: Path) -> None:
    data = bytearray(make_jpeg((256, 256), seed=5))
    # Overwrite the middle of the entropy-coded data with zeros, keeping the size.
    mid = len(data) // 2
    data[mid : mid + 4096] = b"\x00" * 4096
    data[-2:] = b"\x00\x00"
    p = write(tmp_path / "damaged.jpg", bytes(data))
    assert validate_file(str(p)).status in (Status.CORRUPT, Status.SUSPECT)


def test_missing_file_is_error(tmp_path: Path) -> None:
    assert validate_file(str(tmp_path / "nope.jpg"), 10).status is Status.ERROR
