from __future__ import annotations

from pathlib import Path

import pytest
from streamlit.testing.v1 import AppTest

from automation.recorder import STATUS_STOPPED
from ui import teach_page


def test_stopped_teaching_session_renders_current_page(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    """The stopped-session review page shows its current URL without errors."""
    monkeypatch.setenv("LTA_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.chdir(Path(__file__).resolve().parent.parent)
    snapshot = {
        "status": STATUS_STOPPED,
        "count": 1,
        "started_at": "2026-10-15T08:00:00+00:00",
        "last_url": "http://127.0.0.1:8765/form",
        "error": "",
        "warnings": [],
        "actions": [{"action_id": "action_1"}],
        "task_name": "Local test task",
        "task_description": "",
    }
    monkeypatch.setattr(teach_page.RECORDER_SERVICE, "snapshot", lambda: snapshot)
    monkeypatch.setattr(teach_page, "_timeline", lambda _snapshot: None)

    at = AppTest.from_string(
        "from automation.database import Database\n"
        "from automation.settings_store import get_data_dir, load_settings\n"
        "from ui.teach_page import render\n"
        "settings = load_settings()\n"
        "render(Database(get_data_dir() / 'automation.db'), settings)\n",
        default_timeout=30,
    ).run()

    assert not at.exception, f"Teach a Task review render failed: {at.exception!r}"
    assert any(
        "Current page: http://127.0.0.1:8765/form" in element.value
        for element in at.caption
    )
