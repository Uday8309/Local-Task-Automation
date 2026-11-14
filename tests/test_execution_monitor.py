"""Execution Monitor identity and navigation regressions (isolated UI tests)."""

from __future__ import annotations

from pathlib import Path

import pytest

pytest.importorskip("streamlit.testing.v1")

from streamlit.testing.v1 import AppTest

from automation.database import Database
from automation.models import Step, StepResult, Workflow, now_iso
from automation.settings_store import Settings

ROOT = Path(__file__).resolve().parent.parent

MONITOR_SCRIPT = (
    "from ui.execution_monitor import render\n"
    "from automation.database import Database\n"
    "from automation.settings_store import get_data_dir, load_settings\n"
    "render(Database(get_data_dir() / 'automation.db'), load_settings())\n"
)

NAV_SCRIPT = (
    "import streamlit as st\n"
    "from ui import automation_library, dashboard, execution_monitor\n"
    "from automation.database import Database\n"
    "from automation.settings_store import get_data_dir, load_settings\n"
    "db = Database(get_data_dir() / 'automation.db')\n"
    "settings = load_settings()\n"
    "if 'page' not in st.session_state: st.session_state.page = 'Automation Library'\n"
    "if 'nav_request' in st.session_state: st.session_state.page = st.session_state.pop('nav_request')\n"
    "if st.session_state.page == 'Dashboard': dashboard.render(db, settings)\n"
    "elif st.session_state.page == 'Automation Library': automation_library.render(db, settings)\n"
    "else: execution_monitor.render(db, settings)\n"
)

BUILDER_SCRIPT = (
    "from ui.workflow_builder import render\n"
    "from automation.database import Database\n"
    "from automation.settings_store import get_data_dir, load_settings\n"
    "render(Database(get_data_dir() / 'automation.db'), load_settings())\n"
)


def _workflow(workflow_id: str, name: str, description: str) -> Workflow:
    return Workflow(
        workflow_id=workflow_id,
        name=name,
        description=description,
        steps=[Step(
            step_id=f"step_{workflow_id}",
            action="open_url",
            url="https://example.com",
            description=description,
            retry_count=0,
        )],
    )


