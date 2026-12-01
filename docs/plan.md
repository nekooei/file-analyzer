# File Analyzer — Design & Build Plan

Windows desktop app (Qt) that scans a drive with hundreds of thousands of files, finds duplicate groups, flags corrupted or likely-corrupted copies, and merges each group into one verified-good file, with full safety (dry run, Recycle Bin, logs, undo).

---

## 1. The core problem, stated precisely

"Duplicates where one copy is corrupted" covers two different situations, and the app has to handle both:

| Group type | How it is found | Can one copy be corrupt while others are fine? |
|---|---|---|
| **Exact duplicates** | Same size + same full content hash | **No.** Byte-identical files are either all good or all bad. Validation runs once per group and reports the group status. Merge = keep one, remove the rest. |
| **Variant groups** ("same file, different bytes") | Same normalized name (e.g. `IMG_1234.jpg`, `IMG_1234 (1).jpg`, `IMG_1234 - Copy.jpg`), and/or same size but different hash, and/or one file is a byte-prefix of another (truncated copy) | **Yes.** This is where corruption shows up: a copy cut short by a failed transfer, a zero-filled sector range, a bit-rotted block. Each member is validated on its own and the healthy one becomes the keep target. |

The UI shows both kinds, clearly labelled. The "pick the correct copy" logic matters for variant groups. For exact groups it reduces to "pick the best location/name."

---

## 2. Language recommendation

### Options

| | **Python 3.12 + PySide6 (Qt 6)** | **C++20 + Qt 6** |
|---|---|---|
| Hashing throughput | Disk-bound in practice. `blake3` and `xxhash` are native and release the GIL, so a thread pool reaches disk speed (HDD about 150 MB/s, SATA SSD about 550 MB/s, NVMe several GB/s; BLAKE3 hashes at more than 1 GB/s per core). | Same disk limit. Slightly lower CPU overhead per file. |
| Directory walk of 500k+ files | `os.scandir` is native (FindFirstFileEx), roughly 50–150k entries/s. Optional MFT/USN fast path through a small native module. | Same Win32 APIs, about 1.5–2x faster walk. Negligible next to hashing. |
| Per-file overhead (Python objects, DB inserts) | Noticeable at 1M files but manageable: batched SQLite inserts (10k rows/txn), compact tuples, no per-file Qt signals. | Lower. |
| Corruption validators | **Large advantage**: Pillow, pypdf/pikepdf, zipfile, olefile, mutagen, ffprobe wrapper, py7zr, rarfile are mature and easy to use. | Must wire libjpeg/libpng/libtiff, poppler/qpdf, minizip, taglib, and FFmpeg by hand. Weeks of extra work and a larger attack surface. |
| UI with 1M-row tables | Fine with `QAbstractItemModel` + lazy fetch from SQLite (never put 1M items into a widget). | Fine. |
| Dev speed / maintainability | High. | Medium–low. |
| Windows packaging | PyInstaller (one-folder) or Nuitka. About 80–150 MB installed. Unsigned PyInstaller builds sometimes trip antivirus heuristics, so **code-signing is strongly advised** and Nuitka reduces false positives. | windeployqt + installer. About 40–60 MB. Fewer AV issues. |
| Crash safety | Python exceptions are easy to contain. | Native crashes in decoder libraries can take down the process unless validators run in a subprocess. |

### Recommendation: **Python 3.12 + PySide6**

At this scale the bottleneck is disk I/O, not language speed. The hashing libraries are native code and release the GIL, so Python reaches disk-bound throughput. The validator ecosystem is the deciding factor: corruption detection is the product's main value, and Python delivers it far faster and more robustly. Risky decoders run in a **subprocess pool**, which gives crash isolation for free.

Mitigations:
- Hot paths stay in native code: `os.scandir`, `blake3`, `xxhash`, and SQLite `executemany`.
- If profiling shows the walk or metadata stage limits throughput (unlikely below about 2M files), add an optional native extension (Rust via PyO3/maturin) for the MFT/USN-journal enumerator. The rest of the app does not change.
- Package with **PyInstaller one-folder first** (simplest and most predictable). Evaluate **Nuitka** at the beta milestone for startup time and fewer AV false positives. Sign with an Authenticode certificate.

