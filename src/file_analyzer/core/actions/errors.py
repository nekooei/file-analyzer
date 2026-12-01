"""Errors raised by the safe-actions engine."""

from __future__ import annotations


class ActionsError(Exception):
    """Base error for planning, execution, and undo."""


class PlanError(ActionsError):
    """The merge plan could not be built."""


class GuardrailError(ActionsError):
    """A hard safety guardrail refused the operation."""


class VerifyError(ActionsError):
    """A hash or file-identity check failed."""


class RecycleError(ActionsError):
    """Recycling a file or restoring it from the bin failed."""


class JournalError(ActionsError):
    """The action journal is missing data or is inconsistent."""


class UndoError(ActionsError):
    """An operation could not be undone."""
