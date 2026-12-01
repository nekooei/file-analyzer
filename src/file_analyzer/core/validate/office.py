"""Legacy OLE2 Office documents (``.doc``, ``.xls``, ``.ppt``)."""

from __future__ import annotations

from pathlib import Path
from typing import Protocol, cast

from file_analyzer.core.validate.base import Mode, Status, ValidationResult, make_result
from file_analyzer.core.validate.generic import longest_zero_run

VERSION = "1"


class _Stream(Protocol):
    def read(self) -> bytes: ...


class _Ole(Protocol):
    def listdir(self) -> list[list[str]]: ...

    def close(self) -> None: ...

    def get_size(self, name: str) -> int: ...

    def openstream(self, name: str) -> _Stream: ...

_REQUIRED: dict[str, tuple[str, ...]] = {
    ".doc": ("WordDocument",),
    ".xls": ("Workbook", "Book"),
    ".ppt": ("PowerPoint Document",),
}
_KNOWN = tuple(dict.fromkeys(name for names in _REQUIRED.values() for name in names))


class OleValidator:
    """Parse an OLE2 compound file and require the streams for its extension."""

    name = "ole2"
    version = VERSION
    extensions = frozenset({".doc", ".xls", ".ppt"})
    mime = "application/x-ole-storage"

    def validate(self, path: Path, mode: Mode) -> ValidationResult:
        return validate_ole(path, mode)


def validate_ole(path: Path, mode: Mode) -> ValidationResult:
    """Validate a legacy Office document."""
    del mode  # structure checks are the same in quick and deep mode
    try:
        import olefile  # type: ignore[import-untyped]
    except ImportError:
        return make_result(
            Status.UNSUPPORTED,
            "ole2",
            VERSION,
            ["OLE2: olefile is not installed"],
        )

    try:
        ole = cast(_Ole, olefile.OleFileIO(str(path)))
    except OSError as exc:
        return make_result(
            Status.CORRUPT,
            "ole2",
            VERSION,
            [f"unreadable: {exc.strerror or exc}"],
            score=95,
        )
    except Exception as exc:
        return make_result(
            Status.CORRUPT,
            "ole2",
            VERSION,
            [f"OLE2: structure invalid ({type(exc).__name__}: {exc})"],
            score=93,
        )

    try:
        present = {"/".join(parts) for parts in ole.listdir()}
        ext = path.suffix.lower()
        evidence: list[str] = []
        wanted = _REQUIRED.get(ext)
        opened: bytes | None = None
        if wanted:
            if not any(name in present for name in wanted):
                joined = " or ".join(wanted)
                evidence.append(f"OLE2: missing {joined} stream")
            else:
                chosen = next(name for name in wanted if name in present)
                opened = _read_stream(ole, chosen, evidence)
                _check_declared_size(ole, chosen, opened, evidence)
        elif not any(name in present for name in _KNOWN):
            evidence.append("OLE2: no recognized Office stream")
        else:
            chosen = next(name for name in _KNOWN if name in present)
            opened = _read_stream(ole, chosen, evidence)
            _check_declared_size(ole, chosen, opened, evidence)
        if (
            opened is not None
            and longest_zero_run(opened) >= 512
            and longest_zero_run(opened) >= max(1, len(opened) // 5)
        ):
            evidence.append("OLE2: stream contains a large zero-filled run")
    finally:
        ole.close()

    details: dict[str, object] = {"streams": sorted(present)}
    if any(
        item.startswith("OLE2: missing") or item.startswith("OLE2: structure") for item in evidence
    ):
        return make_result(Status.CORRUPT, "ole2", VERSION, evidence, score=90, details=details)
    if any("zero-filled" in item or "no recognized" in item for item in evidence):
        return make_result(Status.SUSPECT, "ole2", VERSION, evidence, score=68, details=details)
    if evidence:
        return make_result(Status.SUSPECT, "ole2", VERSION, evidence, score=60, details=details)
    return make_result(Status.OK, "ole2", VERSION, [], score=100, details=details)


def _check_declared_size(ole: _Ole, name: str, data: bytes | None, evidence: list[str]) -> None:
    if data is None:
        return
    try:
        declared = int(ole.get_size(name))
    except Exception:
        return
    if declared > len(data):
        evidence.append(
            f"OLE2: {name} is shorter than its declared size ({len(data)} < {declared})"
        )


def _read_stream(ole: _Ole, name: str, evidence: list[str]) -> bytes | None:
    try:
        data = ole.openstream(name).read()
    except Exception as exc:
        evidence.append(f"OLE2: cannot read {name} ({type(exc).__name__}: {exc})")
        return None
    if not isinstance(data, (bytes, bytearray)):
        evidence.append(f"OLE2: {name} did not return bytes")
        return None
    return bytes(data)