Choose C++ only if a hard requirement appears for an installer under 50 MB, or for embedding in an existing C++ codebase.

---

## 3. Architecture

```
┌──────────────────────────── UI process (PySide6) ─────────────────────────────┐
│  MainWindow ─ Views (Scan, Duplicates, Corruption, Organize, Reports, History) │
│       │ Qt models (lazy, SQLite-backed)        ▲ progress signals (throttled)  │
│       ▼                                        │                               │
│  Application services (ScanService, GroupService, MergeService, RuleService,   │
│                        ReportService, UndoService)                             │
│       │ commands / QThread workers                                             │
├───────┼────────────────────────────────────────────────────────────────────────┤
│  Core (pure Python, no Qt imports, unit-testable)                              │
│   scanner/  walk → size-group → partial-hash → full-hash → variant-match       │
│   validate/ format validators (run in ProcessPool, per-file timeout)           │
│   decide/   keeper scoring                                                     │
│   actions/  plan → dry-run → execute (journaled) → undo                        │
│   store/    SQLite catalog (WAL), migrations                                   │
│   platform/ win32: Recycle Bin (IFileOperation), hardlinks, long paths, VSS?   │
└────────────────────────────────────────────────────────────────────────────────┘
```

Principles:
- **Core has no Qt dependency.** UI talks to services, and services drive core through worker threads. This keeps a headless CLI (`fa scan D:\ --report out.csv`) possible and makes testing easy.
- **One writer to SQLite** (a DB writer thread with a queue). Readers use separate connections in WAL mode.
- **Progress is throttled** (at most about 10 UI updates/s, aggregated counters), never one signal per file.
- **Cancellation**: cooperative cancel token checked between files. Pause/resume persists in the DB.
- **Every destructive operation goes through an Action Plan** (a list of intended operations) that is previewable, journaled, and reversible.

---

## 4. Scanning pipeline

Stages are resumable: each file row records the stage it has completed.

