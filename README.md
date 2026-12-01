# File Analyzer

Windows desktop app that scans drives, finds duplicate groups, detects corrupted copies, and safely merges each group into one verified-good file.

The design and milestone plan is in [docs/plan.md](docs/plan.md).

## Requirements

- Python 3.12 or newer
- On Linux, Qt 6 system libraries (Debian/Ubuntu: `libegl1`, `libgl1`, `libxkbcommon0`, `libdbus-1-3`, and the `libxcb-*` packages listed in `.github/workflows/ci.yml`)

## Development setup

```bash
python -m venv .venv
source .venv/bin/activate  # Windows: .venv\Scripts\activate
pip install -e ".[dev]"
```

With [uv](https://docs.astral.sh/uv/):

```bash
uv sync --extra dev
```

## Run

```bash
file-analyzer
python -m file_analyzer
python -m file_analyzer --self-test
```

`--self-test` imports the core packages, PySide6, blake3, and xxhash, hashes a small buffer, opens an in-memory SQLite database, prints `SELF-TEST OK`, and exits 0. A windowed build also writes that line beside the executable as `self-test-result.txt`.

## Tests and static checks

```bash
ruff check .
mypy
lint-imports
pytest
```

UI tests set `QT_QPA_PLATFORM=offscreen` on Linux (`tests/conftest.py`). Windows uses the native Qt platform.

## Packaging

```bash
pyinstaller packaging/pyinstaller.spec --noconfirm
```

This produces a one-folder windowed bundle at `dist/FileAnalyzer/` (UPX off). The tag workflow (`.github/workflows/release.yml`) builds that bundle, an Inno Setup per-user installer, a portable zip, and SHA-256 checksums.
