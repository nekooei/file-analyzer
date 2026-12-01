"""PDF validator. pikepdf (qpdf) is primary; pypdf is the fallback."""

from __future__ import annotations

from pathlib import Path

from .base import Mode, Status, ValidationResult, make_result

VERSION = 2
_SEVERE = ("damaged", "error", "eof", "xref", "reconstruct", "expected ", "invalid")


class PdfValidator:
    """Open a PDF, require ``%%EOF``, and walk the page tree."""

    name = "pdf"
    version = VERSION
    extensions = frozenset({".pdf"})
    mime = "application/pdf"

    def validate(self, path: Path, mode: Mode) -> ValidationResult:
        return validate_pdf(path, mode)


def validate_pdf(path: Path, mode: Mode) -> ValidationResult:
    """Validate ``path`` as a PDF."""
    try:
        with path.open("rb") as handle:
            head = handle.read(1024)
        tail = _tail(path, 2048)
    except OSError as exc:
        return make_result(
            Status.CORRUPT,
            "pdf",
            VERSION,
            [f"unreadable: {exc.strerror or exc}"],
            score=95,
        )
    evidence: list[str] = []
    if b"%PDF-" not in head:
        evidence.append("PDF: missing %PDF- header")
    if b"%%EOF" not in tail:
        evidence.append("PDF: missing %%EOF")
    elif b"startxref" not in tail:
        evidence.append("PDF: no startxref before %%EOF")

    try:
        import pikepdf
    except ImportError:
        pikepdf = None  # type: ignore[assignment]
    if pikepdf is not None:
        return _with_pikepdf(path, mode, evidence)
    return _with_pypdf(path, mode, evidence)


def _with_pikepdf(path: Path, mode: Mode, evidence: list[str]) -> ValidationResult:
    import pikepdf

    try:
        pdf = pikepdf.open(path)
    except pikepdf.PdfError as exc:
        evidence.append(f"PDF: cannot open ({exc})")
        return make_result(Status.CORRUPT, "pdf", VERSION, evidence, score=94)
    except Exception as exc:
        evidence.append(f"PDF: cannot open ({type(exc).__name__}: {exc})")
        return make_result(Status.ERROR, "pdf", VERSION, evidence, score=0)

    try:
        messages = [str(item) for item in pdf.check_pdf_syntax()]
        try:
            warnings = [str(item) for item in pdf.get_warnings()]
        except Exception:
            warnings = []
        page_problems = _walk_pages_pikepdf(pdf, mode)
    except Exception as exc:
        evidence.append(f"PDF: page tree walk failed ({type(exc).__name__}: {exc})")
        return make_result(Status.CORRUPT, "pdf", VERSION, evidence, score=90)
    finally:
        pdf.close()

    evidence.extend(page_problems)
    if messages:
        evidence.append("PDF: " + messages[0])
        if len(messages) > 1:
            evidence.append(f"PDF: {len(messages)} syntax warnings")
    if warnings and not messages:
        evidence.append("PDF: repair needed")

    severe = any(any(token in msg.lower() for token in _SEVERE) for msg in messages)
    hard_header = any(
        "missing %%EOF" in item or "missing %PDF-" in item for item in evidence
    )
    if hard_header or page_problems or severe:
        return make_result(
            Status.CORRUPT,
            "pdf",
            VERSION,
            evidence,
            score=92,
            details={"syntax_warnings": len(messages), "engine": "pikepdf"},
        )
    if messages or warnings or any("startxref" in item for item in evidence):
        return make_result(
            Status.SUSPECT,
            "pdf",
            VERSION,
            evidence or ["PDF: repair needed"],
            score=60,
            details={"syntax_warnings": len(messages), "engine": "pikepdf", "repair_needed": True},
        )
    return make_result(
        Status.OK,
        "pdf",
        VERSION,
        evidence,
        score=100,
        details={"engine": "pikepdf", "syntax_warnings": 0},
    )


def _walk_pages_pikepdf(pdf: object, mode: Mode) -> list[str]:
    pages = getattr(pdf, "pages", None)
    if pages is None:
        return ["PDF: no page tree"]
    try:
        count = len(pages)
    except Exception as exc:
        return [f"PDF: page tree unreadable ({exc})"]
    if count <= 0:
        return ["PDF: page tree is empty"]
    problems: list[str] = []
    for index, page in enumerate(pages):
        try:
            _ = page.mediabox
            if mode is Mode.DEEP:
                _read_contents(page)
        except Exception as exc:
            problems.append(f"PDF: page {index + 1} failed ({type(exc).__name__}: {exc})")
            break
    return problems


def _read_contents(page: object) -> None:
    page_obj = getattr(page, "obj", None)
    if page_obj is None or "/Contents" not in page_obj:
        return
    contents = page_obj["/Contents"]
    items = _content_streams(contents)
    for item in items:
        reader = getattr(item, "read_bytes", None)
        if callable(reader):
            reader()


def _content_streams(contents: object) -> list[object]:
    try:
        import pikepdf
    except ImportError:
        return [contents]
    if isinstance(contents, pikepdf.Array):
        items: list[object] = []
        for item in contents:
            items.append(item)
        return items
    return [contents]


def _with_pypdf(path: Path, mode: Mode, evidence: list[str]) -> ValidationResult:
    try:
        from pypdf import PdfReader
        from pypdf.errors import PdfReadError
    except ImportError:
        evidence.append("PDF: neither pikepdf nor pypdf is installed")
        if any("%%EOF" in item or "missing %PDF-" in item for item in evidence):
            status = Status.CORRUPT
        elif any("startxref" in item for item in evidence):
            status = Status.SUSPECT
        else:
            status = Status.UNSUPPORTED
        return make_result(
            status, "pdf", VERSION, evidence, score=0 if status is Status.UNSUPPORTED else 80
        )

    try:
        reader = PdfReader(str(path), strict=False)
        count = len(reader.pages)
        if count <= 0:
            evidence.append("PDF: page tree is empty")
        for page in reader.pages:
            _ = page.mediabox
            if mode is Mode.DEEP:
                page.extract_text()
    except PdfReadError as exc:
        evidence.append(f"PDF: cannot open ({exc})")
        return make_result(
            Status.CORRUPT, "pdf", VERSION, evidence, score=90, details={"engine": "pypdf"}
        )
    except Exception as exc:
        evidence.append(f"PDF: page tree walk failed ({type(exc).__name__}: {exc})")
        return make_result(
            Status.CORRUPT, "pdf", VERSION, evidence, score=88, details={"engine": "pypdf"}
        )

    if any("%%EOF" in item or "missing %PDF-" in item or "empty" in item for item in evidence):
        return make_result(
            Status.CORRUPT, "pdf", VERSION, evidence, score=90, details={"engine": "pypdf"}
        )
    if any("startxref" in item for item in evidence):
        return make_result(
            Status.SUSPECT, "pdf", VERSION, evidence, score=60, details={"engine": "pypdf"}
        )
    return make_result(Status.OK, "pdf", VERSION, evidence, score=100, details={"engine": "pypdf"})


def _tail(path: Path, size: int) -> bytes:
    with path.open("rb") as handle:
        handle.seek(0, 2)
        length = handle.tell()
        handle.seek(max(0, length - size))
        return handle.read(size)
