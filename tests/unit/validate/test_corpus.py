"""Zero false positives on good files, and detection of systematic damage."""

from __future__ import annotations

from collections import defaultdict
from pathlib import Path

import pytest

from file_analyzer.core.validate.base import Mode, Status
from file_analyzer.core.validate.registry import validate_file
from fixtures.validators.generate import build_corpus

_DETECTED = {Status.SUSPECT, Status.CORRUPT}
_TRUNC = {"trunc_10", "trunc_50", "trunc_90"}
# A prefix of plain text or CSV is still valid text. There is no length field to contradict.
_TRUNCATION_NOT_STRUCTURAL = frozenset({"txt", "csv"})


def test_corpus_good_files_never_false_positive(tmp_path: Path) -> None:
    cases = build_corpus(tmp_path)
    failures: list[str] = []
    for case in cases:
        if not case.good:
            continue
        for mode in (Mode.QUICK, Mode.DEEP):
            result = validate_file(case.path, mode)
            if result.status is not Status.OK:
                failures.append(f"{case.fmt} {mode.value}: {result.status.value} {result.evidence}")
    assert not failures, "false positives:\n" + "\n".join(failures)


def test_corpus_truncation_and_zero_fill_detection(tmp_path: Path) -> None:
    cases = build_corpus(tmp_path)
    stats: dict[tuple[str, str], list[bool]] = defaultdict(list)
    misses: list[str] = []
    for case in cases:
        if case.good:
            continue
        result = validate_file(case.path, Mode.DEEP)
        detected = result.status in _DETECTED
        stats[(case.fmt, case.variant)].append(detected)
        if case.variant in _TRUNC | {"zero_fill"} and not detected:
            misses.append(f"{case.fmt} {case.variant}: {result.status.value} {result.evidence}")

    weak: list[str] = []
    for fmt in sorted({fmt for fmt, _variant in stats}):
        for variant in ("trunc_10", "trunc_50", "trunc_90", "zero_fill"):
            if variant in _TRUNC and fmt in _TRUNCATION_NOT_STRUCTURAL:
                continue
            rows = stats.get((fmt, variant), [])
            if not rows:
                continue
            rate = sum(rows) / len(rows)
            if rate < 0.9:
                weak.append(f"{fmt} {variant}: {rate:.0%}")
    assert not weak, "detection below 90%:\n" + "\n".join(weak + misses)


def test_corpus_reports_rates(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    cases = build_corpus(tmp_path)
    lines = ["mode format good trunc zero body header wrong trailer"]
    for mode in (Mode.QUICK, Mode.DEEP):
        by_fmt: dict[str, dict[str, list[bool]]] = defaultdict(lambda: defaultdict(list))
        for case in cases:
            result = validate_file(case.path, mode)
            if case.good:
                by_fmt[case.fmt]["good"].append(result.status is Status.OK)
            else:
                by_fmt[case.fmt][case.variant].append(result.status in _DETECTED)
        for fmt in sorted(by_fmt):
            bucket = by_fmt[fmt]
            trunc_rows = [ok for name in _TRUNC for ok in bucket.get(name, [])]
            lines.append(
                " ".join(
                    [
                        f"{mode.value:5}",
                        f"{fmt:8}",
                        _rate(bucket.get("good", [])),
                        _rate(trunc_rows),
                        _rate(bucket.get("zero_fill", [])),
                        _rate(bucket.get("flip_body", [])),
                        _rate(bucket.get("flip_header", [])),
                        _rate(bucket.get("wrong_ext", [])),
                        _rate(bucket.get("missing_trailer", [])),
                    ]
                )
            )
    report = "\n".join(lines)
    print(report)
    captured = capsys.readouterr()
    assert "jpeg" in captured.out or "jpeg" in report


def test_ffmpeg_deep_decode_when_available(tmp_path: Path) -> None:
    from file_analyzer.core.validate.media import find_ffmpeg

    if find_ffmpeg() is None:
        pytest.skip("ffmpeg not installed")
    cases = build_corpus(tmp_path)
    good = next(case for case in cases if case.fmt == "mp3" and case.good)
    truncated = next(case for case in cases if case.fmt == "mp3" and case.variant == "trunc_50")
    assert validate_file(good.path, Mode.DEEP).status is Status.OK
    assert validate_file(truncated.path, Mode.DEEP).status in _DETECTED


def _rate(rows: list[bool]) -> str:
    if not rows:
        return "  n/a"
    return f"{sum(rows) / len(rows):5.0%}"
