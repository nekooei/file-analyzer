"""Raster image validators (JPEG, PNG, GIF, BMP, TIFF, WebP)."""

from __future__ import annotations

import struct
import zlib
from pathlib import Path

from .base import Mode, Status, ValidationResult, make_result
from .generic import longest_zero_run

VERSION = 2
_MAX_READ = 64 * 1024 * 1024


class ImageFormatValidator:
    """Pillow-backed checker for one raster type."""

    version = VERSION
    mime: str

    def __init__(self, name: str, extensions: frozenset[str], mime: str) -> None:
        self.name = name
        self.extensions = extensions
        self.mime = mime

    def validate(self, path: Path, mode: Mode) -> ValidationResult:
        return validate_image(path, mode, self.name, self.version)


JPEG = ImageFormatValidator("jpeg", frozenset({".jpg", ".jpeg", ".jpe", ".jfif"}), "image/jpeg")
PNG = ImageFormatValidator("png", frozenset({".png"}), "image/png")
GIF = ImageFormatValidator("gif", frozenset({".gif"}), "image/gif")
BMP = ImageFormatValidator("bmp", frozenset({".bmp", ".dib"}), "image/bmp")
TIFF = ImageFormatValidator("tiff", frozenset({".tif", ".tiff"}), "image/tiff")
WEBP = ImageFormatValidator("webp", frozenset({".webp"}), "image/webp")
IMAGE_VALIDATORS = (JPEG, PNG, GIF, BMP, TIFF, WEBP)


def validate_image(
    path: Path, mode: Mode, kind: str, version: int = VERSION
) -> ValidationResult:
    """Validate one image file of ``kind``."""
    try:
        data = _read_capped(path)
    except OSError as exc:
        return make_result(
            Status.CORRUPT,
            kind,
            version,
            [f"unreadable: {exc.strerror or exc}"],
            score=95,
            details={"unreadable": True},
        )

    problems = _structure(kind, data)
    decoded, decode_notes, band = _decode(path, kind)
    evidence = list(problems)
    evidence.extend(decode_notes)
    details: dict[str, object] = {"mode": mode.value, "bytes": len(data)}

    if band and mode is Mode.DEEP:
        evidence.append(f"{kind.upper()}: uniform gray or black band along the bottom rows")
        details["bottom_band"] = True

    if (
        kind in {"bmp", "tiff"}
        and longest_zero_run(data) >= 4096
        and decoded
        and not band
        and not _decode_is_blank(path)
    ):
        evidence.append(f"{kind.upper()}: 4 KiB zero run inside a non-blank image")
        details["zero_run"] = True

    hard = [item for item in problems if item]
    decode_failed = not decoded
    if hard or decode_failed:
        if decode_failed and not hard and not any("Pillow" in item for item in decode_notes):
            evidence.append(f"{kind.upper()}: image decode failed")
        return make_result(
            Status.CORRUPT,
            kind,
            version,
            evidence,
            score=92,
            details=details,
        )
    if any("Pillow is not installed" in item for item in decode_notes):
        return make_result(
            Status.UNSUPPORTED,
            kind,
            version,
            evidence,
            details=details,
        )
    if details.get("bottom_band") or details.get("zero_run"):
        return make_result(Status.SUSPECT, kind, version, evidence, score=70, details=details)
    return make_result(Status.OK, kind, version, evidence, score=100, details=details)


def image_damage(path: Path) -> tuple[bool, bool]:
    """Return ``(decode_failed, bottom_band)`` for copy comparison.

    ``decode_failed`` is False when Pillow is missing; comparison then adds no
    image evidence rather than blaming the file.
    """
    kind = _sniff_image(path)
    if kind is None:
        return False, False
    decoded, notes, band = _decode(path, kind)
    if any("Pillow is not installed" in note for note in notes):
        return False, False
    return (not decoded), band


def _sniff_image(path: Path) -> str | None:
    try:
        with path.open("rb") as handle:
            header = handle.read(16)
    except OSError:
        return None
    if header.startswith(b"\xff\xd8\xff"):
        return "jpeg"
    if header.startswith(b"\x89PNG\r\n\x1a\n"):
        return "png"
    if header.startswith((b"GIF87a", b"GIF89a")):
        return "gif"
    if header.startswith(b"BM"):
        return "bmp"
    if header[:4] in (b"II*\x00", b"MM\x00*"):
        return "tiff"
    if len(header) >= 12 and header[:4] == b"RIFF" and header[8:12] == b"WEBP":
        return "webp"
    return None


