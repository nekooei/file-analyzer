"""Audio and video checks: built-in containers, mutagen, and optional ffmpeg."""

from __future__ import annotations

import hashlib
import os
import shutil
import subprocess
from dataclasses import dataclass
from pathlib import Path

from file_analyzer.core.validate.base import Mode, Status, ValidationResult, make_result
from file_analyzer.core.validate.generic import longest_zero_run

VERSION = "1"


class _MediaValidator:
    version = VERSION

    def __init__(self, name: str, extensions: frozenset[str], mime: str) -> None:
        self.name = name
        self.extensions = extensions
        self.mime = mime

    def validate(self, path: Path, mode: Mode) -> ValidationResult:
        return validate_media(path, mode, self.name, self.version)


MP3 = _MediaValidator("mp3", frozenset({".mp3"}), "audio/mpeg")
FLAC = _MediaValidator("flac", frozenset({".flac"}), "audio/flac")
OGG = _MediaValidator("ogg", frozenset({".ogg", ".oga", ".opus", ".ogv"}), "audio/ogg")
WAV = _MediaValidator("wav", frozenset({".wav", ".wave"}), "audio/wav")
MP4 = _MediaValidator("mp4", frozenset({".mp4", ".m4a", ".m4v", ".mov", ".m4b"}), "video/mp4")
MKV = _MediaValidator("mkv", frozenset({".mkv", ".webm", ".mka"}), "video/x-matroska")
AVI = _MediaValidator("avi", frozenset({".avi"}), "video/x-msvideo")
MEDIA_VALIDATORS = (MP3, FLAC, OGG, WAV, MP4, MKV, AVI)


def find_ffmpeg() -> str | None:
    """Resolve ffmpeg from ``FILE_ANALYZER_FFMPEG`` or ``PATH``."""
    configured = os.environ.get("FILE_ANALYZER_FFMPEG", "").strip()
    if configured:
        return configured
    return shutil.which("ffmpeg")


def find_ffprobe() -> str | None:
    """Resolve ffprobe from ``FILE_ANALYZER_FFPROBE``, beside ffmpeg, or ``PATH``."""
    configured = os.environ.get("FILE_ANALYZER_FFPROBE", "").strip()
    if configured:
        return configured
    ffmpeg = find_ffmpeg()
    if ffmpeg:
        sibling = Path(ffmpeg).with_name("ffprobe")
        if sibling.is_file():
            return str(sibling)
    return shutil.which("ffprobe")


def validate_media(path: Path, mode: Mode, kind: str, version: str = VERSION) -> ValidationResult:
    """Validate one audio or video file."""
    try:
        data = path.read_bytes()
    except OSError as exc:
        return make_result(
            Status.CORRUPT,
            kind,
            version,
            [f"unreadable: {exc.strerror or exc}"],
            score=95,
        )

    evidence = _structure(kind, data, path, mode)
    hard = [item for item in evidence if not item.startswith("ffmpeg not found")]
    status = Status.OK
    if hard:
        status = Status.CORRUPT

    if status is Status.OK:
        library = _mutagen_problems(path, kind)
        if library:
            evidence.extend(library)
            status = Status.SUSPECT

    if status is not Status.CORRUPT and mode is Mode.DEEP:
        ff_status, ff_notes = _ffmpeg_deep(path)
        evidence.extend(ff_notes)
        if ff_status is Status.CORRUPT:
            status = Status.CORRUPT
        elif ff_status is Status.SUSPECT and status is Status.OK:
            status = Status.SUSPECT
    elif find_ffmpeg() is None and not any(
        item.startswith("ffmpeg not found") for item in evidence
    ):
        evidence.append("ffmpeg not found; built-in checks only")

    if status is Status.OK and find_ffprobe() is not None and mode is Mode.QUICK:
        probe = _ffprobe_problem(path)
        if probe:
            evidence.append(f"{kind}: ffprobe: {probe}")
            status = Status.SUSPECT

    details: dict[str, object] = {"mode": mode.value, "ffmpeg": find_ffmpeg() is not None}
    if status is Status.OK:
        return make_result(status, kind, version, evidence, score=100, details=details)
    if status is Status.SUSPECT:
        return make_result(status, kind, version, evidence, score=68, details=details)
    return make_result(status, kind, version, evidence, score=90, details=details)


