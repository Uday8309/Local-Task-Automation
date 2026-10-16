"""Stop the Local Task Automation Studio server (one-click entry point).

Stops only the server this launcher started (by recorded PID); never touches
unrelated processes. See ``launcher.py`` for the implementation.
"""

from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

import launcher  # noqa: E402

if __name__ == "__main__":
    raise SystemExit(launcher.main_stop())