def _read_capped(path: Path) -> bytes:
    with path.open("rb") as handle:
        data = handle.read(_MAX_READ + 1)
    if len(data) > _MAX_READ:
        raise OSError("file exceeds image validator read cap")
    return data


def _structure(kind: str, data: bytes) -> list[str]:
    if kind == "jpeg":
        return _jpeg_structure(data)
    if kind == "png":
        return _png_structure(data)
    if kind == "gif":
        return _gif_structure(data)
    if kind == "bmp":
        return _bmp_structure(data)
    if kind == "tiff":
        return _tiff_structure(data)
    if kind == "webp":
        return _webp_structure(data)
    return [f"{kind}: unsupported image type"]


def _jpeg_structure(data: bytes) -> list[str]:
    if len(data) < 4 or data[:2] != b"\xff\xd8":
        return ["JPEG: missing SOI marker"]
    problems: list[str] = []
    index = 2
    saw_eoi = False
    while index < len(data):
        if data[index] != 0xFF:
            problems.append("JPEG: invalid marker structure")
            break
        index += 1
        while index < len(data) and data[index] == 0xFF:
            index += 1
        if index >= len(data):
            problems.append("JPEG: truncated marker")
            break
        marker = data[index]
        index += 1
        if marker == 0xD9:
            saw_eoi = True
            break
        if marker in {0xD8, 0x01} or 0xD0 <= marker <= 0xD7:
            continue
        if marker == 0xDA:
            index = _skip_jpeg_entropy(data, index)
            continue
        if index + 2 > len(data):
            problems.append("JPEG: truncated marker segment")
            break
        seglen = int.from_bytes(data[index : index + 2], "big")
        if seglen < 2 or index + seglen > len(data):
            problems.append("JPEG: truncated marker segment")
            break
        index += seglen
    if not saw_eoi:
        problems.append("JPEG: missing EOI marker")
    return problems


def _skip_jpeg_entropy(data: bytes, index: int) -> int:
    while index < len(data):
        if data[index] != 0xFF:
            index += 1
            continue
        nxt = index + 1
        while nxt < len(data) and data[nxt] == 0xFF:
            nxt += 1
        if nxt >= len(data):
            return len(data)
        marker = data[nxt]
        if marker == 0x00 or 0xD0 <= marker <= 0xD7:
            index = nxt + 1
            continue
        return nxt - 1
    return index


def _png_structure(data: bytes) -> list[str]:
    sig = b"\x89PNG\r\n\x1a\n"
    if not data.startswith(sig):
        return ["PNG: missing signature"]
    pos = len(sig)
    saw_ihdr = False
    saw_iend = False
    problems: list[str] = []
    while pos + 8 <= len(data):
        length = int.from_bytes(data[pos : pos + 4], "big")
        ctype = data[pos + 4 : pos + 8]
        if length < 0 or pos + 12 + length > len(data):
            problems.append(f"PNG: truncated chunk {ctype.decode('latin1', 'replace')}")
            break
        chunk = data[pos + 8 : pos + 8 + length]
        stored = int.from_bytes(data[pos + 8 + length : pos + 12 + length], "big")
        calc = zlib.crc32(ctype + chunk) & 0xFFFFFFFF
        if stored != calc:
            label = ctype.decode("latin1", "replace")
            problems.append(f"PNG: bad CRC for chunk {label}")
        if not saw_ihdr and ctype != b"IHDR":
            problems.append("PNG: IHDR is not the first chunk")
        if ctype == b"IHDR":
            saw_ihdr = True
            if length != 13:
                problems.append("PNG: IHDR length is not 13")
        if ctype == b"IEND":
            saw_iend = True
            pos += 12 + length
            break
        pos += 12 + length
    else:
        if not saw_iend:
            problems.append("PNG: missing IEND chunk")
    if not saw_iend and not any("IEND" in item for item in problems):
        problems.append("PNG: missing IEND chunk")
    return problems


def _gif_structure(data: bytes) -> list[str]:
    if not data.startswith((b"GIF87a", b"GIF89a")):
        return ["GIF: missing header"]
    if not data.endswith(b"\x3b"):
        return ["GIF: missing trailer"]
    return []


