"""Pick a format validator (magic bytes, then extension) and run generic checks."""

from __future__ import annotations

import os
from pathlib import Path
from typing import Protocol

from ..models import Status, ValidationResult
from .archive import ARCHIVE_VALIDATORS
from .base import Mode, make_result
from .generic import (
    _FTYP_EXTS,
    CONTAINER_ONLY_EXTS,
    GENERIC_VERSION,
    NATURAL_EXTENSIONS,
    SIGNATURES,
    file_extension,
    header_matches,
    run_generic,
    sniff_type,
)
from .images import IMAGE_VALIDATORS
from .media import MEDIA_VALIDATORS
from .office import OleValidator
from .pdf import PdfValidator
from .text import TextValidator
from .zipfmt import ZipValidator

_SEVERITY = {
    Status.OK: 0,
    Status.UNSUPPORTED: 1,
    Status.ERROR: 2,
    Status.SUSPECT: 3,
    Status.CORRUPT: 4,
}

_SCORE = {
    Status.OK: 100,
    Status.SUSPECT: 65,
    Status.CORRUPT: 92,
    Status.ERROR: 0,
    Status.UNSUPPORTED: 0,
}


class Validator(Protocol):
    name: str
    version: int
    extensions: frozenset[str]

    def validate(self, path: Path, mode: Mode) -> ValidationResult: ...


class Registry:
    """Map sniffed types and extensions to validators."""

    def __init__(self) -> None:
        self._by_name: dict[str, Validator] = {}
        self._by_ext: dict[str, Validator] = {}

    def register(self, validator: Validator) -> None:
        name = str(validator.name)
        self._by_name[name] = validator
        for extension in validator.extensions:
            self._by_ext.setdefault(str(extension).lower(), validator)

    def pick(self, sniffed: str | None, extension: str) -> tuple[Validator | None, str | None]:
        """Return the validator and a mismatch sentence, if the suffix disagrees."""
        if extension in CONTAINER_ONLY_EXTS:
            return None, None
        mismatch: str | None = None
        if sniffed:
            natural = NATURAL_EXTENSIONS.get(sniffed, frozenset())
            if extension not in natural:
                shown = extension or "(none)"
                mismatch = f"extension {shown} does not match sniffed type {sniffed}"
            validator = self._by_name.get(sniffed)
            if validator is not None:
                return validator, mismatch
            return None, mismatch
        return self._by_ext.get(extension), None

    def known_extension(self, extension: str) -> bool:
        return extension in self._by_ext or extension in SIGNATURES or extension in _FTYP_EXTS


def _build_default() -> Registry:
    registry = Registry()
    for validator in (
        *IMAGE_VALIDATORS,
        PdfValidator(),
        ZipValidator(),
        OleValidator(),
        *ARCHIVE_VALIDATORS,
        *MEDIA_VALIDATORS,
        TextValidator(),
    ):
        registry.register(validator)
    return registry


_DEFAULT = _build_default()


def get_registry() -> Registry:
    """Return the process-wide validator registry."""
    return _DEFAULT


def _version_of(validator: Validator | None) -> int:
    if validator is None:
        return 0
    version = getattr(validator, "version", 1)
    if isinstance(version, int) and not isinstance(version, bool):
        return version
    if isinstance(version, str) and version.isdigit():
        return int(version)
    return 1


VALIDATOR_SET_VERSION = GENERIC_VERSION * 1000 + sum(
    _version_of(v) for v in _DEFAULT._by_name.values()
)


def validator_version(path: str, mode: Mode = Mode.QUICK) -> int:
    """Cache key. Bumps when generic checks, the format checker, or the mode change."""
    ext = file_extension(Path(path))
    sniffed: str | None = None
    try:
        with open(path, "rb") as handle:
            sniffed = sniff_type(handle.read(8192))
    except OSError:
        sniffed = None
    validator, _mismatch = _DEFAULT.pick(sniffed, ext)
    flag = 1 if mode is Mode.DEEP else 0
    return flag * 1_000_000 + GENERIC_VERSION * 1000 + _version_of(validator)


