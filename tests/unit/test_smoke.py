"""Headless startup check."""

from __future__ import annotations

from file_analyzer.__main__ import main


def test_self_test_returns_zero(capsys) -> None:
    assert main(["--self-test"]) == 0
    assert "SELF-TEST OK" in capsys.readouterr().out
