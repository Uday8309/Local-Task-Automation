"""Tests for the visual workflow builder (automation/builder.py).

Pure-logic tests: no Streamlit, no browser, no desktop. They verify the
builder cannot bypass the existing schema/validator, preserves workflow
identity, keeps step order and rejects unknown actions or extra fields.
"""

from __future__ import annotations

import pytest

from automation import builder as B
from automation.database import Database
from automation.models import ALLOWED_ACTIONS, CSV_ACTIONS, Step, Workflow
from automation.runner import RUNNER_SERVICE
from automation.settings_store import Settings
from automation.validator import validate_workflow


def _row(action, **kw):
    row = {"action": action, "description": "", "target": "", "value": "",
           "url": "", "timeout": 30, "retry_count": 0,
           "expected_result": "", "requires_manual": False,
           "sensitive": False}
    row.update(kw)
    return row


# ---------------------------------------------------------------------------
# Data conversion: rows <-> steps
# ---------------------------------------------------------------------------
def test_row_step_roundtrip_preserves_everything():
    step = Step(step_id="s1", action="open_url", url="https://example.com",
                description="Open the site", timeout=20, retry_count=1,
                expected_result="Page loaded")
    row = B.row_from_step(step)
    back = B.step_from_row(row)
    assert back.to_dict() == step.to_dict()


def test_rows_preserve_order():
    rows = [
        _row("desktop_click", target="1,2"),
        _row("open_url", url="https://example.com"),
        _row("create_folder", target="reports"),
        _row("desktop_press", value="enter"),
    ]
    steps = B.steps_from_rows(rows)
    assert [s.action for s in steps] == [
        "desktop_click", "open_url", "create_folder", "desktop_press"]


def test_step_ids_are_generated_when_missing():
    rows = [_row("verify_text", value="hi")]
    steps = B.steps_from_rows(rows)
    assert steps[0].step_id.startswith("step_")


def test_catalog_covers_allowed_actions_except_manual_wait():
    """Every catalog action must be a real workflow action."""
    for action in B.ACTION_CATALOG:
        assert action in ALLOWED_ACTIONS


def test_fields_for_unknown_action_is_empty():
    assert B.fields_for("desktop_hotkey") == []


# ---------------------------------------------------------------------------
# Unknown actions and smuggled fields are rejected
# ---------------------------------------------------------------------------
def test_unknown_action_rejected():
    with pytest.raises(ValueError, match="Unknown action"):
        B.step_from_row(_row("run_shell_command"))


def test_extra_fields_are_dropped():
    """A crafted row cannot smuggle attributes onto a Step."""
    row = _row("verify_text", value="ok")
    row["__class__"] = "evil"
    row["execute"] = "rm -rf /"
    step = B.step_from_row(row)
    assert not hasattr(step, "execute")
    assert set(step.to_dict()) == set(Step(step_id="x", action="click").to_dict())


def test_validate_rows_reports_unknown_action():
    errors = B.validate_rows([_row("desktop_hotkey")])
    assert errors and "Unknown action" in errors[0]


def test_validate_rows_reports_invalid_parameters():
    errors = B.validate_rows([_row("desktop_click", target="not-coords")])
    assert errors
    errors = B.validate_rows([_row("desktop_press", value="win+d")])
    assert errors
    errors = B.validate_rows([_row("desktop_wait", value="999")])
    assert errors
    errors = B.validate_rows([_row("open_url", url="file:///etc/passwd")])
    assert errors


def test_valid_rows_pass_validation():
    rows = [
        _row("open_url", url="https://example.com", description="Open"),
        _row("verify_text", value="Example", description="Check text"),
        _row("create_folder", target="reports", description="Make folder",
             sensitive=True),
        _row("read_csv", target="data.csv", description="Read data"),
        _row("filter_rows", target="data.csv",
             value='eq(Product, "Pen")', url="out.csv",
             description="Filter rows", sensitive=True),
        _row("select_columns", target="data.csv",
             value="select_columns(Product, Price)", url="out.csv",
             description="Pick columns", sensitive=True),
        _row("calculate_summary", target="data.csv",
             value="sum(Price)", description="Summarise"),
        _row("write_csv", target="data.csv", value="out.csv",
             description="Write output", sensitive=True),
        _row("desktop_move", target="10,20", description="Move pointer"),
    ]
    assert B.validate_rows(rows) == []


