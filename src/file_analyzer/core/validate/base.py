"""Shared types for format validators.

:class:`Status` and :class:`ValidationResult` are the engine's public types.
``evidence`` / ``score`` / ``details`` extend that result; existing callers that
pass ``(status, validator, detail, version)`` stay valid.
"""

from __future__ import annotations

from enum import StrEnum

from ..models import Status, ValidationResult

__all__ = ["Mode", "Status", "ValidationResult", "make_result"]


class Mode(StrEnum):
    """How thorough a check should be."""

    QUICK = "quick"
    DEEP = "deep"


_DEFAULT_SCORE: dict[Status, int] = {
    Status.OK: 100,
    Status.SUSPECT: 65,
    Status.CORRUPT: 90,
    Status.UNSUPPORTED: 0,
    Status.ERROR: 0,
}


def make_result(
    status: Status,
    validator: str,
    version: str | int,
    evidence: list[str] | None = None,
    *,
    score: int | None = None,
    details: dict[str, object] | None = None,
) -> ValidationResult:
    """Build a result, filling in the default confidence for ``status``."""
    chosen = _DEFAULT_SCORE[status] if score is None else score
    if not isinstance(chosen, int) or isinstance(chosen, bool) or not 0 <= chosen <= 100:
        raise ValueError("score must be an int between 0 and 100")
    lines = tuple(str(item) for item in (evidence or []))
    if isinstance(version, int) and not isinstance(version, bool):
        ver = version
    elif isinstance(version, str) and version.isdigit():
        ver = int(version)
    else:
        ver = 1
    return ValidationResult(
        status,
        validator,
        "; ".join(lines),
        ver,
        lines,
        chosen,
        dict(details or {}),
    )
