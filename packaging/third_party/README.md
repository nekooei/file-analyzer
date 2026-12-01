# Third-party licenses

Track bundled and linked components here before a release ships them. Do not add
binaries until the license text and source-offer obligations are recorded.

| Component | License | Status |
| --- | --- | --- |
| PySide6 / Qt 6 | LGPL-3.0 (or GPL-2.0 / GPL-3.0) | Runtime dependency. The PyInstaller build is one-folder so the Qt libraries stay separate and can be replaced. Ship the LGPL license text with the installer before the first public release. |
| Pillow | MIT-CMU | Runtime dependency for image validation. The one-folder build collects the Pillow plugins. |
| Send2Trash | BSD-3-Clause | Runtime dependency. Sends removed copies to the system trash. On Windows the modern path needs pywin32, which is not bundled; the library falls back to `SHFileOperation`. |
| blake3 | CC0-1.0 or Apache-2.0 | Runtime dependency. Native hashing library. |
| xxhash | BSD-2-Clause | Runtime dependency. Native partial-hash library. |
| FFmpeg / FFprobe | LGPL-2.1 or later | Not bundled yet. When media validation needs it, ship an LGPL build (no `--enable-gpl`, no `--enable-nonfree`) plus its license and the corresponding source offer. |
| unrar | unRAR license (not OSI open source) | Not bundled. Check the license before adding it. |
| 7-Zip | LGPL / BSD-3-Clause, depending on the binary | Not bundled. Check which binary and license apply before adding it. |

Place the matching license texts in this directory when a component is added.
