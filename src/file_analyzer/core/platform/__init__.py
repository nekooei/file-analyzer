"""Operating-system specific helpers."""

from file_analyzer.core.platform.fsops import (
    FsOps,
    PosixFsOps,
    RecycleTicket,
    WindowsFsOps,
    get_fsops,
)

__all__ = [
    "FsOps",
    "PosixFsOps",
    "RecycleTicket",
    "WindowsFsOps",
    "get_fsops",
]