def validate_file(
    path: str | Path,
    size: int | Mode | None = None,
    mode: Mode = Mode.QUICK,
    registry: Registry | None = None,
) -> ValidationResult:
    """Run generic checks plus the format validator.

    Magic bytes select the checker when they are recognized; otherwise the
    extension does. Never raises for a bad file: problems become a status.
    A timeout is not handled here; the process pool turns that into ``error``.
    """
    if isinstance(size, Mode):
        mode = size
        size = None
    target = Path(path)
    chosen = registry or _DEFAULT
    version = validator_version(str(target), mode)
    ext = file_extension(target)
    try:
        if size is None:
            size = os.stat(target).st_size
        if size == 0:
            status = Status.CORRUPT if chosen.known_extension(ext) else Status.SUSPECT
            return _stamp(
                make_result(status, "generic", version, ["File is empty (0 bytes)"]),
                version,
            )
        report = run_generic(target)
        if report.unreadable or report.status is Status.CORRUPT:
            return _stamp(report.to_result(), version)
        matched = header_matches(ext, report.head)
        if matched is False:
            return _stamp(
                make_result(
                    Status.CORRUPT,
                    "generic",
                    version,
                    [
                        f"Header does not match {ext} signature "
                        f"(overwritten or not a {ext} file)"
                    ],
                ),
                version,
            )
        validator, mismatch = chosen.pick(report.sniffed, ext)
        extra = [mismatch] if mismatch else []
        if validator is None:
            status = Status.UNSUPPORTED if report.status is Status.OK else report.status
            evidence = [*report.evidence, *extra]
            if status is Status.UNSUPPORTED and not evidence:
                evidence.append("No format validator for this type")
            return _stamp(
                make_result(status, "generic", version, evidence, details=dict(report.details)),
                version,
            )
        try:
            formatted = _call(validator, target, mode)
        except Exception as exc:
            formatted = make_result(
                Status.ERROR,
                str(getattr(validator, "name", "internal")),
                version,
                [f"Validator crashed: {exc!r}"],
                score=0,
            )
        status = _worse(report.status, formatted.status)
        evidence = [*report.evidence, *extra, *formatted.evidence]
        if extra and status is Status.OK:
            status = Status.SUSPECT
        details: dict[str, object] = {
            **report.details,
            **dict(formatted.details),
            "generic_status": report.status.value,
            "format_status": formatted.status.value,
            "validators_disagree": {report.status, formatted.status} == {Status.OK, Status.SUSPECT},
            "mode": mode.value,
        }
        return _stamp(
            make_result(
                status,
                formatted.validator,
                version,
                evidence,
                score=_SCORE[status],
                details=details,
            ),
            version,
        )
    except (FileNotFoundError, PermissionError) as exc:
        return ValidationResult(Status.ERROR, "io", f"Cannot open: {exc}", version)
    except OSError as exc:
        return ValidationResult(Status.CORRUPT, "io", f"Read error: {exc}", version)
    except Exception as exc:
        return ValidationResult(Status.ERROR, "internal", f"Validator crashed: {exc!r}", version)


def _call(validator: Validator, path: Path, mode: Mode) -> ValidationResult:
    fn = validator.validate
    result = fn(path, mode)
    if not isinstance(result, ValidationResult):
        raise TypeError(f"{validator!r} returned {type(result).__name__}")
    return result


def _stamp(result: ValidationResult, version: int) -> ValidationResult:
    if result.version == version:
        return result
    return ValidationResult(
        result.status,
        result.validator,
        result.detail,
        version,
        result.evidence,
        result.score,
        dict(result.details),
    )


def _worse(left: Status, right: Status) -> Status:
    return left if _SEVERITY[left] >= _SEVERITY[right] else right
