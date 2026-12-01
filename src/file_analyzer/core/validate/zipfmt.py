"""ZIP and ZIP-based packages: OOXML, ODF, EPUB, JAR, and APK."""

from __future__ import annotations

import zipfile
import zlib
from pathlib import Path
from xml.etree import ElementTree

from .base import Mode, Status, ValidationResult, make_result

VERSION = 2

_OOXML_MAIN = {
    ".docx": "word/document.xml",
    ".docm": "word/document.xml",
    ".xlsx": "xl/workbook.xml",
    ".xlsm": "xl/workbook.xml",
    ".pptx": "ppt/presentation.xml",
    ".pptm": "ppt/presentation.xml",
}
_ODF_EXT = frozenset({".odt", ".ods", ".odp"})


class ZipValidator:
    """Central directory, CRC, and package-level XML checks."""

    name = "zip"
    version = VERSION
    extensions = frozenset(
        {
            ".zip",
            ".docx",
            ".xlsx",
            ".pptx",
            ".docm",
            ".xlsm",
            ".pptm",
            ".odt",
            ".ods",
            ".odp",
            ".epub",
            ".jar",
            ".apk",
        }
    )
    mime = "application/zip"

    def validate(self, path: Path, mode: Mode) -> ValidationResult:
        return validate_zip(path, mode)


def validate_zip(path: Path, mode: Mode) -> ValidationResult:
    """Validate a ZIP container and, when relevant, its package parts."""
    ext = path.suffix.lower()
    try:
        with zipfile.ZipFile(path) as archive:
            names = archive.namelist()
            evidence: list[str] = []
            bad = archive.testzip()
            if bad is not None:
                evidence.append(f"ZIP: CRC failed for {bad}")
            evidence.extend(_package_problems(archive, names, ext, mode))
    except zipfile.BadZipFile as exc:
        return make_result(
            Status.CORRUPT,
            "zip",
            VERSION,
            [f"ZIP: central directory unreadable ({exc})"],
            score=94,
        )
    except NotImplementedError as exc:
        return make_result(
            Status.UNSUPPORTED,
            "zip",
            VERSION,
            [f"Unsupported compression: {exc}"],
        )
    except RuntimeError as exc:
        return make_result(
            Status.UNSUPPORTED,
            "zip",
            VERSION,
            [f"Cannot test: {exc}"],
        )
    except (zlib.error, EOFError, ValueError) as exc:
        return make_result(
            Status.CORRUPT,
            "zip",
            VERSION,
            [f"Member data damaged: {exc}"],
            score=93,
        )
    except OSError as exc:
        return make_result(
            Status.CORRUPT,
            "zip",
            VERSION,
            [f"unreadable: {exc.strerror or exc}"],
            score=95,
        )
    except Exception as exc:
        return make_result(
            Status.ERROR,
            "zip",
            VERSION,
            [f"ZIP: validator raised {type(exc).__name__}: {exc}"],
            score=0,
        )

    details: dict[str, object] = {"members": len(names), "extension": ext, "mode": mode.value}
    if any(item.startswith("ZIP: CRC") or item.startswith("ZIP: central") for item in evidence):
        return make_result(Status.CORRUPT, "zip", VERSION, evidence, score=93, details=details)
    structural = [
        item for item in evidence if item.startswith(("OOXML:", "ODF:", "EPUB:", "JAR:", "APK:"))
    ]
    if any("malformed" in item or "missing" in item for item in structural):
        # A readable archive with a broken package part is corrupt for OOXML
        # and suspect for optional manifests.
        hard = ext in _OOXML_MAIN or ext in _ODF_EXT or "malformed" in " ".join(structural)
        status = Status.CORRUPT if hard else Status.SUSPECT
        return make_result(
            status, "zip", VERSION, evidence, score=85 if hard else 60, details=details
        )
    if evidence:
        return make_result(Status.SUSPECT, "zip", VERSION, evidence, score=60, details=details)
    return make_result(Status.OK, "zip", VERSION, [], score=100, details=details)


def _package_problems(
    archive: zipfile.ZipFile,
    names: list[str],
    ext: str,
    mode: Mode,
) -> list[str]:
    problems: list[str] = []
    name_set = set(names)
    if (
        ext in _OOXML_MAIN
        or "[Content_Types].xml" in name_set
        and ext in {".docx", ".xlsx", ".pptx", ""}
    ):
        problems.extend(_ooxml(archive, name_set, ext, mode))
    if ext in _ODF_EXT:
        problems.extend(_require_xml(archive, name_set, "content.xml", "ODF"))
    if ext == ".epub":
        problems.extend(_epub(archive, name_set))
    if ext == ".jar" and "META-INF/MANIFEST.MF" not in name_set:
        problems.append("JAR: missing META-INF/MANIFEST.MF")
    if ext == ".apk" and "AndroidManifest.xml" not in name_set:
        problems.append("APK: missing AndroidManifest.xml")
    if mode is Mode.DEEP and ext in _OOXML_MAIN:
        main = _OOXML_MAIN[ext]
        if main in name_set and not any(main in item for item in problems):
            problems.extend(_parse_part(archive, main, "OOXML"))
    return problems


def _ooxml(
    archive: zipfile.ZipFile,
    names: set[str],
    ext: str,
    mode: Mode,
) -> list[str]:
    problems: list[str] = []
    if "[Content_Types].xml" not in names:
        problems.append("OOXML: missing [Content_Types].xml")
    else:
        problems.extend(_parse_part(archive, "[Content_Types].xml", "OOXML"))
    main = _OOXML_MAIN.get(ext)
    if main and main not in names:
        problems.append(f"OOXML: missing {main}")
    elif main and mode is Mode.QUICK:
        problems.extend(_parse_part(archive, main, "OOXML"))
    return problems


def _epub(archive: zipfile.ZipFile, names: set[str]) -> list[str]:
    problems: list[str] = []
    if "mimetype" in names:
        try:
            raw = archive.read("mimetype")
        except Exception as exc:
            problems.append(f"EPUB: mimetype unreadable ({exc})")
        else:
            if b"epub" not in raw.lower():
                problems.append("EPUB: mimetype is not an epub package")
    if "META-INF/container.xml" not in names:
        problems.append("EPUB: missing META-INF/container.xml")
    else:
        problems.extend(_parse_part(archive, "META-INF/container.xml", "EPUB"))
    return problems


def _require_xml(
    archive: zipfile.ZipFile,
    names: set[str],
    part: str,
    label: str,
) -> list[str]:
    if part not in names:
        return [f"{label}: missing {part}"]
    return _parse_part(archive, part, label)


def _parse_part(archive: zipfile.ZipFile, part: str, label: str) -> list[str]:
    try:
        raw = archive.read(part)
    except Exception as exc:
        return [f"{label}: {part} unreadable ({exc})"]
    if not raw:
        return [f"{label}: {part} is empty"]
    try:
        ElementTree.fromstring(raw)
    except ElementTree.ParseError as exc:
        return [f"{label}: {part} is malformed XML ({exc})"]
    return []