def _structure(kind: str, data: bytes, path: Path, mode: Mode) -> list[str]:
    if kind == "mp3":
        return _mp3(data)
    if kind == "flac":
        return _flac(data, path, mode)
    if kind == "ogg":
        return _ogg(data)
    if kind == "wav":
        return _wav(data)
    if kind == "mp4":
        return _mp4(data)
    if kind == "mkv":
        return _mkv(data)
    if kind == "avi":
        return _avi(data)
    return [f"{kind}: no built-in parser"]


def _mp3(data: bytes) -> list[str]:
    end = len(data)
    if end >= 128 and data[end - 128 : end - 125] == b"TAG":
        end -= 128
    pos = _skip_id3(data)
    frames = 0
    while pos + 4 <= end:
        if data[pos:end] and all(byte == 0 for byte in data[pos:end]) and end - pos <= 32:
            break
        length = _mp3_frame_length(data[pos : pos + 4])
        if length is None or length < 4:
            if frames == 0:
                return ["MP3: no valid frames"]
            return ["MP3: lost frame sync"]
        if pos + length > end:
            return ["MP3: truncated frame"]
        pos += length
        frames += 1
    if frames == 0:
        return ["MP3: no valid frames"]
    if pos < end and end - pos > 32 and any(data[pos:end]):
        return ["MP3: trailing bytes after the last frame"]
    return []


def _skip_id3(data: bytes) -> int:
    if len(data) < 10 or data[:3] != b"ID3":
        return 0
    size = (
        ((data[6] & 0x7F) << 21)
        | ((data[7] & 0x7F) << 14)
        | ((data[8] & 0x7F) << 7)
        | (data[9] & 0x7F)
    )
    return min(len(data), 10 + size)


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


def _flac(data: bytes, path: Path, mode: Mode) -> list[str]:
    if not data.startswith(b"fLaC"):
        return ["FLAC: missing fLaC marker"]
    pos = 4
    streaminfo = b""
    while pos + 4 <= len(data):
        header = data[pos]
        last = header >> 7
        block_type = header & 0x7F
        length = int.from_bytes(data[pos + 1 : pos + 4], "big")
        pos += 4
        if pos + length > len(data):
            return ["FLAC: truncated metadata block"]
        block = data[pos : pos + length]
        pos += length
        if block_type == 0:
            streaminfo = block
        if last:
            break
    if len(streaminfo) < 34:
        return ["FLAC: missing STREAMINFO"]
    bps = ((streaminfo[12] & 0x01) << 4) | ((streaminfo[13] & 0xF0) >> 4)
    bps += 1
    md5 = streaminfo[18:34]
    try:
        frames = 0
        while pos < len(data):
            pos = _flac_frame(data, pos, bps)
            frames += 1
        if frames == 0:
            return ["FLAC: no audio frames"]
    except (EOFError, ValueError) as exc:
        return [f"FLAC: frame check failed ({exc})"]
    if mode is Mode.DEEP:
        md5_problem = _flac_md5(path, md5, bps)
        if md5_problem == "mismatch":
            return ["FLAC: decoded audio does not match the STREAMINFO MD5"]
        if md5_problem == "unavailable":
            return ["ffmpeg not found; built-in checks only"]
    return []


