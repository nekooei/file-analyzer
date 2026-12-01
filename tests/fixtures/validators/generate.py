"""Build a small per-format corpus of good files and damaged variants."""

from __future__ import annotations

import bz2
import gzip
import io
import lzma
import struct
import tarfile
import wave
import zipfile
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from xml.sax.saxutils import escape

from tests.fixtures.validators.samples import sample


@dataclass(frozen=True, slots=True)
class CorpusCase:
    path: Path
    fmt: str
    variant: str
    good: bool


@dataclass(frozen=True, slots=True)
class _Spec:
    name: str
    extension: str
    build: Callable[[], bytes]
    trailer: Callable[[bytes], bytes] | None = None
    wrong_extension: str = ".bin"


def build_corpus(root: Path) -> list[CorpusCase]:
    """Write the corpus under ``root`` and return one case per file."""
    root.mkdir(parents=True, exist_ok=True)
    cases: list[CorpusCase] = []
    for spec in _specs():
        good = spec.build()
        folder = root / spec.name
        folder.mkdir()
        cases.append(_write(folder / f"good{spec.extension}", good, spec.name, "good", True))
        for fraction, label in ((0.10, "trunc_10"), (0.50, "trunc_50"), (0.90, "trunc_90")):
            damaged = _truncate(good, fraction)
            cases.append(
                _write(folder / f"{label}{spec.extension}", damaged, spec.name, label, False)
            )
        cases.append(
            _write(
                folder / f"zero_fill{spec.extension}",
                _zero_fill(good),
                spec.name,
                "zero_fill",
                False,
            )
        )
        cases.append(
            _write(
                folder / f"flip_header{spec.extension}",
                _flip_at(good, 0),
                spec.name,
                "flip_header",
                False,
            )
        )
        cases.append(
            _write(
                folder / f"flip_body{spec.extension}",
                _flip_body(good),
                spec.name,
                "flip_body",
                False,
            )
        )
        wrong_name = f"renamed{spec.wrong_extension}"
        cases.append(_write(folder / wrong_name, good, spec.name, "wrong_ext", False))
        if spec.trailer is not None:
            cases.append(
                _write(
                    folder / f"missing_trailer{spec.extension}",
                    spec.trailer(good),
                    spec.name,
                    "missing_trailer",
                    False,
                )
            )
    return cases


def _specs() -> list[_Spec]:
    return [
        _Spec("jpeg", ".jpg", _jpeg, _strip_jpeg_eoi),
        _Spec("png", ".png", _png, _strip_png_iend),
        _Spec("gif", ".gif", _gif, _strip_gif_trailer),
        _Spec("bmp", ".bmp", _bmp, None),
        _Spec("tiff", ".tif", _tiff, None),
        _Spec("webp", ".webp", _webp, None),
        _Spec("pdf", ".pdf", _pdf, _strip_pdf_eof),
        _Spec("zip", ".zip", _zip, _strip_zip_eocd),
        _Spec("docx", ".docx", lambda: _ooxml("word/document.xml", _DOCX_MAIN), _strip_zip_eocd),
        _Spec("xlsx", ".xlsx", lambda: _ooxml("xl/workbook.xml", _XLSX_MAIN), _strip_zip_eocd),
        _Spec("pptx", ".pptx", lambda: _ooxml("ppt/presentation.xml", _PPTX_MAIN), _strip_zip_eocd),
        _Spec("epub", ".epub", _epub, _strip_zip_eocd),
        _Spec("jar", ".jar", _jar, _strip_zip_eocd),
        _Spec("apk", ".apk", _apk, _strip_zip_eocd),
        _Spec("doc", ".doc", lambda: _ole("WordDocument"), None),
        _Spec("xls", ".xls", lambda: _ole("Workbook"), None),
        _Spec("ppt", ".ppt", lambda: _ole("PowerPoint Document"), None),
        _Spec("gzip", ".gz", lambda: _gzip(b"hello file analyzer " * 80), None),
        _Spec("bz2", ".bz2", lambda: bz2.compress(b"hello file analyzer " * 80), None),
        _Spec("xz", ".xz", lambda: lzma.compress(b"hello file analyzer " * 80), None),
        _Spec("tar", ".tar", _tar, None),
        _Spec("tgz", ".tgz", _tgz, None),
        _Spec("7z", ".7z", _seven, None),
        _Spec("wav", ".wav", _wav, _trim_tail),
        _Spec("mp3", ".mp3", lambda: sample("tiny.mp3"), _trim_tail),
        _Spec("flac", ".flac", lambda: sample("tiny.flac"), _trim_tail),
        _Spec("ogg", ".ogg", lambda: sample("tiny.ogg"), _trim_tail),
        _Spec("m4a", ".m4a", lambda: sample("tiny.m4a"), _trim_tail),
        _Spec("mp4", ".mp4", lambda: sample("tiny.mp4"), _trim_tail),
        _Spec("mkv", ".mkv", lambda: sample("tiny.mkv"), _trim_tail),
        _Spec("avi", ".avi", lambda: sample("tiny.avi"), _trim_tail),
        _Spec("json", ".json", lambda: b'{"ok": true, "n": 1}\n', None, wrong_extension=".png"),
        _Spec(
            "xml",
            ".xml",
            lambda: b'<?xml version="1.0"?><root>hello</root>\n',
            None,
            wrong_extension=".png",
        ),
        _Spec(
            "txt",
            ".txt",
            lambda: b"plain text file\nline two\n",
            None,
            wrong_extension=".png",
        ),
        _Spec(
            "csv",
            ".csv",
            lambda: b"name,size\nalpha,1\nbeta,2\n",
            None,
            wrong_extension=".png",
        ),
    ]


