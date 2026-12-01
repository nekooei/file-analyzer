"""Validation table definition for the catalog store.

The store milestone owns migrations. This constant is the column contract
validators write and the store should adopt.
"""

from __future__ import annotations

import json
from datetime import UTC, datetime
from typing import cast

from file_analyzer.core.validate.base import ValidationResult

VALIDATION_SCHEMA_SQL = """\
CREATE TABLE IF NOT EXISTS validation (
    file_id INTEGER NOT NULL,
    validator TEXT NOT NULL,
    version TEXT NOT NULL,
    status TEXT NOT NULL CHECK (
        status IN ('ok', 'suspect', 'corrupt', 'unsupported', 'error')
    ),
    score INTEGER NOT NULL CHECK (score >= 0 AND score <= 100),
    details_json TEXT NOT NULL,
    checked_at TEXT NOT NULL,
    PRIMARY KEY (file_id, validator)
);
"""


def validation_row(
    file_id: int,
    result: ValidationResult,
    *,
    checked_at: str | None = None,
) -> dict[str, object]:
    """Serialize a result into the ``validation`` columns."""
    payload = {"evidence": list(result.evidence), "details": result.details}
    return {
        "file_id": file_id,
        "validator": result.validator,
        "version": result.version,
        "status": result.status.value,
        "score": result.score,
        "details_json": json.dumps(payload, sort_keys=True, default=str),
        "checked_at": checked_at or datetime.now(UTC).isoformat(),
    }


def parse_details_json(details_json: str) -> dict[str, object]:
    """Inverse of the ``details_json`` column, for tests and the store."""
    loaded = json.loads(details_json)
    if not isinstance(loaded, dict):
        raise ValueError("details_json must be an object")
    return cast(dict[str, object], loaded)
