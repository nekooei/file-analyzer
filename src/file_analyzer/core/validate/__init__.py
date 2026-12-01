"""Corruption detection: generic checks, format validators, and copy comparison."""

from file_analyzer.core.validate.base import Mode, Status, ValidationResult, Validator
from file_analyzer.core.validate.compare import RelativeEvidence, compare_copies
from file_analyzer.core.validate.pool import validate_many
from file_analyzer.core.validate.registry import Registry, get_registry, validate_file
from file_analyzer.core.validate.schema import VALIDATION_SCHEMA_SQL, validation_row

__all__ = [
    "VALIDATION_SCHEMA_SQL",
    "Mode",
    "Registry",
    "RelativeEvidence",
    "Status",
    "ValidationResult",
    "Validator",
    "compare_copies",
    "get_registry",
    "validate_file",
    "validate_many",
    "validation_row",
]
