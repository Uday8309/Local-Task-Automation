"""Real-UI tests for the Visual Workflow Builder page (Phase 6, Task 1).

Exercises ``ui/workflow_builder.py`` through Streamlit's AppTest harness
against an isolated ``LTA_DATA_DIR``. No browser is launched and nothing is
executed for real; execution paths are verified via the approval widgets and
the runner gate rather than by starting runs.
"""

from __future__ import annotations

import os
from pathlib import Path

import pytest

pytest.importorskip("streamlit.testing.v1")

from streamlit.testing.v1 import AppTest

from automation import builder as B
from automation.database import Database
from automation.models import Workflow

ROOT = Path(__file__).resolve().parent.parent

SCRIPT = (
    "from ui.workflow_builder import render\n"
    "from automation.database import Database\n"
    "from automation.settings_store import get_data_dir, load_settings\n"
    "settings = load_settings()\n"
    "db = Database(get_data_dir() / 'automation.db')\n"
    "render(db, settings)\n"
)

SAFE_ROWS = [
    {"action": "open_url", "url": "https://example.com",
     "description": "Open the example site", "timeout": 30,
     "retry_count": 0, "expected_result": "",
     "requires_manual": False, "sensitive": False},
    {"action": "verify_text", "value": "Example Domain",
     "description": "Expect tagline", "timeout": 30,
     "retry_count": 0, "expected_result": "",
     "requires_manual": False, "sensitive": False},
]


