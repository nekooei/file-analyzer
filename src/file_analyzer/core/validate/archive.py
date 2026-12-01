"""Compressed streams and non-ZIP archives: gzip, bzip2, xz, tar, 7z, rar."""

from __future__ import annotations

import bz2
import gzip
import lzma
import tarfile
from pathlib import Path

from file_analyzer.core.validate.base import Mode, Status, ValidationResult, make_result

VERSION = "1"
_CHUNK = 1 << 20


class _ArchiveValidator:
    version = VERSION

    def __init__(self, name: str, extensions: frozenset[str], mime: str) -> None:
        self.name = name
        self.extensions = extensions
        self.mime = mime

    def validate(self, path: Path, mode: Mode) -> ValidationResult:
        handler = _HANDLERS[self.name]
        return handler(path, mode, self.name, self.version)


GZIP = _ArchiveValidator("gzip", frozenset({".gz", ".gzip", ".tgz", ".tar.gz"}), "application/gzip")
BZIP2 = _ArchiveValidator(
    "bz2",
    frozenset({".bz2", ".bzip2", ".tbz2", ".tar.bz2"}),
    "application/x-bzip2",
)
XZ = _ArchiveValidator("xz", frozenset({".xz", ".txz", ".tar.xz"}), "application/x-xz")
TAR = _ArchiveValidator("tar", frozenset({".tar"}), "application/x-tar")
SEVENZ = _ArchiveValidator("7z", frozenset({".7z"}), "application/x-7z-compressed")
RAR = _ArchiveValidator("rar", frozenset({".rar"}), "application/vnd.rar")
ARCHIVE_VALIDATORS = (GZIP, BZIP2, XZ, TAR, SEVENZ, RAR)


def _gzip(path: Path, mode: Mode, name: str, version: str) -> ValidationResult:
    return _compressed(path, mode, name, version, gzip.open, _wants_tar(path))


def _bz2(path: Path, mode: Mode, name: str, version: str) -> ValidationResult:
    return _compressed(path, mode, name, version, bz2.open, _wants_tar(path))


def _xz(path: Path, mode: Mode, name: str, version: str) -> ValidationResult:
    return _compressed(path, mode, name, version, lzma.open, _wants_tar(path))


def _tar(path: Path, mode: Mode, name: str, version: str) -> ValidationResult:
    return _read_tar(path, mode, name, version, None)


def _sevenz(path: Path, mode: Mode, name: str, version: str) -> ValidationResult:
    del mode
    try:
        import py7zr
    except ImportError:
        return make_result(
            Status.UNSUPPORTED,
            name,
            version,
            ["7z: py7zr is not installed"],
            details={"magic_ok": _magic_ok(path, b"7z\xbc\xaf\x27\x1c")},
        )
    try:
        with py7zr.SevenZipFile(path, mode="r") as archive:
            names = archive.getnames()
            bad = archive.testzip()
    except OSError as exc:
        return make_result(
            Status.CORRUPT, name, version, [f"unreadable: {exc.strerror or exc}"], score=95
        )
    except Exception as exc:
        return make_result(
            Status.CORRUPT,
            name,
            version,
            [f"7z: integrity test failed ({type(exc).__name__}: {exc})"],
            score=92,
        )
    if bad:
        return make_result(
            Status.CORRUPT,
            name,
            version,
            [f"7z: CRC failed for {bad}"],
            score=93,
            details={"members": len(names)},
        )
    return make_result(Status.OK, name, version, [], score=100, details={"members": len(names)})


def _rar(path: Path, mode: Mode, name: str, version: str) -> ValidationResult:
    del mode
    try:
        header = path.read_bytes()[:16]
    except OSError as exc:
        return make_result(
            Status.CORRUPT, name, version, [f"unreadable: {exc.strerror or exc}"], score=95
        )
    if not header.startswith(b"Rar!\x1a\x07"):
        return make_result(Status.CORRUPT, name, version, ["RAR: missing RAR signature"], score=90)
    try:
        import rarfile  # type: ignore[import-not-found]
    except ImportError:
        return make_result(
            Status.UNSUPPORTED,
            name,
            version,
            ["RAR: rarfile/unrar is not installed; magic only"],
            details={"magic_ok": True},
        )
    try:
        with rarfile.RarFile(str(path)) as archive:
            bad = archive.testrar() if hasattr(archive, "testrar") else None
            names = archive.namelist()
    except Exception as exc:
        return make_result(
            Status.CORRUPT,
            name,
            version,
            [f"RAR: integrity test failed ({type(exc).__name__}: {exc})"],
            score=90,
        )
    if bad:
        return make_result(Status.CORRUPT, name, version, [f"RAR: CRC failed for {bad}"], score=90)
    return make_result(Status.OK, name, version, [], score=100, details={"members": len(names)})


