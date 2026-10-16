"""Start the Local Task Automation Studio server (one-click entry point).

Reuses an already-healthy server when possible, otherwise launches a fresh
Streamlit server bound to localhost and opens the browser only after it is
healthy. See ``launcher.py`` for the implementation.
"""

from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

import launcher  # noqa: E402

if __name__ == "__main__":
    raise SystemExit(launcher.main_start())
