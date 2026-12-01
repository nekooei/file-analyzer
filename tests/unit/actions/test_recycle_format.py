"""$I v1 and v2 records, including long and non-ASCII paths."""

from __future__ import annotations

from file_analyzer.core.platform.win.recycle import (
    encode_i_file,
    filetime_to_unix,
    parse_i_file,
    unix_to_filetime,
)


def test_v1_roundtrip_is_544_bytes() -> None:
    path = r"C:\Users\Public\notes.txt"
    filetime = unix_to_filetime(1_700_000_000)
    payload = encode_i_file(path, 42, filetime, version=1)
    assert len(payload) == 544
    record = parse_i_file(payload)
    assert record.version == 1
    assert record.size == 42
    assert record.original_path == path
    assert abs(record.deleted_at_unix - filetime_to_unix(filetime)) < 1e-4


def test_v2_roundtrip_includes_nul_in_the_character_count() -> None:
    path = "D:\\پوشه\\گزارش نهایی.txt"
    filetime = unix_to_filetime(1_700_000_123.5)
    payload = encode_i_file(path, 99, filetime, version=2)
    chars = int.from_bytes(payload[24:28], "little")
    encoded = path.encode("utf-16le") + b"\x00\x00"
    assert chars == len(encoded) // 2
    record = parse_i_file(payload)
    assert record.version == 2
    assert record.original_path == path
    assert record.size == 99


def test_v2_parser_accepts_a_byte_length_field() -> None:
    path = "C:\\" + ("n" * 300) + ".bin"
    raw = path.encode("utf-16le") + b"\x00\x00"
    payload = b"".join(
        [
            (2).to_bytes(8, "little"),
            (5).to_bytes(8, "little"),
            unix_to_filetime(10).to_bytes(8, "little"),
            len(raw).to_bytes(4, "little"),
            raw,
        ]
    )
    assert parse_i_file(payload).original_path == path