def test_csv_group_exposes_all_csv_actions():
    groups = B.catalog_groups()
    assert "CSV" in groups
    assert groups["CSV"] == list(CSV_ACTIONS)


def test_csv_fields_match_runner_parameter_contract():
    assert [f["name"] for f in B.fields_for("read_csv")] == ["target"]
    assert [f["name"] for f in B.fields_for("filter_rows")] == [
        "target", "value", "url"]
    assert [f["name"] for f in B.fields_for("select_columns")] == [
        "target", "value", "url"]
    assert [f["name"] for f in B.fields_for("calculate_summary")] == [
        "target", "value"]
    assert [f["name"] for f in B.fields_for("write_csv")] == [
        "target", "value"]
    # Operation fields are required exactly where the validator demands them.
    by_name = {f["name"]: f for f in B.fields_for("filter_rows")}
    assert by_name["target"]["required"] and by_name["value"]["required"]
    assert not by_name["url"]["required"]


def test_csv_rows_roundtrip_and_validate():
    rows = [
        _row("read_csv", target="data.csv", description="Read"),
        _row("filter_rows", target="data.csv",
             value='ge(Price, "20")', url="filtered.csv",
             description="Filter", sensitive=True),
        _row("calculate_summary", target="filtered.csv",
             value="sum(Price)", description="Sum"),
    ]
    steps = B.steps_from_rows(rows)
    assert [s.action for s in steps] == [
        "read_csv", "filter_rows", "calculate_summary"]
    assert steps[1].target == "data.csv"
    assert steps[1].value == 'ge(Price, "20")'
    assert steps[1].url == "filtered.csv"
    assert B.validate_rows(rows) == []


def test_csv_rows_missing_operation_fail_validation():
    assert B.validate_rows([_row("filter_rows", target="data.csv")])
    assert B.validate_rows([_row("select_columns", target="data.csv")])
    assert B.validate_rows([_row("calculate_summary", target="data.csv")])
    assert B.validate_rows([_row("write_csv", target="data.csv")])
    assert B.validate_rows([_row("read_csv")])



# ---------------------------------------------------------------------------
# Reordering and removal
# ---------------------------------------------------------------------------
def test_move_row_up_and_down():
    rows = [_row("verify_text", value="a"),
            _row("create_folder", target="b"),
            _row("open_url", url="https://example.com")]
    moved = B.move_row(rows, 2, -1)
    assert [r["action"] for r in moved] == [
        "verify_text", "open_url", "create_folder"]
    moved = B.move_row(moved, 0, +1)
    assert [r["action"] for r in moved] == [
        "open_url", "verify_text", "create_folder"]
    # The original list is untouched (pure function).
    assert [r["action"] for r in rows] == [
        "verify_text", "create_folder", "open_url"]


def test_move_row_boundaries_raise():
    rows = [_row("verify_text", value="a"), _row("verify_text", value="b")]
    with pytest.raises(ValueError):
        B.move_row(rows, 0, -1)
    with pytest.raises(ValueError):
        B.move_row(rows, 1, +1)
    with pytest.raises(ValueError):
        B.move_row(rows, 5, +1)


def test_remove_row():
    rows = [_row("verify_text", value="a"),
            _row("create_folder", target="b"),
            _row("open_url", url="https://example.com")]
    remaining = B.remove_row(rows, 1)
    assert [r["action"] for r in remaining] == ["verify_text", "open_url"]
    with pytest.raises(ValueError):
        B.remove_row(rows, 9)


