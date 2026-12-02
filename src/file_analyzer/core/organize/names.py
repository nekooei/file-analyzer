"""File-name pieces shared by the inventory and the move rules."""

from __future__ import annotations


def split_name(filename: str) -> tuple[str, str]:
    """Return ``(stem, extension)``.

    The extension has no dot and is lowercased. ``archive.tar.gz`` yields
    ``("archive.tar", "gz")``. A leading-dot name such as ``.gitignore`` has
    no extension.
    """
    if filename.startswith(".") and filename.count(".") == 1:
        return filename, ""
    stem, dot, ext = filename.rpartition(".")
    if not stem or not dot or not ext:
        return filename, ""
    return stem, ext.casefold()