def _make_at(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> AppTest:
    data_dir = tmp_path / "lta_ui"
    data_dir.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("LTA_DATA_DIR", str(data_dir))
    monkeypatch.chdir(ROOT)
    at = AppTest.from_string(SCRIPT, default_timeout=30)
    at.run()
    assert not at.exception, f"page raised on open: {at.exception!r}"
    return at


def test_builder_page_opens_and_catalog_lists_actions(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    at = _make_at(monkeypatch, tmp_path)
    assert "Visual workflow builder" in at.title[0].value
    at.selectbox(key="wfb_group").set_value("File").run()
    file_options = [str(o) for o in at.selectbox(key="wfb_action").options]
    assert any(o.startswith("create_folder") for o in file_options)
    at.selectbox(key="wfb_group").set_value("Desktop").run()
    desk_options = [str(o) for o in at.selectbox(key="wfb_action").options]
    assert any(o.startswith("desktop_click") for o in desk_options)
    assert any(o.startswith("desktop_wait") for o in desk_options)


def test_add_step_and_preview_through_real_widgets(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    at = _make_at(monkeypatch, tmp_path)
    # Default action is open_url; its field key is wfb_f_url.
    at.text_input(key="wfb_f_url").set_value("https://example.com").run()
    at.button(key="wfb_add_step").click().run()
    assert not at.exception
    assert len(at.session_state["wfb_rows"]) == 1
    assert at.session_state["wfb_rows"][0]["action"] == "open_url"
    assert any("open_url" in str(m.value) for m in at.markdown)

    at.button(key="wfb_preview").click().run()
    assert not at.exception
    assert any("Preview" in str(s.value) for s in at.subheader)


def test_invalid_parameters_show_useful_errors(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    at = _make_at(monkeypatch, tmp_path)
    # Leave the URL empty on purpose.
    at.button(key="wfb_add_step").click().run()
    assert not at.exception
    assert len(at.error) > 0, "expected a visible validation error"
    assert len(at.session_state["wfb_rows"]) == 0
    # The page must stay usable afterwards.
    at.text_input(key="wfb_f_url").set_value("https://example.com").run()
    at.button(key="wfb_add_step").click().run()
    assert not at.exception
    assert len(at.session_state["wfb_rows"]) == 1
    # Validate must now pass and report success.
    at.button(key="wfb_validate").click().run()
    assert len(at.success) > 0


def test_reorder_and_remove_steps_through_real_widgets(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    at = _make_at(monkeypatch, tmp_path)
    at.session_state["wfb_rows"] = [dict(r) for r in SAFE_ROWS]
    at.run()
    at.button(key="wfb_up_1").click().run()
    assert not at.exception
    assert at.session_state["wfb_rows"][0]["action"] == "verify_text"
    at.button(key="wfb_down_0").click().run()
    assert at.session_state["wfb_rows"][0]["action"] == "open_url"

    # First click arms the confirmation; nothing is removed yet.
    at.button(key="wfb_del_0").click().run()
    assert not at.exception
    assert len(at.session_state["wfb_rows"]) == 2
    assert len(at.button) > 0  # confirm/cancel buttons rendered
    # Cancel keeps both steps (usability after a scare, not a failure).
    at.button(key="wfb_del_no_0").click().run()
    assert len(at.session_state["wfb_rows"]) == 2
    # Confirm path removes exactly one step.
    at.button(key="wfb_del_0").click().run()
    at.button(key="wfb_del_yes_0").click().run()
    assert not at.exception
    assert len(at.session_state["wfb_rows"]) == 1
    assert at.session_state["wfb_rows"][0]["action"] == "verify_text"


def test_save_and_reopen_preserves_identity(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    at = _make_at(monkeypatch, tmp_path)
    at.session_state["wfb_rows"] = [dict(r) for r in SAFE_ROWS]
    at.text_input(key="wfb_name").set_value("UI builder test").run()
    at.button(key="wfb_save").click().run()
    assert not at.exception
    assert len(at.success) > 0
    saved_id = at.session_state["wfb_meta"]["workflow_id"]
    saved_created = at.session_state["wfb_meta"]["created_at"]
    assert saved_id

    data_dir = Path(os.environ["LTA_DATA_DIR"])
    stored = Database(data_dir / "automation.db").get_workflow(saved_id)
    assert stored is not None
    assert stored.name == "UI builder test"

    # Fresh page load, then open the saved workflow and edit it.
    at2 = _make_at(monkeypatch, tmp_path)
    at2.selectbox(key="wfb_open").set_value("UI builder test").run()
    assert at2.session_state["wfb_meta"]["workflow_id"] == saved_id
    assert at2.session_state["wfb_meta"]["created_at"] == stored.created_at
    # Editing + saving must not create a duplicate workflow.
    at2.text_input(key="wfb_name").set_value("UI builder test v2").run()
    at2.button(key="wfb_save").click().run()
    assert not at2.exception
    db = Database(data_dir / "automation.db")
    assert len(db.list_workflows()) == 1
    assert db.get_workflow(saved_id).created_at == saved_created


def test_run_button_disabled_until_approval(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    at = _make_at(monkeypatch, tmp_path)
    at.session_state["wfb_rows"] = [dict(r) for r in SAFE_ROWS]
    at.run()
    assert not at.exception
    assert at.checkbox(key="wfb_approve").value is False
    assert at.button(key="wfb_run").disabled is True
    at.checkbox(key="wfb_approve").set_value(True).run()
    assert at.button(key="wfb_run").disabled is False


def test_desktop_workflow_shows_warning_and_needs_approval(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    at = _make_at(monkeypatch, tmp_path)
    at.session_state["wfb_rows"] = [
        {"action": "desktop_wait", "value": "2",
         "description": "Pause briefly", "timeout": 30,
         "retry_count": 0, "expected_result": "",
         "requires_manual": False, "sensitive": False},
    ]
    at.run()
    assert not at.exception
    assert len(at.warning) > 0  # desktop warning in execute block
    assert at.button(key="wfb_run").disabled is True
    at.checkbox(key="wfb_approve").set_value(True).run()
    assert at.button(key="wfb_run").disabled is False
    # The draft genuinely contains desktop steps (runner gate applies).
    wf: Workflow = B.workflow_from_rows(
        list(at.session_state["wfb_rows"]),
        workflow_id="wf_x", name="x")
    assert wf.desktop_steps

