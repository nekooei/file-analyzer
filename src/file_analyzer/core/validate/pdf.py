from __future__ import annotations

from ..models import Status, ValidationResult

NAME = "pdf"
VERSION = 1
EXTENSIONS = {".pdf"}
_TAIL = 2048


def validate(path: str, size: int, ext: str) -> ValidationResult:
    with open(path, "rb") as f:
        head = f.read(1024)
        f.seek(max(0, size - _TAIL))
        tail = f.read()
    if b"%PDF-" not in head:
        return ValidationResult(Status.CORRUPT, NAME, "Missing %PDF- header", VERSION)
    if b"%%EOF" not in tail:
        return ValidationResult(
            Status.CORRUPT, NAME, "Missing %%EOF trailer (file is likely truncated)", VERSION
        )
    if b"startxref" not in tail:
        return ValidationResult(
            Status.SUSPECT, NAME, "No startxref before %%EOF (xref table may be damaged)", VERSION
        )
    return ValidationResult(Status.OK, NAME, "Header and trailer present", VERSION)