# ---------------------------------------------------------------------------
# Workflow assembly and identity
# ---------------------------------------------------------------------------
def test_workflow_from_rows_keeps_supplied_id():
    wf = B.workflow_from_rows(
        [_row("verify_text", value="ok")],
        workflow_id="wf_keep_me", name="Kept", description="d",
        timeout=120, expected_outcome="done", created_at="2020-01-01T00:00:00")
    assert wf.workflow_id == "wf_keep_me"
    assert wf.created_at == "2020-01-01T00:00:00"
    assert wf.name == "Kept"
    assert wf.timeout == 120
    assert wf.expected_outcome == "done"


def test_workflow_from_rows_dedupes_step_ids():
    row = _row("verify_text", value="ok", step_id="s_dup")
    wf = B.workflow_from_rows([row, dict(row)], workflow_id="wf_x",
                              name="Dup")
    assert wf.steps[0].step_id != wf.steps[1].step_id


def test_assembled_workflow_validates():
    rows = [
        _row("open_url", url="https://example.com", description="Open"),
        _row("desktop_press", value="ctrl+c", description="Copy", sensitive=True),
    ]
    wf = B.workflow_from_rows(rows, workflow_id="wf_v", name="Valid")
    assert validate_workflow(wf) == []
    assert len(wf.desktop_steps) == 1


# ---------------------------------------------------------------------------
# Persistence and backward compatibility (real SQLite in tmp dir)
# ---------------------------------------------------------------------------
def test_builder_workflow_roundtrips_through_database(db: Database):
    wf = B.workflow_from_rows(
        [_row("open_url", url="https://example.com", description="Open"),
         _row("create_folder", target="reports", description="Folder",
              sensitive=True)],
        workflow_id="wf_db", name="Persisted", description="desc")
    db.save_workflow(wf)
    loaded = db.get_workflow("wf_db")
    assert loaded is not None
    assert loaded.workflow_id == "wf_db"
    assert [s.action for s in loaded.steps] == ["open_url", "create_folder"]
    assert [s.description for s in loaded.steps] == ["Open", "Folder"]


def test_editing_existing_workflow_preserves_id(db: Database):
    """Open -> edit -> save must not change the workflow id."""
    original = Workflow(workflow_id="wf_orig", name="Original", steps=[
        Step(step_id="s1", action="open_url", url="https://example.com",
             description="Open")])
    db.save_workflow(original)

    loaded = db.get_workflow("wf_orig")
    rows = B.rows_from_steps(loaded.steps)
    rows.append(_row("verify_text", value="hi", description="Check"))
    edited = B.workflow_from_rows(
        rows, workflow_id=loaded.workflow_id, name=loaded.name,
        description=loaded.description, created_at=loaded.created_at)
    db.save_workflow(edited)

    again = db.get_workflow("wf_orig")
    assert again.workflow_id == "wf_orig"          # identity unchanged
    assert [s.action for s in again.steps] == ["open_url", "verify_text"]
    assert len(db.list_workflows()) == 1           # no duplicate created


def test_builder_saves_browser_workflow_from_existing_yaml(db: Database):
    """A parser-produced YAML workflow can be opened, edited and re-saved."""
    from automation.parser import parse_documentation
    parsed = parse_documentation(
        "Legacy", "", "Open the website https://example.com\n"
                      "Verify that the page contains Example\n")
    db.save_workflow(parsed.workflow)
    loaded = db.get_workflow(parsed.workflow.workflow_id)

    rows = B.rows_from_steps(loaded.steps)
    edited = B.workflow_from_rows(rows, workflow_id=loaded.workflow_id,
                                  name=loaded.name,
                                  created_at=loaded.created_at)
    assert validate_workflow(edited) == []
    assert edited.to_dict()["steps"] == loaded.to_dict()["steps"]


