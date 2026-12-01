from __future__ import annotations

from PySide6.QtGui import QColor

from ..core.models import GroupState, Status


def human_size(n: float) -> str:
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if abs(n) < 1024 or unit == "TB":
            return f"{n:,.0f} {unit}" if unit == "B" else f"{n:,.1f} {unit}"
        n /= 1024
    return f"{n:.1f} TB"


STATUS_COLORS = {
    Status.OK: QColor("#1b7f3b"),
    Status.UNSUPPORTED: QColor("#666666"),
    Status.SUSPECT: QColor("#b26a00"),
    Status.ERROR: QColor("#8a2be2"),
    Status.CORRUPT: QColor("#c62828"),
}

STATUS_LABELS = {
    Status.OK: "OK",
    Status.UNSUPPORTED: "Not checked",
    Status.SUSPECT: "Suspect",
    Status.ERROR: "Error",
    Status.CORRUPT: "Corrupt",
}

STATE_LABELS = {
    GroupState.READY: "Ready to merge",
    GroupState.NEEDS_REVIEW: "Needs review",
    GroupState.NO_HEALTHY_COPY: "No healthy copy",
}
