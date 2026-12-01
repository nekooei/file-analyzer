from __future__ import annotations

from ..models import Status, ValidationResult

SAMPLE_BLOCK = 64 * 1024
_SCAN_CHUNK = 1024 * 1024

# Leading magic bytes for formats we know. Used to catch zero-filled or
# garbage-overwritten headers and files whose extension lies about their type.
SIGNATURES: dict[str, tuple[bytes, ...]] = {
    ".jpg": (b"\xff\xd8\xff",),
    ".jpeg": (b"\xff\xd8\xff",),
    ".png": (b"\x89PNG\r\n\x1a\n",),
    ".gif": (b"GIF87a", b"GIF89a"),
    ".bmp": (b"BM",),
    ".tif": (b"II*\x00", b"MM\x00*"),
    ".tiff": (b"II*\x00", b"MM\x00*"),
    ".webp": (b"RIFF",),
    ".pdf": (b"%PDF-",),
    ".zip": (b"PK\x03\x04", b"PK\x05\x06"),
    ".docx": (b"PK\x03\x04",),
    ".xlsx": (b"PK\x03\x04",),
    ".pptx": (b"PK\x03\x04",),
    ".odt": (b"PK\x03\x04",),
    ".ods": (b"PK\x03\x04",),
    ".epub": (b"PK\x03\x04",),
    ".jar": (b"PK\x03\x04",),
    ".apk": (b"PK\x03\x04",),
    ".7z": (b"7z\xbc\xaf\x27\x1c",),
    ".rar": (b"Rar!\x1a\x07",),
    ".gz": (b"\x1f\x8b",),
    ".mp3": (b"ID3", b"\xff\xfb", b"\xff\xf3", b"\xff\xf2", b"\xff\xfa"),
    ".flac": (b"fLaC",),
    ".ogg": (b"OggS",),
    ".wav": (b"RIFF",),
    ".avi": (b"RIFF",),
    ".mkv": (b"\x1a\x45\xdf\xa3",),
    ".webm": (b"\x1a\x45\xdf\xa3",),
    ".doc": (b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1",),
    ".xls": (b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1",),
    ".ppt": (b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1",),
    ".exe": (b"MZ",),
    ".dll": (b"MZ",),
}

# ISO-BMFF containers carry "ftyp" at offset 4 instead of a fixed prefix.
_FTYP_EXTS = {".mp4", ".m4a", ".m4v", ".mov", ".3gp", ".heic", ".heif", ".avif"}


def is_all_zero(path: str, size: int) -> bool:
    """True when every byte is 0x00. Samples first so normal files exit fast."""
    with open(path, "rb", buffering=0) as f:
        head = f.read(SAMPLE_BLOCK)
        if head.count(0) != len(head):
            return False
        if size > 2 * SAMPLE_BLOCK:
            f.seek(size - SAMPLE_BLOCK)
            tail = f.read(SAMPLE_BLOCK)
            if tail.count(0) != len(tail):
                return False
            f.seek(len(head))
        while chunk := f.read(_SCAN_CHUNK):
            if chunk.count(0) != len(chunk):
                return False
    return True


def check_generic(path: str, size: int, ext: str) -> ValidationResult | None:
    """Format-independent checks. Returns a finding, or None if nothing is wrong."""
    known = ext in SIGNATURES or ext in _FTYP_EXTS
    if size == 0:
        status = Status.CORRUPT if known else Status.SUSPECT
        return ValidationResult(status, "generic", "File is empty (0 bytes)")
    if is_all_zero(path, size):
        return ValidationResult(
            Status.CORRUPT, "generic", "File content is entirely zero bytes (failed copy?)"
        )
    if known:
        with open(path, "rb") as f:
            head = f.read(16)
        if ext in _FTYP_EXTS:
            ok = head[4:8] == b"ftyp"
        else:
            ok = head.startswith(SIGNATURES[ext])
        if not ok:
            return ValidationResult(
                Status.CORRUPT,
                "generic",
                f"Header does not match {ext} signature (overwritten or not a {ext} file)",
            )
    return None