def _write(path: Path, data: bytes, fmt: str, variant: str, good: bool) -> CorpusCase:
    path.write_bytes(data)
    return CorpusCase(path, fmt, variant, good)


def _truncate(data: bytes, fraction: float) -> bytes:
    keep = max(1, int(len(data) * fraction))
    if keep >= len(data):
        keep = max(1, len(data) - 1)
    return data[:keep]


def _zero_fill(data: bytes) -> bytes:
    if len(data) < 8:
        return b"\x00" * len(data)
    length = 4096 if len(data) >= 8192 else max(32, len(data) // 3)
    length = min(length, len(data) - 1)
    best_at = 0
    best_score = -1
    step = max(1, length // 8)
    for start in range(0, len(data) - length + 1, step):
        window = data[start : start + length]
        score = sum(1 for byte in window if byte != 0)
        if score > best_score:
            best_score = score
            best_at = start
    buf = bytearray(data)
    buf[best_at : best_at + length] = b"\x00" * length
    return bytes(buf)


def _flip_at(data: bytes, index: int) -> bytes:
    buf = bytearray(data)
    buf[index] ^= 0xFF
    return bytes(buf)


def _flip_body(data: bytes) -> bytes:
    if len(data) < 2:
        return _flip_at(data, 0)
    index = min(len(data) - 1, max(1, (len(data) * 4) // 5))
    while index > 1 and data[index] == 0:
        index -= 1
    return _flip_at(data, index)


def _trim_tail(data: bytes) -> bytes:
    drop = min(32, max(1, len(data) // 20))
    return data[:-drop]


def _image_bytes(fmt: str) -> bytes:
    from PIL import Image

    image = Image.new("RGB", (96, 96))
    pixels = image.load()
    assert pixels is not None
    for y in range(96):
        for x in range(96):
            pixels[x, y] = ((x * 3) % 200 + 20, (y * 5) % 180 + 30, (x * 2 + y) % 160 + 40)
    handle = io.BytesIO()
    image.save(handle, format=fmt)
    return handle.getvalue()


def _jpeg() -> bytes:
    return _image_bytes("JPEG")


def _png() -> bytes:
    return _image_bytes("PNG")


def _gif() -> bytes:
    return _image_bytes("GIF")


def _bmp() -> bytes:
    return _image_bytes("BMP")


def _tiff() -> bytes:
    return _image_bytes("TIFF")


def _webp() -> bytes:
    return _image_bytes("WEBP")


def _pdf() -> bytes:
    import pikepdf

    pdf = pikepdf.new()
    page = pdf.add_blank_page(page_size=(240, 240))
    stream = b"BT /F1 18 Tf 40 120 Td (File Analyzer) Tj ET\n" * 12
    page.contents_add(stream)
    handle = io.BytesIO()
    pdf.save(handle)
    return handle.getvalue()


def _zip() -> bytes:
    handle = io.BytesIO()
    with zipfile.ZipFile(handle, "w") as archive:
        archive.writestr("hello.txt", "hello file analyzer\n")
        archive.writestr("notes/readme.txt", "second member\n")
    return handle.getvalue()


def _ooxml(main_part: str, main_xml: str) -> bytes:
    content_types = f"""<?xml version="1.0" encoding="UTF-8" standalone="yes"?>
<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">
  <Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>
  <Default Extension="xml" ContentType="application/xml"/>
  <Override PartName="/{escape(main_part)}" ContentType="application/octet-stream"/>
</Types>
"""
    rel_type = "http://schemas.openxmlformats.org/officeDocument/2006/relationships/officeDocument"
    rels = f"""<?xml version="1.0" encoding="UTF-8" standalone="yes"?>
<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">
  <Relationship Id="rId1" Type="{rel_type}" Target="{escape(main_part)}"/>
</Relationships>
"""
    handle = io.BytesIO()
    with zipfile.ZipFile(handle, "w") as archive:
        archive.writestr("[Content_Types].xml", content_types)
        archive.writestr("_rels/.rels", rels)
        archive.writestr(main_part, main_xml)
    return handle.getvalue()


_DOCX_MAIN = """<?xml version="1.0" encoding="UTF-8" standalone="yes"?>
<w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main">
  <w:body><w:p><w:r><w:t>Hello</w:t></w:r></w:p></w:body>
</w:document>
"""

_XLSX_MAIN = """<?xml version="1.0" encoding="UTF-8" standalone="yes"?>
<workbook xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">
  <sheets><sheet name="Sheet1" sheetId="1" r:id="rId1"
    xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships"/></sheets>
</workbook>
"""

_PPTX_MAIN = """<?xml version="1.0" encoding="UTF-8" standalone="yes"?>
<p:presentation xmlns:p="http://schemas.openxmlformats.org/presentationml/2006/main">
  <p:sldIdLst/>
</p:presentation>
"""


def _epub() -> bytes:
    container = """<?xml version="1.0" encoding="UTF-8"?>
<container version="1.0" xmlns="urn:oasis:names:tc:opendocument:xmlns:container">
  <rootfiles>
    <rootfile full-path="OEBPS/content.opf" media-type="application/oebps-package+xml"/>
  </rootfiles>
</container>
"""
    handle = io.BytesIO()
    with zipfile.ZipFile(handle, "w") as archive:
        archive.writestr("mimetype", "application/epub+zip")
        archive.writestr("META-INF/container.xml", container)
        archive.writestr("OEBPS/content.opf", "<package><metadata/></package>")
    return handle.getvalue()


def _jar() -> bytes:
    handle = io.BytesIO()
    with zipfile.ZipFile(handle, "w") as archive:
        archive.writestr(
            "META-INF/MANIFEST.MF", "Manifest-Version: 1.0\nCreated-By: file-analyzer\n"
        )
        archive.writestr("Hello.txt", "hello\n")
    return handle.getvalue()


def _apk() -> bytes:
    manifest = """<?xml version="1.0" encoding="UTF-8"?>
<manifest xmlns:android="http://schemas.android.com/apk/res/android" package="example.app">
  <application android:label="Example"/>
</manifest>
"""
    handle = io.BytesIO()
    with zipfile.ZipFile(handle, "w") as archive:
        archive.writestr("AndroidManifest.xml", manifest)
        archive.writestr("classes.dex", b"dex\n" + b"\x01" * 64)
    return handle.getvalue()


def _ole(stream_name: str) -> bytes:
    payload = bytes((index % 251) + 1 for index in range(12288))
    sector = 512
    if len(payload) % sector:
        payload += b"\x01" * (sector - len(payload) % sector)
    data_sectors = len(payload) // sector
    fat = [0xFFFFFFFF] * 128
    fat[0] = 0xFFFFFFFD
    fat[1] = 0xFFFFFFFE
    data_start = 2
    for index in range(data_sectors):
        sec = data_start + index
        fat[sec] = sec + 1 if index < data_sectors - 1 else 0xFFFFFFFE
    fat_bytes = b"".join(struct.pack("<I", value) for value in fat)

    def entry(name: str, obj_type: int, start: int, size: int, child: int = 0xFFFFFFFF) -> bytes:
        raw = bytearray(128)
        encoded = (name + "\x00").encode("utf-16le")
        raw[: len(encoded)] = encoded
        raw[64:66] = struct.pack("<H", len(encoded))
        raw[66] = obj_type
        raw[67] = 1
        raw[68:80] = b"\xff\xff\xff\xff" * 3
        raw[76:80] = struct.pack("<I", child)
        raw[116:120] = struct.pack("<I", start)
        raw[120:124] = struct.pack("<I", size)
        return bytes(raw)

    directory = (
        entry("Root Entry", 5, 0xFFFFFFFE, 0, child=1)
        + entry(stream_name, 2, data_start, len(payload))
        + bytes(128)
        + bytes(128)
    )
    header = bytearray(512)
    header[0:8] = bytes.fromhex("D0CF11E0A1B11AE1")
    header[0x18:0x1C] = struct.pack("<HH", 0x003E, 3)
    header[0x1C:0x22] = struct.pack("<HHH", 0xFFFE, 9, 6)
    header[0x2C:0x30] = struct.pack("<I", 1)
    header[0x30:0x34] = struct.pack("<I", 1)
    header[0x38:0x40] = struct.pack("<II", 4096, 0xFFFFFFFE)
    header[0x44:0x4C] = struct.pack("<II", 0xFFFFFFFE, 0)
    header[0x4C:0x50] = struct.pack("<I", 0)
    for index in range(1, 109):
        header[0x4C + 4 * index : 0x50 + 4 * index] = struct.pack("<I", 0xFFFFFFFF)
    return bytes(header) + fat_bytes + directory + payload


def _gzip(payload: bytes) -> bytes:
    handle = io.BytesIO()
    with gzip.GzipFile(fileobj=handle, mode="wb") as gz:
        gz.write(payload)
    return handle.getvalue()


def _tar() -> bytes:
    return _tar_bytes()


def _tgz() -> bytes:
    return _gzip(_tar_bytes())


def _tar_bytes() -> bytes:
    handle = io.BytesIO()
    payload = bytes((index % 251) + 1 for index in range(6000))
    with tarfile.open(fileobj=handle, mode="w", format=tarfile.USTAR_FORMAT) as archive:
        info = tarfile.TarInfo(name="hello.txt")
        info.size = len(payload)
        archive.addfile(info, io.BytesIO(payload))
    data = handle.getvalue()
    # Drop blocking-factor zero padding so a 90% cut removes member bytes
    # rather than unused tail blocks. EOF after the last member is valid.
    end = len(data)
    while end > 512 and data[end - 512 : end] == b"\x00" * 512:
        end -= 512
    return data[:end]


def _seven() -> bytes:
    import py7zr

    handle = io.BytesIO()
    with py7zr.SevenZipFile(handle, "w") as archive:
        archive.writestr(b"hello file analyzer\n", "a.txt")
    return handle.getvalue()


def _wav() -> bytes:
    handle = io.BytesIO()
    with wave.open(handle, "wb") as wav:
        wav.setnchannels(1)
        wav.setsampwidth(2)
        wav.setframerate(8000)
        frames = bytearray()
        for index in range(8000):
            sample_value = 12000 if index % 2 == 0 else -12000
            frames += struct.pack("<h", sample_value)
        wav.writeframes(bytes(frames))
    return handle.getvalue()


def _strip_jpeg_eoi(data: bytes) -> bytes:
    index = data.rfind(b"\xff\xd9")
    if index < 0:
        return data[:-2]
    return data[:index] + data[index + 2 :]


def _strip_png_iend(data: bytes) -> bytes:
    index = data.rfind(b"IEND")
    if index < 4:
        return data[:-12]
    return data[: index - 4]


def _strip_gif_trailer(data: bytes) -> bytes:
    if data.endswith(b"\x3b"):
        return data[:-1]
    return data[:-1]


def _strip_pdf_eof(data: bytes) -> bytes:
    return data.replace(b"%%EOF", b"")


def _strip_zip_eocd(data: bytes) -> bytes:
    index = data.rfind(b"PK\x05\x06")
    if index < 0:
        return data[: max(1, len(data) - 22)]
    return data[:index]
