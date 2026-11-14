"""Operator recovery controls for uncertain scheduled occurrence claims."""

from __future__ import annotations

from datetime import datetime
from pathlib import Path

import pytest

pytest.importorskip("streamlit.testing.v1")

from streamlit.testing.v1 import AppTest

from automation.database import Database
from automation.models import Step, Workflow
from automation.scheduler import KIND_ONCE, Schedule
from automation.settings_store import get_data_dir
from ui import schedules_page

ROOT = Path(__file__).resolve().parent.parent
SCRIPT = (
    "from ui.schedules_page import render\n"
    "from automation.database import Database\n"
    "from automation.settings_store import Settings, get_data_dir\n"
    "db = Database(get_data_dir() / 'automation.db')\n"
    "render(db, Settings())\n"
)


def _setup_uncertain_claim(
    monkeypatch,
    tmp_path: Path,
    *,
    run_status: str = "interrupted",
    execution_status: str = "",
    message: str = "Outcome could not be confirmed.",
):
    data_dir = tmp_path / "claim_recovery_ui"
    data_dir.mkdir()
    monkeypatch.setenv("LTA_DATA_DIR", str(data_dir))
    monkeypatch.chdir(ROOT)
    monkeypatch.setattr(
        schedules_page.SCHEDULES_SERVICE,
        "ensure_started",
        lambda db, settings: None,
    )
    db = Database(get_data_dir() / "automation.db")
    workflow = Workflow(
        workflow_id="wf_claim_ui",
        name="Claim recovery workflow",
        steps=[Step(step_id="step_1", action="verify_text", value="ready")],
    )
    db.save_workflow(workflow)
    schedule = Schedule(
        schedule_id="sched_claim_ui",
        workflow_id=workflow.workflow_id,
        kind=KIND_ONCE,
        time_of_day="09:00",
        timezone="local",
        run_date="2020-01-01",
        next_run_at="2020-01-01T09:00",
    )
    db.save_schedule(schedule.to_dict())
    claim_id = db.claim_occurrence(
        {
            "schedule_id": schedule.schedule_id,
            "next_run_at": schedule.next_run_at,
        },
        datetime(2020, 1, 1, 9, 5).astimezone(),
    )
    assert claim_id is not None
    execution_id = ""
    if execution_status:
        execution_id = "exec_claim_ui"
        db.create_execution(
            execution_id, workflow.workflow_id, workflow.name, total_steps=1
        )
        db.update_execution(execution_id, execution_status)
    db.record_schedule_run({
        "schedule_run_id": "srun_claim_ui",
        "schedule_id": schedule.schedule_id,
        "workflow_id": workflow.workflow_id,
        "planned_time": schedule.next_run_at,
        "status": run_status,
        "execution_id": execution_id,
        "message": message,
        "claim_id": claim_id,
    })
    return db, claim_id


def test_interrupted_claim_is_uncertain_without_not_started_action(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _, claim_id = _setup_uncertain_claim(monkeypatch, tmp_path)
    app = AppTest.from_string(SCRIPT, default_timeout=30).run()

    assert not app.exception
    button_keys = {button.key for button in app.button}
    assert f"claim_not_started_{claim_id}" not in button_keys
    assert any("Uncertain" in str(item.value) for item in app.markdown)
    assert any(
        "does not positively establish" in str(item.value)
        for item in app.caption
    )


def test_contradictory_run_and_execution_statuses_expose_no_actions(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _, claim_id = _setup_uncertain_claim(
        monkeypatch,
        tmp_path,
        run_status="failed",
        execution_status="success",
    )
    app = AppTest.from_string(SCRIPT, default_timeout=30).run()

    assert not app.exception
    button_keys = {button.key for button in app.button}
    assert f"claim_not_started_{claim_id}" not in button_keys
    assert f"claim_completed_{claim_id}" not in button_keys
    assert f"claim_failed_{claim_id}" not in button_keys
    assert any("does not consistently report success" in str(item.value) for item in app.caption)


def test_uncertain_claim_ui_requires_reason_and_confirmation(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    db, claim_id = _setup_uncertain_claim(
        monkeypatch,
        tmp_path,
        run_status="failed",
        message=(
            "Could not start workflow; it was not started: "
            "RuntimeError: runner unavailable"
        ),
    )
    app = AppTest.from_string(SCRIPT, default_timeout=30).run()

    assert not app.exception

    assert app.button(key=f"claim_not_started_{claim_id}")
    assert any(
        "known pre-start failure" in str(item.value) for item in app.caption
    )

    app.button(key=f"claim_not_started_{claim_id}").click().run()
    assert not app.exception
    submit_key = f"claim_resolution_submit_{claim_id}"
    assert app.button(key=submit_key).disabled

    app.text_area(key=f"claim_resolution_reason_{claim_id}").set_value(
        "Checked the runner log; it never accepted the workflow."
    )
    app.checkbox(key=f"claim_resolution_confirm_{claim_id}").set_value(True)
    app.run()
    assert not app.button(key=submit_key).disabled
    app.button(key=submit_key).click().run()

    assert not app.exception
    with db._connect() as conn:
        claim = conn.execute(
            "SELECT status FROM occurrence_claims WHERE claim_id = ?",
            (claim_id,),
        ).fetchone()
        audit = conn.execute(
            """SELECT resolution, reason FROM occurrence_claim_resolutions
               WHERE claim_id = ?""",
            (claim_id,),
        ).fetchone()
    assert claim["status"] == "released"
    assert audit["resolution"] == "not_started"
    assert audit["reason"] == (
        "Checked the runner log; it never accepted the workflow."
    )


def test_claim_resolution_persistence_error_is_shown_to_operator(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    db, claim_id = _setup_uncertain_claim(
        monkeypatch,
        tmp_path,
        run_status="failed",
        message=(
            "Could not start workflow; it was not started: "
            "RuntimeError: runner unavailable"
        ),
    )

    def fail_resolution(self, *_args, **_kwargs):
        raise ValueError("Claim was resolved by another operator.")

    monkeypatch.setattr(Database, "resolve_occurrence_claim", fail_resolution)
    app = AppTest.from_string(SCRIPT, default_timeout=30).run()
    app.button(key=f"claim_not_started_{claim_id}").click().run()
    app.text_area(key=f"claim_resolution_reason_{claim_id}").set_value(
        "Confirmed not started."
    )
    app.checkbox(key=f"claim_resolution_confirm_{claim_id}").set_value(True)
    app.run()
    assert not app.button(key=f"claim_resolution_submit_{claim_id}").disabled, (
        app.text_area(key=f"claim_resolution_reason_{claim_id}").value,
        app.checkbox(key=f"claim_resolution_confirm_{claim_id}").value,
    )
    app.button(key=f"claim_resolution_submit_{claim_id}").click().run()

    assert not app.exception
    assert any(
        "Claim was resolved by another operator." in str(item.value)
        for item in app.error
    )
    assert db.has_active_claim(int(claim_id))
