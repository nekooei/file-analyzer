# File Analyzer

File Analyzer scans a folder or a drive, groups duplicate files, and shows which
copies look damaged. A merge keeps one file and removes the others. Nothing is
deleted until you confirm a preview.

## Scan

1. Click **Browse…** and choose a folder or a drive, for example `D:\`.
2. Leave **Deep check** off for a normal scan. Turn it on when you want a slower,
   fuller check of media files.
3. Click **Scan**. The scan runs in the background. **Cancel** stops it.

The result is a list of groups. Double-click a file to open its folder. Right-click
a file to copy its path.

**Settings…** changes what the next scan skips, which folders are protected, how
the keeper is chosen, how many files are hashed at once, and the theme. Those
choices are saved on this PC and used the next time you scan.

## Duplicate groups and damaged-copy groups

Two kinds of group appear in the list:

- **Identical copies.** The files are the same size and the same bytes. They are
  all healthy or all damaged together. Merging keeps one and removes the rest.
- **Damaged / partial copies.** The names look like copies (`photo.jpg`,
  `photo (1).jpg`, `photo - Copy.jpg`) and the bytes show that one file is a
  shortened or altered version of another. Each file is checked on its own. The
  healthy one is the keeper.

Files that only share a name, and are not the same bytes or a damaged copy of
each other, are not grouped.

## Quick and Deep

**Quick** (Deep check off) reads headers and structure: image markers, ZIP and
Office archives, PDF trailers, and similar checks. It is the normal scan.

**Deep** (Deep check on) also fully decodes media and verifies FLAC checksums.
It is slower. Use it when a quick scan is not enough.

## Merge, quarantine, hardlinks, and undo

Click **Merge duplicates…** to preview the plan. This is a dry run: the disk
does not change. Choose what happens to the copies that are not kept:

- **Recycle Bin** (the default). Restore them from the Recycle Bin, or undo the
  merge from **History…**.
- **Quarantine folder.** Files move to `FileAnalyzer-Quarantine` on that drive,
  under a folder named for the plan. Undo moves them back.
- **Replace with hardlink.** On the same NTFS volume, the extra paths become
  another name for the kept file. A damaged copy is never hardlinked. Undo
  replaces the link with a real copy.

Confirm the preview to run the plan. **History…** lists past plans, opens each
plan's log, and can undo a plan. Undo checks the file contents again.

## Organize

**Organize…** asks an OpenAI-compatible model how to group a folder, then shows
a preview. Nothing moves until you click **Apply**.

1. Open **Settings → AI**. Enter the gateway URL (for example
   `https://api.openai.com/v1`), the model name, and an API key.
   **Test connection** sends one short request.
   The URL and the model are saved with the other settings. The API key is
   stored in Windows Credential Manager as `FileAnalyzer/ai-gateway`. It is not
   written to the settings file, the catalog, or a log. Clearing the key
   deletes that credential. On other systems the key stays in memory until you
   close the app.
2. Choose a folder. If you have scanned one, that folder is the default.
   The app sends counts, extensions, year ranges, and a few file names. It does
   not send file contents. At most about 150 immediate folders are described;
   the rest are counted as omitted.
3. The preview shows the summary, the rules, how many files would land in each
   folder, any name collisions, and the first 200 moves. Collisions and
   protected paths stay where they are.
4. **Apply** moves the files. Creating a missing destination folder is part of
   the move. **History → Undo** puts the files back.

A destination has to be a relative folder. The only placeholders are `{year}`,
`{month}`, `{ext}`, and `{stem}`. A suggestion that contains `..` or a drive
letter is ignored.

If a merge is interrupted, the next launch finishes or undoes the leftover step
before you continue.

## Resume

**Cancel**, or closing the app in the middle of a scan, leaves a checkpoint.
The next time you open File Analyzer, **Resume** is available and the folder is
filled in. Resume scans that folder again and does not rehash a file whose size
and modification time are unchanged. On Windows, a file that was moved or renamed
is recognized by its NTFS file id, so its saved hash is kept. On Linux and on
network drives, the app uses the path, size, and modification time instead.

## Where data lives

On Windows, data is in `%LOCALAPPDATA%\FileAnalyzer\`:

- `catalog.db` is the hash cache, the scan checkpoint, and the action journal.
- The AI gateway key is not in this folder. On Windows it is in Credential Manager.
- `logs\plan-<id>.log` is the readable log for one preview or merge.
- `logs\plan-<id>.json` is the same plan in JSON.

The uninstaller leaves this folder in place unless you choose to delete it.

## What the app will never delete

- The last remaining copy of a file.
- Files under Windows, Program Files, ProgramData, `$RECYCLE.BIN`, or
  System Volume Information. AppData is included unless **Settings** allows it.
  Extra folders you add under **Protected folders** are treated the same way.
- A file whose contents were not verified.
- A whole group marked **Needs review** or **No healthy copy**. Those groups
  are not part of a bulk merge.
- A file in a folder you marked **Never remove from**, when another copy can
  be kept instead.

Permanent deletion is not offered. Removed files go to the Recycle Bin, to
quarantine, or become hardlinks.

## Reports

After a scan, the **Reports** menu can save:

- a CSV of duplicate groups (kind, reclaimable bytes, keeper, member, status, role)
- a CSV of suspect, corrupt, and error files
- an HTML report with the summary counts and both tables

The HTML report opens after you save it. The menu stays disabled, with a prompt
to scan first, until a scan has finished.

## Theme

**Settings → I/O and theme** can follow Windows, or stay light or dark.
**System** reads the Windows app theme (light or dark). On other systems it
keeps the theme already in use.

## Install

The Windows installer is per-user. It does not need an administrator. It adds a
Start menu entry and an uninstaller. A signed public build is produced only when
the release is configured with the `SIGNING_CERT` and `SIGNING_CERT_PASSWORD`
secrets; those names are also described in the repository README.
