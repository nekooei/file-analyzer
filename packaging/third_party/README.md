# Third-party licenses

Track bundled and linked components here before a release ships them. Do not add
binaries until the license text and source-offer obligations are recorded.

| Component | License | Status |
| --- | --- | --- |
| PySide6 / Qt 6 | LGPL-3.0 (or GPL-2.0 / GPL-3.0) | Runtime dependency. The PyInstaller build is one-folder so the Qt libraries stay separate and can be replaced. Ship the LGPL license text with the installer before the first public release. |
| Pillow | MIT-CMU | Runtime dependency for image validation. The one-folder build collects the Pillow plugins. |
| pikepdf | MPL-2.0 | Runtime dependency for PDF structure checks. The build collects its qpdf library (Apache-2.0). |
| pypdf | BSD-3-Clause | Runtime dependency. Fallback PDF reader. |
| olefile | BSD | Runtime dependency for legacy Office documents. |
| mutagen | GPL-2.0-or-later | Runtime dependency for audio metadata. Ship its license text with the installer before a public release. |
| py7zr | LGPL-2.1-or-later | Runtime dependency for 7z archives. The one-folder build keeps it replaceable. |
| blake3 | CC0-1.0 or Apache-2.0 | Runtime dependency. Native hashing library. |
| xxhash | BSD-2-Clause | Runtime dependency. Native partial-hash library. |
| FFmpeg / FFprobe | LGPL-2.1 or later | Not bundled yet. When media validation needs it, ship an LGPL build (no `--enable-gpl`, no `--enable-nonfree`) plus its license and the corresponding source offer. |
| unrar | unRAR license (not OSI open source) | Not bundled. Check the license before adding it. |
| 7-Zip | LGPL / BSD-3-Clause, depending on the binary | Not bundled. Check which binary and license apply before adding it. |

Place the matching license texts in this directory when a component is added.
