# File Analyzer

A Windows desktop app (Python + PySide6) that scans a folder or drive, finds
duplicate files, flags copies that are corrupted, and merges each group into a
single healthy file. Removed copies go to the Recycle Bin, and every merge is
previewed (dry run) and logged.

This is the v1.0 app: scanning, corruption checks, safe merge and undo,
settings, reports, and a theme that can follow Windows. How to use it is in
[docs/user-guide.md](docs/user-guide.md).

## Run it

Requires Python 3.11+ (3.12 recommended) on Windows 10/11.

```powershell
git clone https://github.com/nekooei/file-analyzer.git
cd file-analyzer
py -3.12 -m venv .venv
.venv\Scripts\activate
pip install -r requirements.txt
pip install -e . --no-deps

python -m file_analyzer          # open the GUI (or just: file-analyzer)
```

1. Click **Browse…**, pick a folder or a drive root (for example `D:\`), then click **Scan**.
   Leave **Deep check** off for a quicker pass; turn it on to fully decode media and verify
   FLAC checksums. The scan runs in the background; use **Cancel** to stop it.
2. Each duplicate group shows its files with a status (OK, Corrupt, Suspect, Not checked)
   and an action (Keep / Recycle). Double-click a file to open its folder.
3. Click **Merge duplicates…** to preview a dry run. Choose what happens to the removed
   copies: Recycle Bin (the default), a quarantine folder, or a hardlink when every copy is
   on the same NTFS volume. Nothing changes until you confirm. **History…** lists past plans,
   opens each plan's log, and can undo one.
4. **Settings…** stores exclusions, extra protected folders, keeper rules, a thread
   limit, and the theme. The **AI** tab stores an OpenAI-compatible gateway URL
   and a model name. The API key is kept in Windows Credential Manager
   (`FileAnalyzer/ai-gateway`), not in the settings file.
5. **Organize…** previews folder rules from that gateway and, after you apply
   them, moves files through the same journal **History…** can undo. The request
   sends counts and sample names, not file contents. **Reports** exports the
   current scan to CSV or HTML after a scan finishes. If a scan is cancelled,
   **Resume** is offered on the next launch.

Headless scan (prints groups; does not change anything):

```powershell
python -m file_analyzer --scan D:\Photos
```

Data lives in `%LOCALAPPDATA%\FileAnalyzer\`:
`catalog.db` (hash/validation cache and the action journal) and `logs\plan-<id>.log` / `.json`
(one human log and one JSON log per dry run or merge).

## How it works

Scanning pipeline (`src/file_analyzer/core/engine.py`):

1. **Walk** with `os.scandir` and an explicit stack. Symlinks and junctions are skipped, as are
   `$RECYCLE.BIN` and `System Volume Information`.
2. **Group by size.** Only files that share a size can be duplicates. Empty files are listed
   separately and never merged. Hardlinks to the same file are not counted as duplicates.
3. **Partial hash** (xxHash3 of the head and tail, plus the middle for files over 1 GiB) splits
   size collisions cheaply.
4. **Full hash** (BLAKE3-256) confirms identical content. Only identical full hashes form an
   *Identical copies* group.
5. **Damaged copies.** Files with near-identical names (`IMG_1.jpg`, `IMG_1 (1).jpg`,
   `IMG_1 - Copy.jpg`, `Copy of IMG_1.jpg`) are compared byte-for-byte. They are grouped only when
   the bytes prove they are the same file: one is a truncated prefix of the other, or they are the
   same size and differ in a few blocks (or in zero-filled blocks). Unrelated files that happen to
   share a name are never grouped.
6. **Corruption checks** run once per distinct content:
   - all files: empty, entirely zero bytes, header does not match the extension, read errors;
   - images (JPEG, PNG, GIF, BMP, TIFF, WebP): full decode with Pillow, JPEG end marker;
   - ZIP and Office/OpenDocument/EPUB: central directory, CRC of every member, `[Content_Types].xml`;
   - PDF: `%PDF-` header, `%%EOF` trailer, `startxref`.
   Evidence from siblings is added too: a truncated or zero-filled copy is marked corrupt.
7. **Keeper choice.** The kept copy is the healthiest, then the most complete, then the one with
   the more original-looking name and shorter path. If no copy is healthy, or two healthy copies
   differ and it is unclear which is right, the group is marked *No healthy copy* or
   *Needs review* and is never merged automatically.

Hashes and validation results are cached in SQLite. An unchanged file is recognized by
its path, size, and modification time. On Windows a moved or renamed file is also recognized
by its NTFS file id (volume and file index) when that id is available. A cancelled or crashed
scan leaves a checkpoint in the catalog; **Resume** does not rehash files whose cache key is
unchanged.

Merging builds an action plan, pre-flights it, and runs it one operation at a time through a
journal in `catalog.db`. A crash mid-merge is resolved on the next launch. Removed copies go to
the Recycle Bin by default; quarantine and same-volume hardlinks are the other choices. The plan
refuses protected paths, unverified files, groups that need review or have no healthy copy, and
anything that would remove the last copy. Corrupt copies are never hardlinked or permanently
deleted. Each plan can be undone from History.

## Develop

```powershell
pip install -r requirements-dev.txt
pip install -e . --no-deps
ruff check src tests
mypy
lint-imports
pytest
```

`mypy` is strict for `file_analyzer.core`. `lint-imports` rejects a core import of
PySide6 or `file_analyzer.ui`.

## Package

One-folder windowed build, with UPX off:

```powershell
pyinstaller packaging/pyinstaller.spec --noconfirm
dist\FileAnalyzer\FileAnalyzer.exe --self-test
```

`--self-test` imports the core packages and the runtime dependencies (PySide6, Pillow,
pikepdf, pypdf, olefile, mutagen, py7zr, blake3, xxhash), opens an in-memory catalog,
validates one file through the spawn process pool, prints `self-test ok`, and exits 0.
A windowed build has no console, so it also writes that line beside the executable as
`self-test-result.txt` and returns a non-zero exit code on failure.

The tag workflow (`.github/workflows/release.yml`, tags `v*`) builds that folder, an
Inno Setup per-user installer (`packaging/installer.iss`: `PrivilegesRequired=lowest`,
`DefaultDirName={localappdata}`, Start menu entry, uninstaller, catalog left in place
unless the uninstall task is selected), a portable zip, and SHA-256 checksums.
Signing runs only when the `SIGNING_CERT` secret is non-empty (`SIGNING_CERT` is a
base64 Authenticode PFX; `SIGNING_CERT_PASSWORD` is its password). Leave both unset
to publish an unsigned build. Third-party license notes live in `packaging/third_party/`.

Layout:

```
src/file_analyzer/
  core/            # no Qt imports; unit-tested
    scanner/       # walk.py, hashing.py, variants.py
    validate/      # images, pdf, office, zip, archives, media, text, compare, pool
    decide/        # scoring.py (keeper choice), rules.py
    report.py      # CSV and HTML export
    actions/       # plan, preflight, journaled execute, undo, logs
    platform/      # Recycle Bin, hardlinks, Restart Manager
    store/         # catalog.py (SQLite cache)
    engine.py      # the pipeline
  ui/              # PySide6 main window, merge dialog, background workers
tests/
  unit/  ui/  platform/   # platform/ runs on Windows only
```

CI (`.github/workflows/ci.yml`) runs lint, mypy, the import contract, a dependency
self-test, and the tests on `windows-latest` and `ubuntu-latest`. A Windows job also
builds the PyInstaller folder and runs `FileAnalyzer.exe --self-test`.
