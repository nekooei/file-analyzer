"""Pick a format validator and always run the generic checks with it."""

from __future__ import annotations

from pathlib import Path

from file_analyzer.core.validate.archive import ARCHIVE_VALIDATORS
from file_analyzer.core.validate.base import Mode, Status, ValidationResult, Validator, make_result
from file_analyzer.core.validate.generic import (
    GENERIC_VERSION,
    NATURAL_EXTENSIONS,
    file_extension,
    run_generic,
)
from file_analyzer.core.validate.images import IMAGE_VALIDATORS
from file_analyzer.core.validate.media import MEDIA_VALIDATORS
from file_analyzer.core.validate.office import OleValidator
from file_analyzer.core.validate.pdf import PdfValidator
from file_analyzer.core.validate.text import TextValidator
from file_analyzer.core.validate.zipfmt import ZipValidator

_SEVERITY = {
    Status.OK: 0,
    Status.UNSUPPORTED: 1,
    Status.ERROR: 2,
    Status.SUSPECT: 3,
    Status.CORRUPT: 4,
}


class Registry:
    """Map sniffed types and extensions to validators."""

    def __init__(self) -> None:
        self._by_name: dict[str, Validator] = {}
        self._by_ext: dict[str, Validator] = {}

    def register(self, validator: Validator) -> None:
        self._by_name[validator.name] = validator
        for extension in validator.extensions:
            self._by_ext.setdefault(extension.lower(), validator)

    def pick(self, sniffed: str | None, extension: str) -> tuple[Validator | None, str | None]:
        """Return the validator and a mismatch sentence, if the suffix disagrees."""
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


_DEFAULT: Registry | None = None


def get_registry() -> Registry:
    """Return the process-wide validator registry."""
    global _DEFAULT
    if _DEFAULT is None:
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
        _DEFAULT = registry
    return _DEFAULT


def validate_file(
    path: Path | str,
    mode: Mode = Mode.QUICK,
    registry: Registry | None = None,
) -> ValidationResult:
    """Run generic checks and the matching format validator.

    A missing optional library becomes ``unsupported``. An unreadable file is
    ``corrupt``. Extension/type mismatches are evidence and downgrade a clean
    decode to ``suspect`` so a renamed file is not reported as healthy.
    """
    target = Path(path)
    chosen = registry or get_registry()
    generic = run_generic(target)
    if generic.unreadable:
        return generic.to_result()

    extension = file_extension(target)
    validator, mismatch = chosen.pick(generic.sniffed, extension)
    extra = [mismatch] if mismatch else []
    if validator is None:
        return _finish(generic.status, generic.evidence, extra, None, generic.details, mode)

    try:
        formatted = validator.validate(target, mode)
    except Exception as exc:
        formatted = make_result(
            Status.ERROR,
            validator.name,
            validator.version,
            [f"{validator.name}: validator raised {type(exc).__name__}: {exc}"],
            score=0,
        )
    return _finish(
        generic.status,
        generic.evidence,
        extra,
        formatted,
        generic.details,
        mode,
    )


def _finish(
    generic_status: Status,
    generic_evidence: tuple[str, ...],
    extra: list[str],
    formatted: ValidationResult | None,
    generic_details: dict[str, object],
    mode: Mode,
) -> ValidationResult:
    status: Status
    if formatted is None:
        status = Status.UNSUPPORTED if generic_status == Status.OK else generic_status
        evidence = [*generic_evidence, *extra]
        if status == Status.UNSUPPORTED and not evidence:
            evidence.append("no format validator for this file")
        name = "generic"
        version = GENERIC_VERSION
        format_status: Status | None = None
        format_details: dict[str, object] = {}
    else:
        status = _worse(generic_status, formatted.status)
        if extra and status == Status.OK:
            status = Status.SUSPECT
        evidence = [*generic_evidence, *extra, *formatted.evidence]
        name = formatted.validator
        version = formatted.version
        format_status = formatted.status
        format_details = dict(formatted.details)

    disagree = False
    if format_status is not None and {generic_status, format_status} == {Status.OK, Status.SUSPECT}:
        disagree = True
    details: dict[str, object] = {
        **generic_details,
        **format_details,
        "generic_status": generic_status.value,
        "format_status": None if format_status is None else format_status.value,
        "validators_disagree": disagree,
        "mode": mode.value,
    }
    score = {
        Status.OK: 100,
        Status.SUSPECT: 65,
        Status.CORRUPT: 92,
        Status.ERROR: 0,
        Status.UNSUPPORTED: 0,
    }[status]
    return make_result(status, name, version, evidence, score=score, details=details)


def _worse(left: Status, right: Status) -> Status:
    return left if _SEVERITY[left] >= _SEVERITY[right] else right
