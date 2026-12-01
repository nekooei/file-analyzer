"""Magic-byte sniffing and generic damage checks that apply to every file."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

from .base import Status, ValidationResult, make_result

GENERIC_VERSION = 2
_HEAD = 8192
_BLOCK = 4096

# Types where a 4 KiB aligned zero run is not normal padding or silence.
STRICT_ZERO_TYPES = frozenset(
    {
        "jpeg",
        "png",
        "gif",
        "webp",
        "pdf",
        "zip",
        "gzip",
        "bz2",
        "xz",
        "7z",
        "rar",
        "mp3",
        "ogg",
        "mp4",
        "mkv",
        "ole2",
    }
)

NATURAL_EXTENSIONS: dict[str, frozenset[str]] = {
    "jpeg": frozenset({".jpg", ".jpeg", ".jpe", ".jfif"}),
    "png": frozenset({".png"}),
    "gif": frozenset({".gif"}),
    "bmp": frozenset({".bmp", ".dib"}),
    "tiff": frozenset({".tif", ".tiff"}),
    "webp": frozenset({".webp"}),
    "pdf": frozenset({".pdf"}),
    "zip": frozenset(
        {
            ".zip",
            ".docx",
            ".xlsx",
            ".pptx",
            ".docm",
            ".xlsm",
            ".pptm",
            ".odt",
            ".ods",
            ".odp",
            ".epub",
            ".jar",
            ".apk",
        }
    ),
    "ole2": frozenset({".doc", ".xls", ".ppt", ".msi"}),
    "7z": frozenset({".7z"}),
    "rar": frozenset({".rar"}),
    "gzip": frozenset({".gz", ".gzip", ".tgz", ".tar.gz"}),
    "bz2": frozenset({".bz2", ".bzip2", ".tbz2", ".tar.bz2"}),
    "xz": frozenset({".xz", ".txz", ".tar.xz"}),
    "tar": frozenset({".tar"}),
    "mp3": frozenset({".mp3"}),
    "flac": frozenset({".flac"}),
    "ogg": frozenset({".ogg", ".oga", ".opus", ".ogv"}),
    "wav": frozenset({".wav", ".wave"}),
    "mp4": frozenset({".mp4", ".m4a", ".m4v", ".mov", ".m4b", ".3gp"}),
    "mkv": frozenset({".mkv", ".webm", ".mka"}),
    "avi": frozenset({".avi"}),
    "pe": frozenset({".exe", ".dll", ".sys", ".scr"}),
}


@dataclass(frozen=True, slots=True)
class GenericReport:
    """Generic checks, before a format validator runs."""

    status: Status
    evidence: tuple[str, ...]
    details: dict[str, object]
    sniffed: str | None
    size: int
    unreadable: bool
    head: bytes = b""

    def to_result(self) -> ValidationResult:
        score = {Status.OK: 100, Status.SUSPECT: 70, Status.CORRUPT: 95}.get(self.status, 0)
        return make_result(
            self.status,
            "generic",
            GENERIC_VERSION,
            list(self.evidence),
            score=score,
            details=dict(self.details),
        )


def longest_zero_run(data: bytes) -> int:
    """Length of the longest 0x00 run in ``data``."""
    best = 0
    current = 0
    for byte in data:
        if byte == 0:
            current += 1
            if current > best:
                best = current
        else:
            current = 0
    return best


def sniff_type(header: bytes) -> str | None:
    """Return a format id from magic bytes, or None when the header is unknown."""
    if len(header) >= 3 and header[:3] == b"\xff\xd8\xff":
        return "jpeg"
    if header.startswith(b"\x89PNG\r\n\x1a\n"):
        return "png"
    if header.startswith((b"GIF87a", b"GIF89a")):
        return "gif"
    if header.startswith(b"%PDF-"):
        return "pdf"
    if (
        header.startswith(b"PK\x03\x04")
        or header.startswith(b"PK\x05\x06")
        or header.startswith(b"PK\x07\x08")
    ):
        return "zip"
    if header.startswith(b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1"):
        return "ole2"
    if header.startswith(b"7z\xbc\xaf\x27\x1c"):
        return "7z"
    if header.startswith(b"Rar!\x1a\x07"):
        return "rar"
    if header.startswith(b"\x1f\x8b"):
        return "gzip"
    if header.startswith(b"BZh"):
        return "bz2"
    if header.startswith(b"\xfd7zXZ\x00"):
        return "xz"
    if header.startswith(b"fLaC"):
        return "flac"
    if header.startswith(b"OggS"):
        return "ogg"
    if header.startswith(b"\x1a\x45\xdf\xa3"):
        return "mkv"
    if header.startswith(b"ID3"):
        return "mp3"
    if len(header) >= 12 and header[:4] == b"RIFF":
        kind = header[8:12]
        if kind == b"WAVE":
            return "wav"
        if kind == b"AVI ":
            return "avi"
        if kind == b"WEBP":
            return "webp"
    if len(header) >= 12 and header[4:8] == b"ftyp":
        return "mp4"
    if len(header) >= 262 and header[257:262] == b"ustar":
        return "tar"
    if _looks_like_tiff(header):
        return "tiff"
    if _looks_like_bmp(header):
        return "bmp"
    if _looks_like_pe(header):
        return "pe"
    if _looks_like_mp3(header):
        return "mp3"
    return None


def file_extension(path: Path) -> str:
    """Lowercase suffix, keeping compound suffixes such as ``.tar.gz``."""
    name = path.name.lower()
    for compound in (".tar.gz", ".tar.bz2", ".tar.xz"):
        if name.endswith(compound):
            return compound
    return path.suffix.lower()


def run_generic(path: Path) -> GenericReport:
    """Sniff ``path`` and look for unreadable bytes or zero-filled damage."""
    try:
        head, size, nonzero, aligned_zeros = _scan(path)
    except (FileNotFoundError, PermissionError):
        raise
    except OSError as exc:
        return GenericReport(
            status=Status.CORRUPT,
            evidence=(f"unreadable: {exc.strerror or exc}",),
            details={"unreadable": True, "sniffed": None},
            sniffed=None,
            size=0,
            unreadable=True,
            head=b"",
        )

    sniffed = sniff_type(head)
    details: dict[str, object] = {
        "sniffed": sniffed,
        "size": size,
        "aligned_zero_blocks": aligned_zeros,
        "unreadable": False,
        "generic_version": GENERIC_VERSION,
    }
    evidence: list[str] = []
    status = Status.OK

    if size > 0 and not nonzero:
        status = Status.CORRUPT
        evidence.append("file is entirely zero-filled")
        details["whole_file_zero"] = True
    elif aligned_zeros >= 1 and sniffed in STRICT_ZERO_TYPES:
        status = Status.SUSPECT
        evidence.append(
            f"{aligned_zeros} aligned 4 KiB zero block"
            f"{'s' if aligned_zeros != 1 else ''} in {sniffed} data"
        )
    elif aligned_zeros >= 1:
        details["zero_blocks_tolerated"] = True

    return GenericReport(
        status=status,
        evidence=tuple(evidence),
        details=details,
        sniffed=sniffed,
        size=size,
        unreadable=False,
        head=head,
    )


def _scan(path: Path) -> tuple[bytes, int, bool, int]:
    head = bytearray()
    size = 0
    nonzero = False
    aligned = 0
    with path.open("rb") as handle:
        while True:
            buf = handle.read(_BLOCK)
            if not buf:
                break
            if len(head) < _HEAD:
                head.extend(buf[: _HEAD - len(head)])
            size += len(buf)
            if not nonzero and any(buf):
                nonzero = True
            if len(buf) == _BLOCK and not any(buf):
                aligned += 1
    return bytes(head), size, nonzero, aligned


def _looks_like_tiff(header: bytes) -> bool:
    if len(header) < 4:
        return False
    return header[:4] in (b"II*\x00", b"MM\x00*")


def _looks_like_bmp(header: bytes) -> bool:
    if len(header) < 18 or header[:2] != b"BM":
        return False
    reserved = int.from_bytes(header[6:10], "little")
    offset = int.from_bytes(header[10:14], "little")
    dib = int.from_bytes(header[14:18], "little")
    return reserved == 0 and 14 <= offset <= 1024 * 1024 and dib in {12, 40, 52, 56, 64, 108, 124}


def _looks_like_pe(header: bytes) -> bool:
    if len(header) < 0x40 or header[:2] != b"MZ":
        return False
    pe_off = int.from_bytes(header[0x3C:0x40], "little")
    if pe_off <= 0 or pe_off + 4 > len(header):
        return False
    return header[pe_off : pe_off + 4] == b"PE\x00\x00"


_BR_MPEG1 = {
    3: (0, 32, 64, 96, 128, 160, 192, 224, 256, 288, 320, 352, 384, 416, 448, 0),
    2: (0, 32, 48, 56, 64, 80, 96, 112, 128, 160, 192, 224, 256, 320, 384, 0),
    1: (0, 32, 40, 48, 56, 64, 80, 96, 112, 128, 160, 192, 224, 256, 320, 0),
}
_BR_MPEG2 = {
    3: (0, 32, 48, 56, 64, 80, 96, 112, 128, 144, 160, 176, 192, 224, 256, 0),
    2: (0, 8, 16, 24, 32, 40, 48, 56, 64, 80, 96, 112, 128, 144, 160, 0),
    1: (0, 8, 16, 24, 32, 40, 48, 56, 64, 80, 96, 112, 128, 144, 160, 0),
}
_SR = {
    3: (44100, 48000, 32000),
    2: (22050, 24000, 16000),
    0: (11025, 12000, 8000),
}


def _mp3_frame_length(header: bytes) -> int | None:
    if len(header) < 4 or header[0] != 0xFF or (header[1] & 0xE0) != 0xE0:
        return None
    version = (header[1] >> 3) & 0x03
    layer = (header[1] >> 1) & 0x03
    bitrate_i = (header[2] >> 4) & 0x0F
    sample_i = (header[2] >> 2) & 0x03
    padding = (header[2] >> 1) & 0x01
    if version == 1 or layer == 0 or bitrate_i in (0, 0x0F) or sample_i == 3:
        return None
    tables = _BR_MPEG1 if version == 3 else _BR_MPEG2
    bitrate = tables[layer][bitrate_i] * 1000
    sample_rate = _SR[version][sample_i]
    if layer == 3:
        return ((12 * bitrate // sample_rate) + padding) * 4
    scale = 144 if version == 3 else 72
    return scale * bitrate // sample_rate + padding


def _looks_like_mp3(header: bytes) -> bool:
    length = _mp3_frame_length(header[:4])
    if length is None or length < 4:
        return False
    if length + 4 <= len(header):
        return _mp3_frame_length(header[length : length + 4]) is not None
    return True


# Leading magic bytes. A known extension whose header does not match is corrupt
# even when a later parser might still try to recover it.
SIGNATURES: dict[str, tuple[bytes, ...]] = {
    ".jpg": (b"\xff\xd8\xff",),
    ".jpeg": (b"\xff\xd8\xff",),
    ".jpe": (b"\xff\xd8\xff",),
    ".jfif": (b"\xff\xd8\xff",),
    ".png": (b"\x89PNG\r\n\x1a\n",),
    ".gif": (b"GIF87a", b"GIF89a"),
    ".bmp": (b"BM",),
    ".dib": (b"BM",),
    ".tif": (b"II*\x00", b"MM\x00*"),
    ".tiff": (b"II*\x00", b"MM\x00*"),
    ".webp": (b"RIFF",),
    ".pdf": (b"%PDF-",),
    ".zip": (b"PK\x03\x04", b"PK\x05\x06", b"PK\x07\x08"),
    ".docx": (b"PK\x03\x04",),
    ".xlsx": (b"PK\x03\x04",),
    ".pptx": (b"PK\x03\x04",),
    ".docm": (b"PK\x03\x04",),
    ".xlsm": (b"PK\x03\x04",),
    ".pptm": (b"PK\x03\x04",),
    ".odt": (b"PK\x03\x04",),
    ".ods": (b"PK\x03\x04",),
    ".odp": (b"PK\x03\x04",),
    ".epub": (b"PK\x03\x04",),
    ".jar": (b"PK\x03\x04",),
    ".apk": (b"PK\x03\x04",),
    ".7z": (b"7z\xbc\xaf\x27\x1c",),
    ".rar": (b"Rar!\x1a\x07",),
    ".gz": (b"\x1f\x8b",),
    ".gzip": (b"\x1f\x8b",),
    ".tgz": (b"\x1f\x8b",),
    ".bz2": (b"BZh",),
    ".bzip2": (b"BZh",),
    ".xz": (b"\xfd7zXZ\x00",),
    ".mp3": (b"ID3", b"\xff\xfb", b"\xff\xf3", b"\xff\xf2", b"\xff\xfa"),
    ".flac": (b"fLaC",),
    ".ogg": (b"OggS",),
    ".oga": (b"OggS",),
    ".opus": (b"OggS",),
    ".wav": (b"RIFF",),
    ".wave": (b"RIFF",),
    ".avi": (b"RIFF",),
    ".mkv": (b"\x1a\x45\xdf\xa3",),
    ".webm": (b"\x1a\x45\xdf\xa3",),
    ".mka": (b"\x1a\x45\xdf\xa3",),
    ".doc": (b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1",),
    ".xls": (b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1",),
    ".ppt": (b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1",),
    ".exe": (b"MZ",),
    ".dll": (b"MZ",),
}

_FTYP_EXTS = {".mp4", ".m4a", ".m4v", ".mov", ".m4b", ".3gp", ".heic", ".heif", ".avif"}

# ISO-BMFF types we only signature-check. A strict MP4 walk false-positives them.
CONTAINER_ONLY_EXTS = {".heic", ".heif", ".avif", ".3gp"}


def header_matches(ext: str, head: bytes) -> bool | None:
    """Whether ``head`` matches ``ext``. None when the extension has no signature.

    A sniffed type whose natural suffixes include ``ext`` counts as a match, so a
    legal variant the fixed prefix list does not spell out (an MP3 frame sync,
    for example) is not reported as a bad header.
    """
    checked = ext in SIGNATURES or ext in _FTYP_EXTS or ext == ".tar"
    if not checked:
        return None
    sniffed = sniff_type(head)
    if sniffed is not None and ext in NATURAL_EXTENSIONS.get(sniffed, frozenset()):
        return True
    if ext in _FTYP_EXTS:
        return len(head) >= 8 and head[4:8] == b"ftyp"
    if ext == ".tar":
        return len(head) >= 262 and head[257:262] == b"ustar"
    sigs = SIGNATURES.get(ext)
    if not sigs:
        return None
    if ext == ".webp":
        return len(head) >= 12 and head[:4] == b"RIFF" and head[8:12] == b"WEBP"
    if ext in {".wav", ".wave"}:
        return len(head) >= 12 and head[:4] == b"RIFF" and head[8:12] == b"WAVE"
    if ext == ".avi":
        return len(head) >= 12 and head[:4] == b"RIFF" and head[8:12] == b"AVI "
    return head.startswith(sigs)