def _flac_md5(path: Path, expected: bytes, bps: int) -> str | None:
    if expected == b"\x00" * 16 or bps != 16:
        return None
    ffmpeg = find_ffmpeg()
    if ffmpeg is None:
        return "unavailable"
    try:
        proc = subprocess.run(
            [
                ffmpeg,
                "-nostdin",
                "-v",
                "error",
                "-i",
                str(path),
                "-f",
                "s16le",
                "-acodec",
                "pcm_s16le",
                "pipe:1",
            ],
            capture_output=True,
            timeout=60,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    if proc.returncode != 0 or not proc.stdout:
        return "mismatch"
    if hashlib.md5(proc.stdout).digest() != expected:
        return "mismatch"
    return None


class _BitReader:
    def __init__(self, data: bytes) -> None:
        self._data = data
        self.bitpos = 0

    def bits(self, count: int) -> int:
        value = 0
        for _ in range(count):
            if self.bitpos >= len(self._data) * 8:
                raise EOFError("truncated frame")
            byte = self._data[self.bitpos // 8]
            shift = 7 - (self.bitpos % 8)
            value = (value << 1) | ((byte >> shift) & 1)
            self.bitpos += 1
        return value

    def align(self) -> None:
        if self.bitpos % 8:
            self.bitpos += 8 - (self.bitpos % 8)


def _flac_frame(data: bytes, offset: int, default_bps: int) -> int:
    reader = _BitReader(data[offset:])
    if reader.bits(14) != 0b11111111111110:
        raise ValueError(f"bad sync at {offset}")
    reader.bits(1)
    reader.bits(1)
    block_code = reader.bits(4)
    rate_code = reader.bits(4)
    channels = reader.bits(4)
    sample_code = reader.bits(3)
    reader.bits(1)
    _ = _utf8_uint(reader)
    block_size = _flac_block_size(reader, block_code)
    if rate_code == 12:
        reader.bits(8)
    elif rate_code in (13, 14):
        reader.bits(16)
    if reader.bitpos % 8:
        raise ValueError("frame header is not byte aligned")
    header = data[offset : offset + reader.bitpos // 8]
    expect = reader.bits(8)
    if expect != _crc8(header):
        raise ValueError("header CRC-8 mismatch")
    if channels <= 7:
        channel_count = channels + 1
    elif channels <= 10:
        channel_count = 2
    else:
        raise ValueError("bad channel assignment")
    bps = _SAMPLE_SIZE.get(sample_code, default_bps)
    for index in range(channel_count):
        width = bps
        side = (channels == 8 and index == 1) or (channels == 9 and index == 0)
        if side or (channels == 10 and index == 1):
            width += 1
        _skip_subframe(reader, block_size, width)
    reader.align()
    crc_at = offset + reader.bitpos // 8
    if crc_at + 2 > len(data):
        raise EOFError("missing frame CRC-16")
    stored = int.from_bytes(data[crc_at : crc_at + 2], "big")
    if stored != _crc16(data[offset:crc_at]):
        raise ValueError("frame CRC-16 mismatch")
    return crc_at + 2


_BLOCK = {
    1: 192,
    2: 576,
    3: 1152,
    4: 2304,
    5: 4608,
    8: 256,
    9: 512,
    10: 1024,
    11: 2048,
    12: 4096,
    13: 8192,
    14: 16384,
    15: 32768,
}
_SAMPLE_SIZE = {1: 8, 2: 12, 4: 16, 5: 20, 6: 24, 7: 32}


def _flac_block_size(reader: _BitReader, code: int) -> int:
    if code == 6:
        return reader.bits(8) + 1
    if code == 7:
        return reader.bits(16) + 1
    if code not in _BLOCK:
        raise ValueError("bad block size")
    return _BLOCK[code]


def _utf8_uint(reader: _BitReader) -> int:
    first = reader.bits(8)
    if first < 128:
        return first
    length = 0
    while first & (0x80 >> length) and length < 8:
        length += 1
    value = first & ((1 << (8 - length)) - 1)
    for _ in range(length - 1):
        value = (value << 6) | (reader.bits(8) & 0x3F)
    return value


def _skip_subframe(reader: _BitReader, block_size: int, bps: int) -> None:
    if reader.bits(1) != 0:
        raise ValueError("subframe padding bit is set")
    subframe_type = reader.bits(6)
    wasted = reader.bits(1)
    if wasted:
        wasted_bits = 1
        while reader.bits(1) == 0:
            wasted_bits += 1
        bps -= wasted_bits
    if subframe_type == 0:
        reader.bits(bps)
        predictor = 0
    elif subframe_type == 1:
        reader.bits(bps * block_size)
        predictor = 0
    elif subframe_type & 0b111000 == 0b001000:
        predictor = subframe_type & 0b111
        if predictor > 4:
            raise ValueError("bad fixed predictor")
        if predictor:
            reader.bits(bps * predictor)
        _skip_residual(reader, block_size, predictor)
    elif subframe_type & 0b100000:
        predictor = (subframe_type & 0b011111) + 1
        if predictor:
            reader.bits(bps * predictor)
        precision = reader.bits(4)
        if precision == 0xF:
            raise ValueError("bad LPC precision")
        precision += 1
        reader.bits(5)
        reader.bits(precision * predictor)
        _skip_residual(reader, block_size, predictor)
    else:
        raise ValueError("reserved subframe")
    if predictor and subframe_type in {0, 1}:
        return


def _skip_residual(reader: _BitReader, block_size: int, predictor: int) -> None:
    method = reader.bits(2)
    if method > 1:
        raise ValueError("bad residual coding")
    order = reader.bits(4)
    partitions = 1 << order
    param_bits = 4 if method == 0 else 5
    escape = (1 << param_bits) - 1
    for part in range(partitions):
        count = block_size >> order
        if part == 0:
            count -= predictor
        param = reader.bits(param_bits)
        if param == escape:
            residual_bits = reader.bits(5)
            if residual_bits:
                reader.bits(count * residual_bits)
        else:
            for _ in range(count):
                while reader.bits(1) == 0:
                    pass
                if param:
                    reader.bits(param)


def _crc8(data: bytes) -> int:
    crc = 0
    for byte in data:
        crc ^= byte
        for _ in range(8):
            shifted = (crc << 1) & 0xFF
            crc = shifted ^ 0x07 if crc & 0x80 else shifted
    return crc


def _crc16(data: bytes) -> int:
    crc = 0
    for byte in data:
        crc ^= byte << 8
        for _ in range(8):
            shifted = (crc << 1) & 0xFFFF
            crc = shifted ^ 0x8005 if crc & 0x8000 else shifted
    return crc


def _ogg(data: bytes) -> list[str]:
    pos = 0
    pages = 0
    while pos + 27 <= len(data):
        if data[pos : pos + 4] != b"OggS":
            return ["Ogg: missing page capture pattern"]
        segments = data[pos + 26]
        if pos + 27 + segments > len(data):
            return ["Ogg: truncated page header"]
        body = sum(data[pos + 27 : pos + 27 + segments])
        end = pos + 27 + segments + body
        if end > len(data):
            return ["Ogg: truncated page body"]
        page = bytearray(data[pos:end])
        stored = int.from_bytes(page[22:26], "little")
        page[22:26] = b"\x00\x00\x00\x00"
        if stored != _ogg_crc(page):
            return ["Ogg: page CRC mismatch"]
        pos = end
        pages += 1
    if pages == 0:
        return ["Ogg: no pages"]
    if pos != len(data):
        return ["Ogg: trailing bytes after the last page"]
    return []


def _ogg_crc(data: bytes | bytearray) -> int:
    crc = 0
    for byte in data:
        crc = ((crc << 8) ^ _OGG_CRC[((crc >> 24) & 0xFF) ^ byte]) & 0xFFFFFFFF
    return crc


def _ogg_table() -> list[int]:
    table: list[int] = []
    for index in range(256):
        remainder = index << 24
        for _ in range(8):
            if remainder & 0x80000000:
                remainder = ((remainder << 1) ^ 0x04C11DB7) & 0xFFFFFFFF
            else:
                remainder = (remainder << 1) & 0xFFFFFFFF
        table.append(remainder)
    return table


_OGG_CRC = _ogg_table()


def _wav(data: bytes) -> list[str]:
    if len(data) < 12 or data[:4] != b"RIFF" or data[8:12] != b"WAVE":
        return ["WAV: missing RIFF/WAVE header"]
    declared = int.from_bytes(data[4:8], "little")
    problems: list[str] = []
    if declared + 8 > len(data):
        problems.append("WAV: RIFF size exceeds the file")
    pos = 12
    limit = min(len(data), declared + 8) if declared + 8 > 12 else len(data)
    saw_fmt = False
    saw_data = False
    payload = b""
    while pos + 8 <= limit and not problems:
        chunk_id = data[pos : pos + 4]
        chunk_size = int.from_bytes(data[pos + 4 : pos + 8], "little")
        if pos + 8 + chunk_size > len(data):
            problems.append("WAV: truncated chunk")
            break
        chunk = data[pos + 8 : pos + 8 + chunk_size]
        if chunk_id == b"fmt ":
            saw_fmt = True
        elif chunk_id == b"data":
            saw_data = True
            payload = chunk
        pos += 8 + chunk_size + (chunk_size & 1)
    if not saw_fmt:
        problems.append("WAV: missing fmt chunk")
    if not saw_data:
        problems.append("WAV: missing data chunk")
    if payload and _pcm_hole(payload):
        problems.append("WAV: silent block amid audible samples")
    return problems


def _pcm_hole(payload: bytes) -> bool:
    """A long zero run next to loud samples is a wiped block, not silence."""
    if longest_zero_run(payload) < 2048:
        return False
    loud = 0
    for index in range(0, len(payload) - 1, 2):
        sample = int.from_bytes(payload[index : index + 2], "little", signed=True)
        if abs(sample) > 800:
            loud += 1
            if loud > 80:
                return True
    return False


@dataclass(slots=True)
class _Box:
    typ: bytes
    start: int
    end: int
    payload: int
    children: list[_Box]


def _mp4(data: bytes) -> list[str]:
    try:
        boxes = _parse_boxes(data, 0, len(data))
    except ValueError as exc:
        return [f"MP4: {exc}"]
    types = {box.typ for box in boxes}
    problems: list[str] = []
    if b"ftyp" not in types:
        problems.append("MP4: missing ftyp atom")
    if b"moov" not in types:
        problems.append("MP4: missing moov atom")
    if problems:
        return problems
    zeroed = _zero_samples(data, boxes)
    if zeroed:
        problems.append("MP4: media sample is mostly zero-filled")
    return problems


def _parse_boxes(data: bytes, start: int, end: int) -> list[_Box]:
    boxes: list[_Box] = []
    pos = start
    while pos + 8 <= end:
        size = int.from_bytes(data[pos : pos + 4], "big")
        typ = data[pos + 4 : pos + 8]
        header = 8
        if size == 1:
            if pos + 16 > end:
                raise ValueError("truncated 64-bit box size")
            size = int.from_bytes(data[pos + 8 : pos + 16], "big")
            header = 16
        elif size == 0:
            size = end - pos
        if size < header or pos + size > end:
            raise ValueError(f"box {typ!r} extends past its parent")
        if not all(32 < byte < 127 for byte in typ):
            raise ValueError(f"box type {typ!r} is not printable")
        payload = pos + header
        children: list[_Box] = []
        if typ in {b"moov", b"trak", b"mdia", b"minf", b"stbl", b"dinf", b"edts"}:
            children = _parse_boxes(data, payload, pos + size)
        boxes.append(_Box(typ, pos, pos + size, payload, children))
        pos += size
    if end - pos > 7:
        raise ValueError(f"{end - pos} trailing bytes after the last box")
    return boxes


def _zero_samples(data: bytes, boxes: list[_Box]) -> bool:
    for box in boxes:
        if box.typ == b"moov":
            for child in box.children:
                if child.typ == b"trak" and _trak_samples_zero(data, child):
                    return True
    return False


def _trak_samples_zero(data: bytes, trak: _Box) -> bool:
    stbl = _find_desc(trak, (b"mdia", b"minf", b"stbl"))
    if stbl is None:
        return False
    stsz = _child(stbl, b"stsz")
    stco = _child(stbl, b"stco") or _child(stbl, b"co64")
    if stsz is None or stco is None:
        return False
    sizes = _stsz(data, stsz)
    offsets = _chunk_offsets(data, stco)
    if not sizes or not offsets:
        return False
    cursor = offsets[0]
    for size in sizes:
        if size < 0 or cursor + size > len(data):
            return True
        sample = data[cursor : cursor + size]
        if size >= 64 and sample.count(0) >= int(size * 0.6):
            return True
        cursor += size
    return False


def _find_desc(box: _Box, path: tuple[bytes, ...]) -> _Box | None:
    current = box
    for typ in path:
        nxt = _child(current, typ)
        if nxt is None:
            return None
        current = nxt
    return current


def _child(box: _Box, typ: bytes) -> _Box | None:
    for child in box.children:
        if child.typ == typ:
            return child
    return None


def _stsz(data: bytes, box: _Box) -> list[int]:
    payload = data[box.payload : box.end]
    if len(payload) < 12:
        return []
    sample_size = int.from_bytes(payload[4:8], "big")
    count = int.from_bytes(payload[8:12], "big")
    if sample_size:
        return [sample_size] * count
    sizes: list[int] = []
    for index in range(count):
        start = 12 + index * 4
        if start + 4 > len(payload):
            break
        sizes.append(int.from_bytes(payload[start : start + 4], "big"))
    return sizes


def _chunk_offsets(data: bytes, box: _Box) -> list[int]:
    payload = data[box.payload : box.end]
    if len(payload) < 8:
        return []
    count = int.from_bytes(payload[4:8], "big")
    width = 8 if box.typ == b"co64" else 4
    offsets: list[int] = []
    for index in range(count):
        start = 8 + index * width
        if start + width > len(payload):
            break
        offsets.append(int.from_bytes(payload[start : start + width], "big"))
    return offsets


def _mkv(data: bytes) -> list[str]:
    if not data.startswith(b"\x1a\x45\xdf\xa3"):
        return ["MKV: missing EBML header"]
    try:
        pos = 0
        seen_header = False
        while pos < len(data):
            element_id, pos = _ebml_id(data, pos)
            size, pos, unknown = _ebml_size(data, pos)
            if element_id == 0x1A45DFA3:
                seen_header = True
            if unknown:
                break
            if size < 0 or pos + size > len(data):
                return ["MKV: element extends past EOF"]
            pos += size
        if not seen_header:
            return ["MKV: missing EBML header"]
    except (EOFError, ValueError) as exc:
        return [f"MKV: container parse failed ({exc})"]
    zero_run = longest_zero_run(data)
    if zero_run >= 200 and zero_run * 4 >= len(data):
        return ["MKV: large zero-filled region"]
    return []


def _ebml_id(data: bytes, pos: int) -> tuple[int, int]:
    if pos >= len(data):
        raise EOFError("truncated EBML id")
    first = data[pos]
    length = 1
    mask = 0x80
    while length <= 4 and not (first & mask):
        mask >>= 1
        length += 1
    if pos + length > len(data) or first == 0:
        raise ValueError("bad EBML id")
    return int.from_bytes(data[pos : pos + length], "big"), pos + length


def _ebml_size(data: bytes, pos: int) -> tuple[int, int, bool]:
    if pos >= len(data):
        raise EOFError("truncated EBML size")
    first = data[pos]
    length = 1
    mask = 0x80
    while length <= 8 and not (first & mask):
        mask >>= 1
        length += 1
    if pos + length > len(data) or first == 0:
        raise ValueError("bad EBML size")
    raw = int.from_bytes(data[pos : pos + length], "big")
    width = 7 * length
    value = raw & ((1 << width) - 1)
    unknown = value == (1 << width) - 1
    return 0 if unknown else value, pos + length, unknown


def _avi(data: bytes) -> list[str]:
    if len(data) < 12 or data[:4] != b"RIFF" or data[8:12] != b"AVI ":
        return ["AVI: missing RIFF/AVI header"]
    declared = int.from_bytes(data[4:8], "little")
    if declared + 8 > len(data):
        return ["AVI: RIFF size exceeds the file"]
    try:
        problems = _avi_chunks(data, 12, min(len(data), declared + 8))
    except ValueError as exc:
        return [f"AVI: {exc}"]
    return problems


def _avi_chunks(data: bytes, start: int, end: int) -> list[str]:
    problems: list[str] = []
    pos = start
    while pos + 8 <= end:
        chunk_id = data[pos : pos + 4]
        chunk_size = int.from_bytes(data[pos + 4 : pos + 8], "little")
        if chunk_size < 0 or pos + 8 + chunk_size > len(data):
            raise ValueError("truncated chunk")
        payload = data[pos + 8 : pos + 8 + chunk_size]
        if chunk_id == b"LIST" and len(payload) >= 4:
            problems.extend(_avi_chunks(data, pos + 12, pos + 8 + chunk_size))
        elif (
            _avi_media_chunk(chunk_id)
            and len(payload) >= 64
            and payload.count(0) >= int(len(payload) * 0.85)
        ):
            problems.append("AVI: media chunk is zero-filled")
        pos += 8 + chunk_size + (chunk_size & 1)
    return problems


def _avi_media_chunk(chunk_id: bytes) -> bool:
    if len(chunk_id) != 4 or not chunk_id[:2].isdigit():
        return False
    return chunk_id[2:4] in {b"dc", b"db", b"wb"}


def _mutagen_problems(path: Path, kind: str) -> list[str]:
    if kind in {"mkv", "avi"}:
        return []
    try:
        from mutagen.flac import FLAC
        from mutagen.mp3 import MP3
        from mutagen.mp4 import MP4
        from mutagen.oggvorbis import OggVorbis
        from mutagen.wave import WAVE
    except ImportError:
        return []
    parsers = {
        "mp3": MP3,
        "flac": FLAC,
        "ogg": OggVorbis,
        "wav": WAVE,
        "mp4": MP4,
    }
    parser = parsers.get(kind)
    if parser is None:
        return []
    try:
        audio = parser(path)  # type: ignore[no-untyped-call]
    except Exception as exc:
        return [f"{kind}: mutagen could not parse ({type(exc).__name__})"]
    info = getattr(audio, "info", None)
    length = getattr(info, "length", None) if info is not None else None
    if not isinstance(length, (int, float)) or length < 0:
        return [f"{kind}: invalid duration"]
    return []


def _ffmpeg_deep(path: Path) -> tuple[Status | None, list[str]]:
    ffmpeg = find_ffmpeg()
    if ffmpeg is None:
        return None, ["ffmpeg not found; built-in checks only"]
    try:
        proc = subprocess.run(
            [ffmpeg, "-nostdin", "-v", "error", "-i", str(path), "-f", "null", "-"],
            capture_output=True,
            timeout=120,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        return Status.ERROR, [f"ffmpeg failed to run ({type(exc).__name__})"]
    lines = [
        line.strip() for line in proc.stderr.decode("utf-8", "replace").splitlines() if line.strip()
    ]
    if proc.returncode != 0:
        detail = lines[0] if lines else f"exit {proc.returncode}"
        return Status.CORRUPT, [f"ffmpeg: {detail}"]
    if lines:
        return Status.SUSPECT, [f"ffmpeg: {lines[0]}", f"ffmpeg: {len(lines)} error line(s)"]
    return None, []


def _ffprobe_problem(path: Path) -> str | None:
    probe = find_ffprobe()
    if probe is None:
        return None
    try:
        proc = subprocess.run(
            [probe, "-v", "error", "-show_entries", "format=duration", "-of", "json", str(path)],
            capture_output=True,
            timeout=30,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    if proc.returncode != 0:
        text = proc.stderr.decode("utf-8", "replace").strip()
        return text.splitlines()[0] if text else "failed"
    if b'"duration"' not in proc.stdout:
        return "duration missing"
    return None
