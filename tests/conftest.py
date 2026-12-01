from __future__ import annotations

import io
import os
import random
import zipfile
from pathlib import Path

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")


def make_jpeg(size: tuple[int, int] = (64, 48), seed: int = 0) -> bytes:
    from PIL import Image

    im = Image.new("RGB", size)
    im.putdata(
        [
            ((x * 7 + seed) % 256, (y * 5) % 256, (x * y + seed) % 256)
            for y in range(size[1])
            for x in range(size[0])
        ]
    )
    buf = io.BytesIO()
    im.save(buf, "JPEG", quality=90)
    return buf.getvalue()


def make_png(size: tuple[int, int] = (32, 32), seed: int = 0) -> bytes:
    from PIL import Image

    im = Image.new("RGB", size, ((seed * 40) % 256, 100, 200))
    buf = io.BytesIO()
    im.save(buf, "PNG")
    return buf.getvalue()


def make_zip(members: dict[str, bytes] | None = None) -> bytes:
    members = members or {"a.txt": b"hello " * 500, "b.txt": b"world " * 500}
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
        for name, data in members.items():
            zf.writestr(name, data)
    return buf.getvalue()


def make_docx() -> bytes:
    return make_zip(
        {
            "[Content_Types].xml": b"<?xml version='1.0'?><Types/>",
            "word/document.xml": b"<w:document/>" * 50,
        }
    )


def make_pdf() -> bytes:
    return (
        b"%PDF-1.4\n1 0 obj<</Type/Catalog/Pages 2 0 R>>endobj\n"
        b"2 0 obj<</Type/Pages/Kids[]/Count 0>>endobj\n"
        b"xref\n0 3\n0000000000 65535 f \n0000000009 00000 n \n0000000052 00000 n \n"
        b"trailer<</Size 3/Root 1 0 R>>\nstartxref\n95\n%%EOF\n"
    )


def write(path: Path, data: bytes) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)
    return path


@pytest.fixture
def corpus(tmp_path: Path) -> Path:
    return build_corpus(tmp_path / "drive")


def build_corpus(root: Path) -> Path:
    """A small tree with exact duplicates, damaged copies and unrelated files."""
    photo = make_jpeg((256, 192), seed=1)
    doc = make_pdf()
    # Exact duplicate group of three.
    write(root / "Photos" / "beach.jpg", photo)
    write(root / "Backup" / "beach.jpg", photo)
    write(root / "Downloads" / "beach (1).jpg", photo)
    # Truncated copy of the same photo with a copy-style name -> variant group.
    write(root / "Old" / "beach - Copy.jpg", photo[: len(photo) // 2])
    # Same-size copy of a PDF where the tail got zero-filled.
    big_pdf = doc + b"%" + random.Random(1).randbytes(200_000) + b"\n" + doc[-30:]
    write(root / "Docs" / "report.pdf", big_pdf)
    damaged = bytearray(big_pdf)
    damaged[8192:16384] = b"\x00" * 8192
    damaged[-200:] = b"\x00" * 200
    write(root / "USB" / "report.pdf", bytes(damaged))
    # Exact duplicates that are both corrupt (all zero).
    write(root / "a" / "zeros.bin", b"\x00" * 5000)
    write(root / "b" / "zeros.bin", b"\x00" * 5000)
    # Unrelated files that share a name but nothing else.
    write(root / "cam1" / "IMG_0001.jpg", make_jpeg(seed=3))
    write(root / "cam2" / "IMG_0001.jpg", make_jpeg((80, 60), seed=9))
    # Empty files.
    write(root / "empty1.txt", b"")
    write(root / "x" / "empty1.txt", b"")
    return root
