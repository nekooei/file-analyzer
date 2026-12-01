from __future__ import annotations

import os
from collections.abc import Callable

from ..models import Status, ValidationResult
from . import generic, images, pdf, zipfmt

ValidatorFn = Callable[[str, int, str], ValidationResult]

_FORMATS: list[tuple[set[str], ValidatorFn, int]] = [
    (images.EXTENSIONS, images.validate, images.VERSION),
    (zipfmt.EXTENSIONS, zipfmt.validate, zipfmt.VERSION),
    (pdf.EXTENSIONS, pdf.validate, pdf.VERSION),
]

_BY_EXT: dict[str, tuple[ValidatorFn, int]] = {
    ext: (fn, ver) for exts, fn, ver in _FORMATS for ext in exts
}

# Bump when generic checks change so cached results are recomputed.
GENERIC_VERSION = 1
VALIDATOR_SET_VERSION = GENERIC_VERSION * 1000 + sum(v for _, _, v in _FORMATS)


def validator_version(path: str) -> int:
    ext = os.path.splitext(path)[1].lower()
    fmt = _BY_EXT.get(ext)
    return GENERIC_VERSION * 1000 + (fmt[1] if fmt else 0)


def validate_file(path: str, size: int | None = None) -> ValidationResult:
    """Run generic checks plus the format validator for the file's extension.

    Never raises for file problems; they become a status instead.
    """
    version = validator_version(path)
    ext = os.path.splitext(path)[1].lower()
    try:
        if size is None:
            size = os.stat(path).st_size
        finding = generic.check_generic(path, size, ext)
        if finding is not None:
            return _versioned(finding, version)
        fmt = _BY_EXT.get(ext)
        if fmt is None:
            return ValidationResult(
                Status.UNSUPPORTED, "generic", "No format validator for this type", version
            )
        return _versioned(fmt[0](path, size, ext), version)
    except (FileNotFoundError, PermissionError) as exc:
        return ValidationResult(Status.ERROR, "io", f"Cannot open: {exc}", version)
    except OSError as exc:
        # Read failures mid-file usually mean bad sectors: the strongest corruption signal.
        return ValidationResult(Status.CORRUPT, "io", f"Read error: {exc}", version)
    except Exception as exc:  # a validator bug must not abort the scan
        return ValidationResult(Status.ERROR, "internal", f"Validator crashed: {exc!r}", version)


def _versioned(r: ValidationResult, version: int) -> ValidationResult:
    return ValidationResult(r.status, r.validator, r.detail, version)
