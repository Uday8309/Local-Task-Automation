"""Shared pytest fixtures for Local Task Automation Studio."""

from __future__ import annotations

import sys
from pathlib import Path
from typing import Generator

import pytest

# Make the project root importable when pytest runs from anywhere.
ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from automation.database import Database  # noqa: E402
from automation.settings_store import Settings  # noqa: E402


@pytest.fixture()
def db(tmp_path: Path) -> Database:
    """A fresh SQLite database in a temp directory."""
    return Database(tmp_path / "test.db")


@pytest.fixture()
def settings(tmp_path: Path) -> Generator[Settings, None, None]:
    """Settings rooted in a temp directory (no real user data touched)."""
    import os

    data_dir = tmp_path / "data"
    data_dir.mkdir(exist_ok=True)
    os.environ["LTA_DATA_DIR"] = str(data_dir)
    s = Settings()
    s.ensure_dirs()
    yield s
    os.environ.pop("LTA_DATA_DIR", None)


@pytest.fixture()
def allowed_dir(tmp_path: Path) -> Path:
    """A directory where file operations are permitted."""
    folder = tmp_path / "allowed"
    folder.mkdir()
    return folder
