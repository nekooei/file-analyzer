"""Shared types for format validators."""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import StrEnum
from pathlib import Path
from typing import Protocol, runtime_checkable


class Status(StrEnum):
    """Validator verdict.

    ``ok`` is a healthy file. ``suspect`` is likely damaged but not proven.
    ``corrupt`` is a structural or decode failure. ``unsupported`` means no
    checker applies (or an optional library is missing). ``error`` means the
    checker itself failed, timed out, or crashed.
    """

    OK = "ok"
    SUSPECT = "suspect"
    CORRUPT = "corrupt"
    UNSUPPORTED = "unsupported"
    ERROR = "error"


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


@dataclass(frozen=True, slots=True)
class ValidationResult:
    """Outcome of checking one file.

    ``score`` is confidence in ``status``, from 0 to 100. It is not a health
    score: a corrupt file with clear evidence scores high.
    """

    status: Status
    score: int
    validator: str
    version: str
    evidence: list[str] = field(default_factory=list)
    details: dict[str, object] = field(default_factory=dict)

    def __post_init__(self) -> None:
        if not isinstance(self.score, int) or isinstance(self.score, bool):
            raise TypeError("score must be an int")
        if not 0 <= self.score <= 100:
            raise ValueError("score must be between 0 and 100")
        object.__setattr__(self, "evidence", [str(item) for item in self.evidence])
        object.__setattr__(self, "details", dict(self.details))


def make_result(
    status: Status,
    validator: str,
    version: str,
    evidence: list[str] | None = None,
    *,
    score: int | None = None,
    details: dict[str, object] | None = None,
) -> ValidationResult:
    """Build a result, filling in the default confidence for ``status``."""
    chosen = _DEFAULT_SCORE[status] if score is None else score
    return ValidationResult(
        status=status,
        score=chosen,
        validator=validator,
        version=version,
        evidence=list(evidence or []),
        details=dict(details or {}),
    )


@runtime_checkable
class Validator(Protocol):
    """One format checker.

    ``extensions`` are lowercase suffixes including the dot (``.jpg``).
    ``mime`` is advisory. ``validate`` must not raise for bad input; I/O and
    parse failures become a :class:`ValidationResult`.
    """

    name: str
    version: str
    extensions: frozenset[str]
    mime: str

    def validate(self, path: Path, mode: Mode) -> ValidationResult:
        """Check ``path``."""
        ...
