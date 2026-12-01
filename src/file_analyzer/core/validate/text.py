"""Text, CSV, JSON, and XML validators."""

from __future__ import annotations

import json
from pathlib import Path
from xml.etree import ElementTree

from file_analyzer.core.validate.base import Mode, Status, ValidationResult, make_result

VERSION = "1"

_JSON = frozenset({".json"})
_XML = frozenset({".xml", ".xsl", ".xsd", ".svg"})
_TEXT = frozenset({".txt", ".csv", ".tsv", ".json", ".xml", ".html", ".htm", ".md", ".log", ".svg"})


class TextValidator:
    """Decode text and parse JSON or XML when the extension says so."""

    name = "text"
    version = VERSION
    extensions = _TEXT
    mime = "text/plain"

    def validate(self, path: Path, mode: Mode) -> ValidationResult:
        del mode
        return validate_text(path)


def validate_text(path: Path) -> ValidationResult:
    """Validate a text-like file."""
    try:
        data = path.read_bytes()
    except OSError as exc:
        return make_result(
            Status.CORRUPT,
            "text",
            VERSION,
            [f"unreadable: {exc.strerror or exc}"],
            score=95,
        )
    decoded, encoding, problems = _decode(data)
    ext = path.suffix.lower()
    if decoded is None:
        return make_result(
            Status.CORRUPT, "text", VERSION, problems, score=90, details={"encoding": encoding}
        )
    if ext in _JSON:
        try:
            json.loads(decoded)
        except json.JSONDecodeError as exc:
            problems.append(f"JSON: parse failed ({exc.msg})")
    if ext in _XML:
        try:
            ElementTree.fromstring(decoded.encode("utf-8"))
        except ElementTree.ParseError as exc:
            problems.append(f"XML: parse failed ({exc})")
    if problems:
        return make_result(
            Status.CORRUPT, "text", VERSION, problems, score=88, details={"encoding": encoding}
        )
    return make_result(Status.OK, "text", VERSION, [], score=100, details={"encoding": encoding})


def _decode(data: bytes) -> tuple[str | None, str, list[str]]:
    if data.startswith(b"\xff\xfe") or data.startswith(b"\xfe\xff"):
        try:
            return data.decode("utf-16"), "utf-16", []
        except UnicodeError as exc:
            return None, "utf-16", [f"text: UTF-16 decode failed ({exc})"]
    if data.startswith(b"\xef\xbb\xbf"):
        try:
            return data.decode("utf-8-sig"), "utf-8", []
        except UnicodeError as exc:
            return None, "utf-8", [f"text: UTF-8 decode failed ({exc})"]
    if b"\x00" in data:
        if len(data) % 2 == 0:
            for encoding in ("utf-16-le", "utf-16-be"):
                try:
                    text = data.decode(encoding)
                except UnicodeError:
                    continue
                if "\x00" not in text:
                    return text, encoding, []
        return None, "unknown", ["text: NUL byte in a text file"]
    try:
        return data.decode("utf-8"), "utf-8", []
    except UnicodeError as exc:
        return None, "utf-8", [f"text: UTF-8 decode failed ({exc})"]