1. **Enumerate**
   - `os.scandir` recursion with an explicit stack (no recursion limit). Long paths use the `\\?\` prefix. Skip reparse points/junctions by default to avoid loops. Exclusion globs (`$RECYCLE.BIN`, `System Volume Information`, `node_modules`, user rules).
   - Record: path, size, mtime, ctime, attributes, NTFS file ID (volume serial + file index, from `os.stat` `st_ino`/`st_dev`). The file ID detects **existing hardlinks** so they are not reported as duplicates that waste space.
   - Optional later fast path: read MFT / USN journal (admin required) for about 10x faster enumeration and true incremental rescans.
2. **Size grouping**: SQL `GROUP BY size HAVING count > 1` (exact-dup candidates). Zero-byte files get their own bucket, reported separately and never hashed.
3. **Partial hash**: xxHash3-64 over first 64 KiB + last 64 KiB (+ a middle 64 KiB for files over 1 GiB). Only for files in size-collision groups. This removes most candidates for about 1–3% of the I/O.
4. **Full hash**: BLAKE3 (256-bit, collision-safe for deletion decisions), streamed in 1–4 MiB chunks. Only for files still colliding after the partial hash.
5. **Variant matching** (corruption candidates), across files that are *not* exact duplicates:
   - Normalized-name key: lowercase, strip ` (1)`, ` - Copy`, `_copy`, `Copy of `, trailing `~N`, and similar patterns, keeping the extension.
   - Group by (name key, extension) with sizes within a tolerance, or same size with a different hash.
   - **Prefix check**: if A is shorter than B and the full hash of B's first len(A) bytes equals hash(A), then A is a truncated copy of B. Computed lazily, only within variant groups.
   - **Zero-fill check**: chunk-level scan for long runs of 0x00 (for example aligned blocks of 4 KiB or more that are entirely zero), compared against siblings.
6. **Validation** (Section 5) for members of variant groups (always), one representative per exact group, and optionally *all* files ("health scan" mode).

### Parallelism
- **I/O-aware worker count per physical disk.** HDD: 1–2 readers (seeking kills throughput). SSD/NVMe: 4–16. Detect media type via `IOCTL_STORAGE_QUERY_PROPERTY` (seek penalty), with a user override.
- Hashing in a `ThreadPoolExecutor` (GIL released in native hashing). Validation in a `ProcessPoolExecutor` (CPU-heavy decoders, crash isolation, per-file timeout, for example 30 s). A crashed or timed-out file is recorded as `validator_error`, not silently passed.
- Read order is sorted by path/inode per disk to reduce HDD seeks.
- Optional `FILE_FLAG_SEQUENTIAL_SCAN` hint, and an option to limit I/O ("background mode").

### Incremental cache & resume (SQLite, WAL)
- Catalog DB per scan root at `%LOCALAPPDATA%\FileAnalyzer\catalog.db`.
- A file's cached hash or validation result is reused if **(volume, file ID, size, mtime)** is unchanged. A rescan then mostly costs enumeration only.
- `scan_session` table holds stage checkpoints. On crash or close, the next launch offers **Resume**: files with `stage < target` are re-queued.
- Core tables (sketch):
  - `file(id, volume_id, file_ref, path, name, name_key, ext, size, mtime, attrs, stage, partial_hash, full_hash, mime_sniffed, last_seen_session)`
  - `validation(file_id, validator, version, status{ok,suspect,corrupt,unsupported,error}, score, details_json, checked_at)`
  - `dup_group(id, kind{exact,variant,similar_image}, key, total_size, reclaimable)` / `dup_member(group_id, file_id, role{keep,remove,undecided}, reason)`
  - `action_plan`, `action_op(plan_id, seq, op, src, dst, status, undo_info_json)`
  - Indexes on `(size)`, `(full_hash)`, `(name_key, ext)`, `(volume_id, file_ref)`.
- Batched writes: 5–10k rows per transaction. `PRAGMA journal_mode=WAL, synchronous=NORMAL`.

### Scale expectations (500k files, about 2 TB, SATA SSD)
Enumeration takes about 5–10 s. Partial hashes take seconds to minutes. Full-hash time depends on how much data actually collides. A worst-case full hash of the whole 2 TB is about 1 hour on SSD and about 4 hours on HDD. A rescan with a warm cache finishes in under a minute.

---

## 5. Corruption detection

Each validator returns `status ∈ {ok, suspect, corrupt, unsupported, error}`, a 0–100 confidence score, and human-readable evidence ("JPEG: missing EOI marker; decoder stopped at 61% of the image"). Validators are versioned, and results are re-run when the validator version changes.

### Generic checks (all files)
- **Type sniffing**: magic bytes vs extension (catches renamed or garbage files). Uses a built-in signature table (Python `filetype`/`puremagic`-style).
- **Zero-filled detection**: whole file zero (common after failed copies or recovery), or large aligned zero regions inside a format that shouldn't have them.
- **Truncation heuristics**: size smaller than the size declared in the header (ZIP central directory, RIFF chunk size, MP4 `moov`/`mdat` box sizes, PNG/PDF trailers missing).
- **Read errors**: an I/O error during hashing (bad sectors) is recorded as `corrupt (unreadable)`. This is the strongest signal.
- **Entropy anomaly** (later): low-entropy runs in normally high-entropy formats (JPEG, ZIP, MP4).

### Format validators (MVP set marked ★)
| Family | Checks | Library |
|---|---|---|
| ★ JPEG | SOI/EOI markers, full decode (`Image.load()`), truncated-image warnings, gray-block detection at the bottom (classic partial-JPEG signature) | Pillow (+ optional libjpeg-turbo strict mode) |
| ★ PNG/GIF/BMP/TIFF/WebP | CRC per chunk (PNG), IEND present, full decode | Pillow |
| HEIC/RAW (CR2/NEF/ARW/DNG) | Header + embedded preview decode; full decode later | pillow-heif, rawpy (later) |
| ★ PDF | Header, `%%EOF`, xref/trailer parse, page-tree walk, decode each page's content streams; repair-needed flag = suspect | pikepdf (qpdf) primary, pypdf fallback |
| ★ ZIP-based (zip, docx/xlsx/pptx, odt, epub, jar, apk) | Central directory readable, `testzip()` CRC of every member; for OOXML, `[Content_Types].xml` + main part parse | zipfile, lxml |
| Legacy Office (doc/xls/ppt) | OLE2 structure parse, required streams present | olefile |
| 7z / RAR / gz / bz2 / xz / tar | Integrity test / full decompress to null | py7zr, rarfile (unrar), stdlib |
| ★ Audio (mp3/flac/m4a/ogg/wav) | Header/tag parse; FLAC MD5 check; full decode via ffmpeg to null for "deep" mode | mutagen, ffmpeg |
| ★ Video (mp4/mov/mkv/avi) | Container parse (`ffprobe`), duration sanity, `moov` present; deep mode: `ffmpeg -v error -i f -f null -` with error count | bundled ffmpeg/ffprobe (LGPL build) |
| Text/CSV/JSON/XML | Encoding decodes, parser succeeds, NUL bytes in text | stdlib |
| Executables/DLL | PE header + section table sanity, Authenticode signature valid (Windows API) | pefile, WinVerifyTrust |

Modes: **Quick** (headers/structure, about 1–5 ms/file) and **Deep** (full decode, can be seconds per video). Deep mode is opt-in per type.

### Comparing copies within a variant group
Standalone validation gives absolute evidence. Comparison between siblings adds relative evidence:
- **Truncated prefix**: A is a prefix of B, so A is corrupt (truncated) with high confidence, unless B has garbage appended (B fails validation and A passes, which happens rarely).
- **Block diff**: compare in 64 KiB chunks. If copies differ only in a few chunks and in one copy those chunks are all zero or repeat a pattern, that copy is damaged.
- **Majority vote**: with 3 or more copies, chunks that agree across the majority are "true." The copy that disagrees is suspect.
- **Decode similarity** (images): decode both. If one has a gray/black band or fails partway, it is the damaged copy.
- **Metadata hints**: older mtime is not evidence of correctness by itself. It is only a tie-breaker.

### Keeper scoring (decide/)
Score = validation (dominant) + completeness (larger when prefix-related) + majority agreement + location preference (user-ranked folders, e.g. "prefer `D:\Photos` over `D:\Downloads`") + name quality (no ` (1)`/`Copy`) + path depth/age tie-breakers.
- If no member passes validation, the group is marked **"No healthy copy"** and merge is blocked by default.
- If the top two scores are close, or the validators disagree, the group is marked **"Needs review"** and is never auto-merged.

---

## 6. Merge semantics & safety

**Merge a group** means one *keep target* remains at a chosen *final location/name*, and all other members are removed, or replaced by links. Options per run:

| Option | Behaviour |
|---|---|
| Keep location | (a) where the keeper already is; (b) the preferred-folder copy's location (the healthy content is moved or copied there, then the damaged copy is replaced); (c) a user-chosen folder |
| Others → | **Recycle Bin (default)** / move to a quarantine folder (`<drive>\FileAnalyzer-Quarantine\<plan-id>\…` mirroring the original paths) / replace with **hardlink** (same volume, NTFS only; paths keep working) / replace with `.lnk` or symlink (symlink needs Developer Mode/admin) / permanent delete (needs explicit confirmation, off by default) |
| Corrupt members | Always quarantine or Recycle, never hardlink to (they are different content). Option to keep them in quarantine "for forensic recovery." |
| Metadata | Optionally carry over the earliest ctime/mtime and union of alternate names to a sidecar log |

### Safety pipeline
1. **Plan**: the selection becomes an `action_plan` of explicit ops (`recycle`, `move`, `hardlink_replace`, `rename`). Nothing touches disk yet.
2. **Dry run (default ON for first use)**: show the full op list, bytes reclaimed, and conflicts. Export as CSV/JSON.
3. **Pre-flight re-verify**: just before executing, re-stat every file. Re-hash any file whose (size, mtime) changed, and abort its op if the hash no longer matches. Check free space for moves/copies, write permissions, files open/locked by other processes (Restart Manager API), and that hardlink targets are on the same volume.
4. **Execute, journaled**: write the op to `action_op` with status `pending`, perform it, then mark `done`, one op at a time. After a crash, the journal resumes or reverses cleanly. Recycle via `IFileOperation` with `FOFX_RECYCLEONDELETE`. Hardlink replace = create link at temp name → verify → swap via atomic rename (`MoveFileEx` with `MOVEFILE_REPLACE_EXISTING`) after the original was recycled or quarantined.
5. **Log**: human-readable log per plan (`%LOCALAPPDATA%\FileAnalyzer\logs\plan-<id>.log`) and machine-readable JSON. Both are shown in the History screen.
6. **Undo**: per plan or per op. Quarantine/move ops are reversed by moving back. Recycle ops are reversed by restoring from the Recycle Bin (matched by original path + deletion time via Shell `IShellFolder` on the Recycle Bin, with a best-effort warning if the user has emptied it). Hardlink replace is reversed by breaking the link with a copy-on-undo. Undo also re-verifies hashes.

Hard guardrails: never act on system folders (`C:\Windows`, `Program Files`, `AppData` unless explicitly allowed). Never delete the last copy of anything. Never remove a member whose hash isn't verified. "Needs review" groups are excluded from bulk merge.

---

## 7. Additional features (MVP vs later)

| Feature | Tier | Notes |
|---|---|---|
| Filters (path, ext/type, size range, date range, group kind, validation status, "reclaimable > X") | **MVP** | Used in every list view, SQL-backed |
| Auto-select rules for keepers ("prefer folder X", "prefer shortest path", "prefer oldest/newest", "never remove from Y") | **MVP** | Rule list with drag-ordered priority |
| Reports/export: duplicates CSV, corruption CSV, space-reclaim summary, HTML report | **MVP** | |
| Recycle Bin / quarantine / undo / history | **MVP** | Section 6 |
| Exclusion lists & protected folders | **MVP** | |
| "Health scan" mode: validate every file, not only duplicates | **MVP** (Quick mode) / Later (Deep) | |
| Treemap / sunburst of space usage by folder & type | Later (v1.1) | WinDirStat-style. Data is already in the catalog |
| Batch rule-based organizer: move/rename by templates (`{exif:DateTaken:yyyy}/{exif:yyyy-MM-dd}_{name}{ext}`, `{ext}/`, `{size_bucket}/`), with preview + undo | Later (v1.1) | Reuses the Action Plan engine |
| Batch renamer (regex, numbering, case, date from EXIF/ID3) | Later (v1.1) | |
| Similar-image detection (perceptual hash pHash/dHash, Hamming threshold, BK-tree or multi-index hashing for scale; resized/re-encoded duplicates) | Later (v1.2) | `imagehash` + Pillow. Side-by-side compare UI |
| Similar audio (Chromaprint fingerprint) / similar video (keyframe pHash) | Later (v2) | |
| Empty folder finder & cleaner | Later (v1.1) | Cheap |
| Large/old file finder | Later (v1.1) | Query over catalog |
| Repair helpers: rebuild ZIP central directory, `qpdf` PDF repair, `ffmpeg -c copy` remux of broken MP4 (to a *new* file) | Later (v2) | Never in place |
| Scheduled / watch-mode rescans (USN journal) | Later (v2) | |
| Network drives / NAS (SMB) tuning | Later | Lower parallelism, no file IDs → path+size+mtime cache key |
| CLI (`fa scan`, `fa report`, `fa apply plan.json`) | Later (v1.1) | Core is Qt-free, so this is almost free |
| Localization (incl. Persian/RTL) | Later | Qt Linguist. Layouts RTL-safe from the start |

---

## 8. UI screens

1. **Home / Scan setup**: choose drives/folders (multi), exclusions, mode (Duplicates / Duplicates + corruption / Full health), Quick vs Deep, I/O priority. Recent scans with Resume.
2. **Scan progress**: per-stage progress bars (enumerate → partial → full → validate), files/s, MB/s per disk, ETA, live counters (groups found, reclaimable bytes, corrupt files). Pause / Resume / Cancel.
3. **Duplicates (main workbench)**: three panes.
   - Left: group list (lazy model, sortable by reclaimable size/count/kind; badges for *Exact*, *Variant*, *Needs review*, *No healthy copy*).
   - Center: members of the selected group with path, size, mtime, validation status icon, score, role (Keep / Remove) checkboxes, reason text.
   - Right: preview (image thumbnail, PDF first page, audio/video metadata, hex view around differing chunks for variants) + validator evidence.
   - Toolbar: auto-select by rules, filters, "Merge selected groups…" (opens plan preview).
4. **Corruption**: all files with status suspect/corrupt/error, grouped by type and reason. Actions: quarantine, export list, open containing folder, "find healthy copy elsewhere."
5. **Plan preview / Dry run**: op table, totals, warnings/conflicts, options (Recycle / Quarantine / Hardlink), Execute button (disabled until pre-flight passes).
6. **History & Undo**: past plans with status, logs, per-plan/per-op undo.
7. **Rules & Settings**: preferred/protected folders, keeper rules, exclusions, validators on/off, thread counts, cache location, theme (light/dark, follows Windows).
8. **Reports**: summary dashboard + export buttons. Later: treemap and organizer screens.

UX rules: no modal dialogs during long work. All long work runs on workers. Keyboard-driven review (↑/↓ groups, Space toggle keep, K = keep this only). Open in Explorer / copy path from context menu. High-DPI aware.

---

## 9. Repo layout

```
file-analyzer/
├─ pyproject.toml            # deps pinned; uv or pip-tools lock file
├─ src/file_analyzer/
│  ├─ __main__.py            # GUI entry; `fa` CLI entry later
│  ├─ core/
│  │  ├─ scanner/            # walk.py, sizegroup.py, hashing.py, variants.py
│  │  ├─ validate/           # base.py, registry.py, images.py, pdf.py, zipfmt.py, office.py, media.py, archive.py, generic.py
│  │  ├─ decide/             # scoring.py, rules.py
│  │  ├─ actions/            # plan.py, preflight.py, executor.py, undo.py, journal.py
│  │  ├─ store/              # db.py, schema.sql, migrations/
│  │  └─ platform/win/       # recycle.py, links.py, fileid.py, media_type.py, restart_manager.py
│  ├─ services/              # Qt-facing orchestration, workers, cancellation
│  └─ ui/
│     ├─ models/             # GroupModel, MemberModel, CorruptionModel (QAbstractItemModel over SQLite)
│     ├─ views/              # scan_setup, progress, duplicates, corruption, plan, history, settings, reports
│     ├─ widgets/            # preview panes, hex view
│     └─ resources/          # .qrc, icons, translations
├─ tests/
│  ├─ unit/  integration/  ui/  perf/
│  └─ fixtures/              # generator scripts, not large binaries
├─ tools/
│  ├─ gen_corpus.py          # synthetic tree: N files, dup ratio, injected corruption
│  └─ bench.py
├─ packaging/
│  ├─ pyinstaller.spec  (nuitka.cfg later)
│  ├─ installer.iss          # Inno Setup
│  └─ third_party/           # ffmpeg LGPL build notice, licenses
├─ docs/
└─ .github/workflows/  ci.yml  release.yml
```

---

## 10. Testing strategy

- **Unit (pytest)**: name normalization, size/partial/full-hash grouping, prefix detection, zero-run detection, scoring/rules, plan generation, journal state machine. Property-based tests (Hypothesis) for grouping invariants ("no group ever contains two files with different full hashes", "keeper is never a corrupt file when a healthy one exists").
- **Validator corpus**: a generated fixture set per format, with good files plus systematically damaged variants: truncated at 10/50/90%, zero-filled block, flipped bytes in header/body, wrong extension, missing EOI/`%%EOF`/central directory. Expected status per file is checked in. The test asserts per-format **detection rate** and **false-positive rate = 0 on good files** (the key metric: a false positive could make the app discard the good copy).
- **Integration**: `gen_corpus.py` builds a 10k-file tree in a temp dir with known duplicate and variant groups and corruptions. A headless end-to-end run (scan → group → decide → dry run → execute to quarantine → undo) asserts the final tree is byte-identical to the original after undo.
- **Windows platform tests** (Windows runners only): Recycle Bin round-trip, hardlink replace + undo, long paths (>260 chars), Unicode/Persian filenames, read-only/hidden files, locked files, junction loops.
- **Crash/resume tests**: kill the process mid-scan and mid-execute (subprocess + `TerminateProcess`). Restart and assert a correct resume and journal consistency.
- **UI (pytest-qt)**: smoke tests of each screen, model correctness with 100k fake rows, no blocking of the event loop during scans.
- **Performance (nightly/manual)**: 500k-file synthetic tree. Track enumerate files/s, hash MB/s, DB size, and peak RAM (target < 500 MB at 1M files). Fail on a regression of more than 20%.
- **Static**: ruff, mypy (strict for `core/`), and an import-linter rule that `core` must not import Qt.

---

## 11. CI/CD (GitHub Actions)

**`ci.yml`** (on PR/push):
- Matrix: `windows-latest` (primary) + `ubuntu-latest` (core-only unit tests, fast feedback). Python 3.12.
- Steps: checkout → set up uv/Python → cache deps → ruff + mypy → pytest (unit + integration; pytest-qt with offscreen platform on Linux, native on Windows) → upload junit + coverage.
- Windows-only job: platform tests and a PyInstaller build smoke test (launch the exe with `--self-test`, which loads all validators, opens the DB, and exits 0).

**`release.yml`** (on tag `v*`):
- Windows runner: build the PyInstaller one-folder bundle (bundling the LGPL ffmpeg/ffprobe, unrar/7z if licensed) → **sign** the exe/dlls with signtool (certificate from a GitHub secret, or Azure Trusted Signing) → compile the **Inno Setup** installer (`iscc packaging\installer.iss`, per-user install by default with no admin needed, Start-menu entry, uninstaller that leaves the catalog unless asked) → sign the installer → also build a portable zip → SHA-256 checksums → create a GitHub Release with the artifacts.
- Optional later: winget manifest PR, MSIX package.

---

## 12. Milestones

| # | Milestone | Scope / exit criteria |
|---|---|---|
| M0 | Skeleton | Repo, pyproject, CI green on Windows, empty PySide6 window, packaged exe launches from CI artifact |
| M1 | Scan engine (headless) | Walk + size group + partial/full hash + SQLite catalog + incremental cache + resume. CLI-style harness. 500k synthetic files scanned, rescan < 1 min |
| M2 | Duplicates UI | Scan setup + progress + Duplicates workbench (lazy models, filters, previews for images). Read-only, no actions yet |
| M3 | Corruption detection | Generic checks + MVP validators (JPEG/PNG etc., PDF, ZIP/OOXML, audio, video via ffprobe), process pool with timeouts, variant groups (name key, prefix, zero-fill, block diff), keeper scoring, Corruption screen. Corpus tests at 0 false positives |
| M4 | Safe actions | Action Plan, dry run, pre-flight, journaled executor, Recycle Bin / quarantine / hardlink, logs, History + Undo. Crash-mid-execute test passes |
| M5 | MVP polish → **v1.0** | Keeper rules, protected folders, exclusions, reports/export (CSV/HTML), settings, dark mode, signed installer via release workflow, user docs. Beta on the real drive (dry run first) |
| M6 | v1.1 | Rule-based organizer & batch renamer (on the plan engine), empty-folder & large-file finders, treemap, CLI, Deep validation mode, Nuitka evaluation |
| M7 | v1.2 | Similar-image detection (pHash + BK-tree) with side-by-side review |
| M8 | v2 | Repair helpers (to new files), USN-journal watch mode / MFT fast scan (native extension if needed), similar audio/video, localization |

### Key risks
- **False "corrupt" verdicts** could lead to keeping the wrong copy. Mitigations: zero-FP corpus gate, "Needs review" on low confidence, recycle/quarantine by default, undo.
- **Antivirus flags on the packaged Python exe.** Mitigations: code signing, Nuitka evaluation, no UPX.
- **HDD thrashing from too many parallel readers.** Mitigations: per-disk media detection and conservative defaults.
- **Licensing of bundled tools** (ffmpeg LGPL build, unrar license; PySide6 is LGPL, which is fine with dynamic linking via PyInstaller one-folder). Track this in `packaging/third_party/`.
