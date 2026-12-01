from __future__ import annotations

import warnings

from PIL import Image, ImageFile, UnidentifiedImageError

from ..models import Status, ValidationResult

NAME = "image"
VERSION = 1
EXTENSIONS = {".jpg", ".jpeg", ".png", ".gif", ".bmp", ".tif", ".tiff", ".webp"}

# Decoding huge legitimate images is fine here; we never display them.
Image.MAX_IMAGE_PIXELS = None
ImageFile.LOAD_TRUNCATED_IMAGES = False


def _jpeg_has_eoi(path: str, size: int) -> bool:
    with open(path, "rb") as f:
        f.seek(max(0, size - 4096))
        tail = f.read().rstrip(b"\x00\r\n ")
    return b"\xff\xd9" in tail[-64:] if tail else False


def validate(path: str, size: int, ext: str) -> ValidationResult:
    try:
        with warnings.catch_warnings():
            warnings.simplefilter("ignore")
            with Image.open(path) as im:
                im.verify()
            # verify() leaves the image unusable; reopen for a full decode,
            # which is what catches truncated and partially written files.
            with Image.open(path) as im:
                im.load()
                fmt = im.format or ext
    except UnidentifiedImageError:
        return ValidationResult(Status.CORRUPT, NAME, "Not a readable image", VERSION)
    except (OSError, SyntaxError, ValueError, EOFError, Image.DecompressionBombError) as exc:
        msg = str(exc) or exc.__class__.__name__
        if "truncated" in msg.lower():
            return ValidationResult(Status.CORRUPT, NAME, f"Truncated image: {msg}", VERSION)
        return ValidationResult(Status.CORRUPT, NAME, f"Decode failed: {msg}", VERSION)
    if fmt == "JPEG" and not _jpeg_has_eoi(path, size):
        return ValidationResult(
            Status.SUSPECT, NAME, "JPEG decodes but end-of-image marker is missing", VERSION
        )
    return ValidationResult(Status.OK, NAME, f"{fmt} decoded fully", VERSION)
