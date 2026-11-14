"""Regression tests for the Schedules page UI."""

from __future__ import annotations

from pathlib import Path

import pytest

pytest.importorskip("streamlit.testing.v1")

from streamlit.testing.v1 import AppTest

from automation.database import Database
from automation.models import Step, Workflow
from automation.settings_store import get_data_dir
from ui import schedules_page

ROOT = Path(__file__).resolve().parent.parent

SCRIPT = (
    "from ui.schedules_page import render\n"
    "from automation.database import Database\n"
    "from automation.settings_store import get_data_dir, Settings\n"
    "db = Database(get_data_dir() / 'automation.db')\n"
    "render(db, Settings())\n"
)


def test_schedules_page_opens_with_a_saved_workflow(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    data_dir = tmp_path / "schedule_ui"
    data_dir.mkdir()
    monkeypatch.setenv("LTA_DATA_DIR", str(data_dir))
    monkeypatch.chdir(ROOT)
    monkeypatch.setattr(
        schedules_page.SCHEDULES_SERVICE,
        "ensure_started",
        lambda db, settings: pytest.fail(
            "Opening the Schedules page must not own scheduler startup"
        ),
    )

    db = Database(get_data_dir() / "automation.db")
    db.save_workflow(
        Workflow(
            workflow_id="wf_ui_test",
            name="UI test workflow",
            steps=[Step(step_id="step_1", action="verify_text", value="ready")],
        )
    )

    app = AppTest.from_string(SCRIPT, default_timeout=30).run()

    assert not app.exception, f"Schedules page raised: {app.exception!r}"
    assert any(button.label == "💾 Create schedule" for button in app.button)


def test_approval_checkbox_enables_schedule_submission(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    data_dir = tmp_path / "schedule_approval_ui"
    data_dir.mkdir()
    monkeypatch.setenv("LTA_DATA_DIR", str(data_dir))
    monkeypatch.chdir(ROOT)
    monkeypatch.setattr(
        schedules_page.SCHEDULES_SERVICE,
        "ensure_started",
        lambda db, settings: None,
    )

    db = Database(get_data_dir() / "automation.db")
    db.save_workflow(
        Workflow(
            workflow_id="wf_approval_test",
            name="Approval UI test",
            steps=[Step(step_id="step_1", action="verify_text", value="ready")],
        )
    )
    app = AppTest.from_string(SCRIPT, default_timeout=30).run()

    submit = app.button(key="schedule_create")
    assert submit.disabled
    app.checkbox(key="schedule_approval").set_value(True).run()
    assert not app.button(key="schedule_create").disabled


def test_desktop_workflow_cannot_be_scheduled_from_ui(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    data_dir = tmp_path / "schedule_desktop_ui"
    data_dir.mkdir()
    monkeypatch.setenv("LTA_DATA_DIR", str(data_dir))
    monkeypatch.chdir(ROOT)
    monkeypatch.setattr(
        schedules_page.SCHEDULES_SERVICE,
        "ensure_started",
        lambda db, settings: None,
    )

    db = Database(get_data_dir() / "automation.db")
    db.save_workflow(
        Workflow(
            workflow_id="wf_desktop_test",
            name="Desktop UI test",
            steps=[
                Step(
                    step_id="desktop_1",
                    action="desktop_click",
                    target="10,10",
                    retry_count=0,
                    sensitive=True,
                )
            ],
        )
    )
    app = AppTest.from_string(SCRIPT, default_timeout=30).run()

    app.checkbox(key="schedule_approval").set_value(True).run()
    app.button(key="schedule_create").click().run()

    assert not app.exception, f"Schedules page raised: {app.exception!r}"
    assert any(
        "cannot be scheduled for unattended execution" in str(error.value).lower()
        for error in app.error
    )
    assert db.list_schedules() == []
