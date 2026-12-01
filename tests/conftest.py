"""Pytest defaults shared by every test package."""

from __future__ import annotations

import os
import sys

# Qt 6 refuses to import its platform plugin without a display. Set this
# before any test module imports PySide6. Windows CI uses the native plugin.
if sys.platform.startswith("linux"):
    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