def _bmp_structure(data: bytes) -> list[str]:
    if len(data) < 26 or data[:2] != b"BM":
        return ["BMP: missing BM header"]
    declared = struct.unpack_from("<I", data, 2)[0]
    offset = struct.unpack_from("<I", data, 10)[0]
    problems: list[str] = []
    if declared > len(data):
        problems.append("BMP: declared size exceeds the file")
    if offset > len(data) or offset < 14:
        problems.append("BMP: pixel offset is outside the file")
    return problems


def _tiff_structure(data: bytes) -> list[str]:
    if len(data) < 8 or data[:4] not in (b"II*\x00", b"MM\x00*"):
        return ["TIFF: missing byte-order header"]
    endian = "<" if data[:2] == b"II" else ">"
    ifd = struct.unpack_from(endian + "I", data, 4)[0]
    if ifd <= 0 or ifd + 2 > len(data):
        return ["TIFF: IFD offset is outside the file"]
    return []


def _webp_structure(data: bytes) -> list[str]:
    if len(data) < 12 or data[:4] != b"RIFF" or data[8:12] != b"WEBP":
        return ["WebP: missing RIFF/WEBP header"]
    declared = struct.unpack_from("<I", data, 4)[0]
    problems: list[str] = []
    if declared + 8 > len(data):
        problems.append("WebP: RIFF size exceeds the file")
    zero_run = longest_zero_run(data)
    if len(data) >= 64 and zero_run >= 128 and zero_run * 3 >= len(data):
        problems.append("WebP: large zero-filled region")
    return problems


def _decode(path: Path, kind: str) -> tuple[bool, list[str], bool]:
    try:
        import warnings

        from PIL import Image, ImageFile
    except ImportError:
        return False, ["Pillow is not installed"], False
    Image.MAX_IMAGE_PIXELS = None
    ImageFile.LOAD_TRUNCATED_IMAGES = False
    notes: list[str] = []
    try:
        with warnings.catch_warnings():
            warnings.simplefilter("ignore")
            with Image.open(path) as image:
                image.verify()
            with Image.open(path) as image:
                image.load()
                band = (
                    _bottom_band(image)
                    if kind in {"jpeg", "webp", "png", "gif", "bmp", "tiff"}
                    else False
                )
        return True, notes, band
    except Exception as exc:
        text = str(exc).strip() or type(exc).__name__
        label = kind.upper()
        if "truncated" in text.lower():
            notes.append(f"{label}: decoder stopped on a truncated image")
        else:
            notes.append(f"{label}: decode failed ({text})")
        return False, notes, False


def _bottom_band(image: object) -> bool:
    convert = getattr(image, "convert", None)
    if not callable(convert):
        return False
    rgb = convert("RGB")
    size = getattr(rgb, "size", (0, 0))
    width, height = int(size[0]), int(size[1])
    if width < 8 or height < 16:
        return False
    band_h = max(4, height // 10)
    crop = getattr(rgb, "crop", None)
    getcolors = getattr(rgb, "getcolors", None)
    if not callable(crop) or not callable(getcolors):
        return False
    bottom = crop((0, height - band_h, width, height))
    top = crop((0, 0, width, height - band_h))
    bot_colors = bottom.getcolors(maxcolors=4)
    if not bot_colors:
        return False
    count, color = max(bot_colors, key=lambda item: item[0])
    if count < int(width * band_h * 0.98):
        return False
    red, green, blue = (int(color[0]), int(color[1]), int(color[2]))
    if max(abs(red - green), abs(green - blue), abs(red - blue)) > 10:
        return False
    if max(red, green, blue) > 176:
        return False
    top_colors = top.getcolors(maxcolors=4)
    if not top_colors or len(top_colors) != 1:
        return True
    color = top_colors[0][1]
    return tuple(int(channel) for channel in color) != (red, green, blue)


def _decode_is_blank(path: Path) -> bool:
    try:
        from PIL import Image
    except ImportError:
        return False
    try:
        with Image.open(path) as image:
            rgb = image.convert("RGB")
            colors = rgb.getcolors(maxcolors=2)
        if not colors:
            return False
        return len(colors) == 1
    except Exception:
        return False
