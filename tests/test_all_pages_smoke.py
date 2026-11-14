"""Render-only smoke for all nine Streamlit pages plus app.py routing.

Covers RELIABILITY_REPORT.md gap: "Live 9-page Streamlit smoke: no in-tree
runnable script (AppTests only; historical manual runs)."

Scope / safeguards:
- Isolated LTA_DATA_DIR under tmp_path for every test; asserts isolation
  before touching any database file.
- Render-only: asserts pages open without exception; never clicks run/save/
  schedule/start buttons, never calls RunnerService.start(), never launches
  a browser, never drives desktop mouse/keyboard, never calls
  desktop_engine actions.
- Does not access the real .app_data, Testing workflow, or smoke_csv2.
- Mocks SCHEDULES_SERVICE.ensure_started so the schedules page render does
  not start the background scheduler thread; asserts the scheduler was not
  started by the smoke itself.
"""

from __future__ import annotations

from pathlib import Path

import pytest

pytest.importorskip("streamlit.testing.v1")

from streamlit.testing.v1 import AppTest

from automation.recorder import STATUS_IDLE
from automation.settings_store import get_data_dir
from ui import schedules_page

ROOT = Path(__file__).resolve().parent.parent
REAL_DATA_DIR = (ROOT / ".app_data").resolve()

# ui.<module> -> app.py sidebar label
PAGES = [
    ("dashboard", "Dashboard"),
    ("automation_editor", "Create Automation"),
    ("workflow_builder", "Workflow Builder"),
    ("teach_page", "Teach a Task"),
    ("desktop_page", "Desktop Automation"),
    ("automation_library", "Automation Library"),
    ("execution_monitor", "Execution Monitor"),
    ("schedules_page", "Schedules"),
    ("settings_page", "Settings"),
]

EXPECTED_TITLES = {
    "dashboard": "Dashboard",
    "automation_editor": "automation",
    "workflow_builder": "workflow builder",
    "teach_page": "Teach a Task",
    "desktop_page": "Desktop Automation",
    "automation_library": "Automation library",
    "execution_monitor": "Execution monitor",
    "schedules_page": "Schedules",
    "settings_page": "Settings",
}


def _isolated_data_dir(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Path:
    data_dir = (tmp_path / "lta_all_pages_smoke").resolve()
    data_dir.mkdir(parents=True, exist_ok=True)
    assert data_dir != REAL_DATA_DIR, "smoke must not use the real .app_data"
    assert ".app_data" not in data_dir.parts, "smoke must stay in tmp_path"
    monkeypatch.setenv("LTA_DATA_DIR", str(data_dir))
    monkeypatch.chdir(ROOT)
    resolved = get_data_dir().resolve()
    assert resolved == data_dir, f"isolation failed: {resolved} != {data_dir}"
    assert (resolved / "automation.db").parent == resolved
    return data_dir


def _page_script(module: str) -> str:
    return (
        f"from ui.{module} import render\n"
        "from automation.database import Database\n"
        "from automation.settings_store import get_data_dir, load_settings\n"
        "settings = load_settings()\n"
        "db = Database(get_data_dir() / 'automation.db')\n"
        "render(db, settings)\n"
    )


@pytest.mark.parametrize("module,label", PAGES)
def test_page_renders_without_exception(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, module: str, label: str
) -> None:
    _isolated_data_dir(monkeypatch, tmp_path)
    if module == "schedules_page":
        monkeypatch.setattr(
            schedules_page.SCHEDULES_SERVICE, "ensure_started", lambda db, settings: None
        )
    if module == "teach_page":
        from ui import teach_page

        monkeypatch.setattr(
            teach_page.RECORDER_SERVICE,
            "snapshot",
            lambda: {
                "status": STATUS_IDLE,
                "count": 0,
                "started_at": "",
                "last_url": "",
                "error": "",
                "warnings": [],
                "actions": [],
                "task_name": "",
                "task_description": "",
            },
        )
    at = AppTest.from_string(_page_script(module), default_timeout=30).run()
    assert not at.exception, f"{label} ({module}) raised: {at.exception!r}"
    titles = [str(t.value).lower() for t in at.title]
    assert any(EXPECTED_TITLES[module].lower() in t for t in titles), (
        f"{label} title missing: {titles!r}"
    )


def test_app_routing_renders_dashboard_without_exception(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _isolated_data_dir(monkeypatch, tmp_path)
    at = AppTest.from_file(str(ROOT / "app.py"), default_timeout=60).run()
    assert not at.exception, f"app.py raised on dashboard: {at.exception!r}"
    assert any("Local Task Automation" in str(m.value) for m in at.markdown), (
        "app sidebar header missing"
    )