def _compressed(
    path: Path,
    mode: Mode,
    name: str,
    version: str,
    opener: object,
    as_tar: bool,
) -> ValidationResult:
    label = {"gzip": "gzip", "bz2": "bzip2", "xz": "xz"}.get(name, name)
    try:
        if as_tar:
            return _read_tar(path, mode, name, version, opener)
        open_fn = opener
        with open_fn(path, "rb") as handle:  # type: ignore[operator]
            while handle.read(_CHUNK):
                pass
    except (EOFError, OSError, gzip.BadGzipFile, lzma.LZMAError) as exc:
        return make_result(
            Status.CORRUPT,
            name,
            version,
            [f"{label}: decompress failed ({type(exc).__name__}: {exc})"],
            score=93,
        )
    except Exception as exc:
        return make_result(
            Status.CORRUPT,
            name,
            version,
            [f"{label}: decompress failed ({type(exc).__name__}: {exc})"],
            score=90,
        )
    return make_result(Status.OK, name, version, [], score=100, details={"tar": False})


def _read_tar(
    path: Path,
    mode: Mode,
    name: str,
    version: str,
    opener: object | None,
) -> ValidationResult:
    try:
        if opener is None:
            with tarfile.open(path, mode="r:") as archive:
                count, problems = _scan_tar(archive, mode)
        else:
            handle = opener(path, "rb")  # type: ignore[operator]
            try:
                with tarfile.open(fileobj=handle, mode="r|") as archive:
                    count, problems = _scan_tar(archive, mode)
            finally:
                close = getattr(handle, "close", None)
                if callable(close):
                    close()
    except (tarfile.TarError, EOFError, OSError, gzip.BadGzipFile, lzma.LZMAError) as exc:
        return make_result(
            Status.CORRUPT,
            name,
            version,
            [f"tar: member read failed ({type(exc).__name__}: {exc})"],
            score=92,
        )
    except Exception as exc:
        return make_result(
            Status.ERROR,
            name,
            version,
            [f"tar: validator raised {type(exc).__name__}: {exc}"],
            score=0,
        )
    if problems:
        return make_result(
            Status.SUSPECT,
            name,
            version,
            problems,
            score=70,
            details={"members": count, "tar": True},
        )
    return make_result(
        Status.OK,
        name,
        version,
        [],
        score=100,
        details={"members": count, "tar": True},
    )


def _scan_tar(archive: tarfile.TarFile, mode: Mode) -> tuple[int, list[str]]:
    """Walk members once. Stream mode cannot seek back after getmembers()."""
    count = 0
    problems: list[str] = []
    for member in archive:
        count += 1
        if mode is not Mode.DEEP or not member.isfile():
            continue
        extracted = archive.extractfile(member)
        if extracted is None:
            continue
        best = 0
        current = 0
        while True:
            chunk = extracted.read(_CHUNK)
            if not chunk:
                break
            for byte in chunk:
                if byte == 0:
                    current += 1
                    if current > best:
                        best = current
                else:
                    current = 0
        if best >= 2048:
            problems.append(f"tar: {member.name} contains a {best}-byte zero run")
    return count, problems


def _wants_tar(path: Path) -> bool:
    name = path.name.lower()
    return name.endswith((".tar.gz", ".tgz", ".tar.bz2", ".tbz2", ".tar.xz", ".txz"))


def _magic_ok(path: Path, magic: bytes) -> bool:
    try:
        with path.open("rb") as handle:
            return handle.read(len(magic)) == magic
    except OSError:
        return False


_HANDLERS = {
    "gzip": _gzip,
    "bz2": _bz2,
    "xz": _xz,
    "tar": _tar,
    "7z": _sevenz,
    "rar": _rar,
}