# ---------------------------------------------------------------------------
# Safety: the builder cannot bypass runner/scheduler/desktop gates
# ---------------------------------------------------------------------------
def test_builder_desktop_workflow_still_needs_runner_approval(
        settings: Settings, db: Database):
    wf = B.workflow_from_rows(
        [_row("desktop_move", target="1,1", description="Move")],
        workflow_id="wf_gate", name="Gate")
    db.save_workflow(wf)
    # The runner service refuses desktop workflows without explicit
    # approval, no matter how the workflow was built.
    with pytest.raises(ValueError, match="desktop actions"):
        RUNNER_SERVICE.start(wf, settings, db)


def test_builder_desktop_workflow_rejected_by_scheduler(
        settings: Settings, db: Database):
    from datetime import timedelta

    from automation.scheduler import KIND_DAILY, Schedule, SchedulerService

    class FakeRunner:
        def __init__(self):
            self.starts = []

        def is_running(self):
            return False

        def start(self, workflow, settings, db):
            self.starts.append(workflow.workflow_id)
            return "exec_never"

    wf = B.workflow_from_rows(
        [_row("desktop_click", target="5,5", description="Click",
              sensitive=True)],
        workflow_id="wf_sched_gate", name="Sched gate")
    db.save_workflow(wf)
    db.save_schedule(Schedule(schedule_id="sched_bg",
                              workflow_id=wf.workflow_id, kind=KIND_DAILY,
                              time_of_day="09:00", timezone="local").to_dict())

    runner = FakeRunner()
    service = SchedulerService(db, settings, runner=runner)
    now = service.clock().replace(hour=10, minute=0)
    service.tick(now)
    service.tick((now + timedelta(days=1)).replace(hour=9, minute=30))

    assert runner.starts == []
    runs = db.list_schedule_runs()
    assert runs and runs[0]["status"] == "blocked_desktop"


def test_builder_cannot_create_retrying_desktop_input():
    """Builder flags risky desktop input; backend rejects an unflagged Step."""
    from automation.validator import validate_step

    rows = [_row("desktop_click", target="1,1", retry_count=0)]
    built = B.steps_from_rows(rows)
    assert built[0].sensitive is True
    assert B.validate_rows(rows) == []

    unflagged = Step(
        step_id="s_unflagged", action="desktop_click", target="1,1",
        retry_count=0, sensitive=False,
    )
    assert any("sensitive" in error for error in validate_step(unflagged))

    bad = [_row("desktop_click", target="1,1", retry_count=3, sensitive=True)]
    assert B.validate_rows(bad)  # rejected by the validator


def test_sensitive_suggestion_flags_destructive_descriptions():
    assert B.suggest_sensitive("Delete the file now") is True
    assert B.suggest_sensitive("Submit the payment") is True
    assert B.suggest_sensitive("Move the mouse to 10, 10") is False


def test_first_assemble_of_blank_draft_mints_stable_id():
    """Regression: a never-saved draft must assemble with a real id.

    ``ui.workflow_builder._assemble`` used to pass the blank draft's empty
    ``workflow_id`` straight through, so the first save stored an empty-id
    workflow. It now mints a stable ``wf_`` id on first assembly; reopening
    keeps whatever id was saved.
    """
    import streamlit as st

    import ui.workflow_builder as page

    st.session_state.wfb_rows = [
        {"action": "open_url", "url": "https://example.com",
         "description": "Open", "timeout": 30, "retry_count": 2,
         "expected_result": "", "requires_manual": False,
         "sensitive": False},
    ]
    st.session_state.wfb_meta = {
        "workflow_id": "", "created_at": "", "name": "Fresh draft",
        "description": "", "timeout": 600, "expected_outcome": "",
    }
    try:
        wf = page._assemble()
        assert wf.workflow_id.startswith("wf_")
        # A second assembly reuses the minted id (stable across renders).
        assert page._assemble().workflow_id == wf.workflow_id
    finally:
        st.session_state.pop("wfb_rows", None)
        st.session_state.pop("wfb_meta", None)