def _isolated_db(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Database:
    data_dir = (tmp_path / "monitor-data").resolve()
    data_dir.mkdir(parents=True)
    monkeypatch.setenv("LTA_DATA_DIR", str(data_dir))
    monkeypatch.chdir(ROOT)
    return Database(data_dir / "automation.db")


def _execution(db: Database, wf: Workflow, execution_id: str) -> None:
    db.create_execution(execution_id, wf.workflow_id, wf.name, len(wf.steps))
    db.update_execution(
        execution_id, "success", finished_at=now_iso(), summary="1/1 steps succeeded"
    )
    db.record_step_result(
        execution_id,
        StepResult(
            step_id=wf.steps[0].step_id,
            action=wf.steps[0].action,
            description=wf.steps[0].description,
            status="success",
        ),
    )


class FakeRunner:
    def __init__(self, snapshot=None, running: bool = False) -> None:
        self.snapshot_value = snapshot
        self.running = running
        self.start_calls: list[str] = []

    def snapshot(self):
        return self.snapshot_value

    def is_running(self) -> bool:
        return self.running

    def start(self, workflow, settings, db):
        self.start_calls.append(workflow.workflow_id)
        execution_id = f"exec_fake_{len(self.start_calls)}"
        db.create_execution(
            execution_id, workflow.workflow_id, workflow.name, len(workflow.steps)
        )
        db.update_execution(
            execution_id, "success", finished_at=now_iso(), summary="fake run"
        )
        self.snapshot_value = None
        return execution_id

    def stop(self):
        self.running = False

    def approve_sensitive(self, execution_id, approval_request_id, decision):
        return True


def _old_snapshot(wf: Workflow, execution_id: str) -> dict:
    return {
        "execution_id": execution_id,
        "workflow_id": wf.workflow_id,
        "workflow_name": wf.name,
        "status": "success",
        "started_at": now_iso(),
        "finished_at": now_iso(),
        "current_step_index": 0,
        "steps": [{
            "action": wf.steps[0].action,
            "description": wf.steps[0].description,
            "status": "success",
            "error": "",
            "screenshot_path": "",
        }],
        "error": "",
        "log_lines": [],
    }


def _text(at: AppTest) -> str:
    return "\n".join(
        [str(item.value) for item in at.title]
        + [str(item.value) for item in at.subheader]
        + [str(item.value) for item in at.markdown]
        + [str(item.value) for item in at.caption]
    )


def _table_text(at: AppTest) -> str:
    return "\n".join(str(table.value) for table in at.dataframe)


def test_library_request_beats_old_completed_snapshot(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    from ui import execution_monitor

    db = _isolated_db(monkeypatch, tmp_path)
    workflow_a = _workflow("wf_a", "Workflow A", "A-only action")
    workflow_b = _workflow("wf_b", "Workflow B", "B-only action")
    db.save_workflow(workflow_a)
    db.save_workflow(workflow_b)
    _execution(db, workflow_a, "exec_a")
    runner = FakeRunner(_old_snapshot(workflow_a, "exec_a"))
    monkeypatch.setattr(execution_monitor, "RUNNER_SERVICE", runner)

    at = AppTest.from_string(NAV_SCRIPT, default_timeout=30).run()
    assert not at.exception, at.exception
    at.button(key=f"run_{workflow_b.workflow_id}").click().run()

    assert not at.exception, at.exception
    text = _text(at)
    assert "Workflow B" in text
    assert "B-only action" in text
    assert "Workflow A" not in text
    assert runner.start_calls == []  # Navigation selects; it never auto-runs.
    assert at.session_state.get("execution_monitor_workflow_id") == workflow_b.workflow_id
    assert "run_workflow_id" not in at.session_state


def test_dashboard_view_opens_exact_execution_and_history_can_revisit(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    from ui import execution_monitor

    db = _isolated_db(monkeypatch, tmp_path)
    workflow_a = _workflow("wf_a", "Workflow A", "A-only action")
    workflow_b = _workflow("wf_b", "Workflow B", "B-only action")
    db.save_workflow(workflow_a)
    db.save_workflow(workflow_b)
    _execution(db, workflow_a, "exec_a")
    _execution(db, workflow_b, "exec_b")
    runner = FakeRunner(_old_snapshot(workflow_a, "exec_a"))
    monkeypatch.setattr(execution_monitor, "RUNNER_SERVICE", runner)
    at = AppTest.from_string(NAV_SCRIPT, default_timeout=30)
    at.session_state["page"] = "Dashboard"
    at.run()

    at.button(key="view_exec_b").click().run()
    assert not at.exception, at.exception
    assert at.session_state.get("selected_execution") == "exec_b"
    assert "Workflow B" in _text(at)
    assert "B-only action" in _table_text(at)
    assert "Workflow A" not in _text(at)

    history = next(
        box for box in at.selectbox
        if box.key == "execution_history_selection"
    )
    history.set_value("exec_a").run()
    assert not at.exception, at.exception
    assert at.session_state.get("selected_execution") == "exec_a"
    assert "Workflow A" in _text(at)
    assert "A-only action" in _table_text(at)


def test_history_pagination_can_reach_older_execution(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    from ui import execution_monitor

    db = _isolated_db(monkeypatch, tmp_path)
    wf = _workflow("wf_many_runs", "Many runs", "Historical action")
    db.save_workflow(wf)
    for index in range(51):
        db.create_execution(
            f"exec_page_{index:03d}", wf.workflow_id, wf.name, len(wf.steps)
        )
        db.update_execution(
            f"exec_page_{index:03d}", "success", finished_at=now_iso(),
            summary="synthetic history",
        )
    monkeypatch.setattr(execution_monitor, "RUNNER_SERVICE", FakeRunner())

    at = AppTest.from_string(MONITOR_SCRIPT, default_timeout=30).run()
    assert not at.exception, at.exception
    at.button(key="execution_history_next").click().run()
    assert not at.exception, at.exception
    assert at.session_state.get("execution_history_offset") == 50

    selector = next(
        box for box in at.selectbox
        if box.key == "execution_history_selection"
    )
    selector.set_value("exec_page_000").run()
    assert not at.exception, at.exception
    assert at.session_state.get("selected_execution") == "exec_page_000"
    assert "Execution ID: `exec_page_000`" in _text(at)


def test_unavailable_execution_is_not_replaced_by_an_unrelated_record(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    from ui import execution_monitor

    db = _isolated_db(monkeypatch, tmp_path)
    wf = _workflow("wf_available", "Available workflow", "Available action")
    db.save_workflow(wf)
    _execution(db, wf, "exec_available")
    monkeypatch.setattr(execution_monitor, "RUNNER_SERVICE", FakeRunner())

    at = AppTest.from_string(MONITOR_SCRIPT, default_timeout=30)
    at.session_state["view_execution_id"] = "exec_missing"
    at.run()

    assert not at.exception, at.exception
    assert at.session_state.get("selected_execution") is None
    assert any("no longer available" in str(item.value).lower() for item in at.warning)
    assert "Execution ID: `exec_available`" not in _text(at)


def test_duplicate_workflow_names_remain_independently_selectable(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    from ui import execution_monitor

    db = _isolated_db(monkeypatch, tmp_path)
    first = _workflow("wf_same_1", "Same name", "First workflow action")
    second = _workflow("wf_same_2", "Same name", "Second workflow action")
    db.save_workflow(first)
    db.save_workflow(second)
    runner = FakeRunner()
    monkeypatch.setattr(execution_monitor, "RUNNER_SERVICE", runner)

    at = AppTest.from_string(MONITOR_SCRIPT, default_timeout=30).run()
    assert not at.exception, at.exception
    selector = next(
        box for box in at.selectbox
        if box.key == "execution_monitor_workflow_id"
    )
    assert len(selector.options) == 2
    assert selector.options[0] != selector.options[1]
    selector.set_value(second.workflow_id).run()

    assert not at.exception, at.exception
    assert at.session_state.get("execution_monitor_workflow_id") == second.workflow_id
    assert "Second workflow action" in _text(at)
    assert "First workflow action" not in _text(at)


def test_active_snapshot_is_shown_only_for_matching_execution(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    from ui import execution_monitor

    db = _isolated_db(monkeypatch, tmp_path)
    workflow_a = _workflow("wf_a", "Workflow A", "A-only action")
    workflow_b = _workflow("wf_b", "Workflow B", "B-only action")
    db.save_workflow(workflow_a)
    db.save_workflow(workflow_b)
    _execution(db, workflow_a, "exec_a")
    _execution(db, workflow_b, "exec_b")
    runner = FakeRunner(_old_snapshot(workflow_a, "exec_a"), running=True)
    monkeypatch.setattr(execution_monitor, "RUNNER_SERVICE", runner)

    at = AppTest.from_string(MONITOR_SCRIPT, default_timeout=30)
    at.session_state["selected_execution"] = "exec_b"
    at.run()
    assert not at.exception, at.exception
    assert "Execution ID: `exec_b`" in _text(at)
    assert "B-only action" in _table_text(at)
    assert "Step-by-step progress" not in _text(at)
    assert any("active execution" in str(x.value).lower() for x in at.info)
    at.checkbox(key="run_approval").set_value(True).run()
    start_button = next(
        button for button in at.button if "Start execution" in button.label
    )
    assert start_button.disabled is True
    assert runner.start_calls == []


def test_matching_active_execution_uses_live_snapshot(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    from ui import execution_monitor

    db = _isolated_db(monkeypatch, tmp_path)
    wf = _workflow("wf_live", "Live workflow", "Live step")
    db.save_workflow(wf)
    _execution(db, wf, "exec_live")
    runner = FakeRunner(_old_snapshot(wf, "exec_live"), running=True)
    monkeypatch.setattr(execution_monitor, "RUNNER_SERVICE", runner)

    at = AppTest.from_string(MONITOR_SCRIPT, default_timeout=30)
    at.session_state["selected_execution"] = "exec_live"
    at.run()

    assert not at.exception, at.exception
    assert "Live workflow" in _text(at)
    assert "Step-by-step progress" in _text(at)
    assert "Live step" in _text(at)


def test_workflow_rerender_does_not_start_duplicate_execution(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    from ui import execution_monitor

    db = _isolated_db(monkeypatch, tmp_path)
    workflow = _workflow("wf_run_once", "Run once", "Single run action")
    db.save_workflow(workflow)
    runner = FakeRunner()
    monkeypatch.setattr(execution_monitor, "RUNNER_SERVICE", runner)
    at = AppTest.from_string(MONITOR_SCRIPT, default_timeout=30).run()
    assert not at.exception, at.exception

    at.checkbox(key="run_approval").set_value(True).run()
    start_button = next(
        button for button in at.button if "Start execution" in button.label
    )
    start_button.click().run()
    assert not at.exception, at.exception
    assert runner.start_calls == [workflow.workflow_id]

    at.run()
    assert not at.exception, at.exception
    assert runner.start_calls == [workflow.workflow_id]


def test_workflow_builder_uses_id_for_duplicate_name_editing(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    db = _isolated_db(monkeypatch, tmp_path)
    first = _workflow("wf_builder_1", "Same builder name", "First builder action")
    second = _workflow("wf_builder_2", "Same builder name", "Second builder action")
    db.save_workflow(first)
    db.save_workflow(second)

    at = AppTest.from_string(BUILDER_SCRIPT, default_timeout=30).run()
    assert not at.exception, at.exception
    selector = next(box for box in at.selectbox if box.key == "wfb_open")
    selector.set_value(second.workflow_id).run()

    assert not at.exception, at.exception
    assert at.session_state["wfb_meta"]["workflow_id"] == second.workflow_id
    assert "Second builder action" in _text(at)
