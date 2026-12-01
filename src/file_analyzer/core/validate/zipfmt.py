from __future__ import annotations

import zipfile
import zlib

from ..models import Status, ValidationResult

NAME = "zip"
VERSION = 1
OOXML = {".docx", ".xlsx", ".pptx", ".docm", ".xlsm", ".pptm"}
EXTENSIONS = {".zip", ".odt", ".ods", ".odp", ".epub", ".jar", ".apk"} | OOXML


def validate(path: str, size: int, ext: str) -> ValidationResult:
    try:
        with zipfile.ZipFile(path) as zf:
            names = zf.namelist()
            if ext in OOXML and "[Content_Types].xml" not in names:
                return ValidationResult(
                    Status.CORRUPT, NAME, "Office file is missing [Content_Types].xml", VERSION
                )
            bad = zf.testzip()
    except zipfile.BadZipFile as exc:
        return ValidationResult(
            Status.CORRUPT, NAME, f"Archive structure unreadable: {exc}", VERSION
        )
    except NotImplementedError as exc:
        return ValidationResult(
            Status.UNSUPPORTED, NAME, f"Unsupported compression: {exc}", VERSION
        )
    except RuntimeError as exc:
        # Raised for encrypted members; we cannot check them without a password.
        return ValidationResult(Status.UNSUPPORTED, NAME, f"Cannot test: {exc}", VERSION)
    except (zlib.error, EOFError, ValueError) as exc:
        return ValidationResult(Status.CORRUPT, NAME, f"Member data damaged: {exc}", VERSION)
    if bad is not None:
        return ValidationResult(Status.CORRUPT, NAME, f"CRC mismatch in member '{bad}'", VERSION)
    return ValidationResult(Status.OK, NAME, f"{len(names)} members, all CRCs OK", VERSION)
