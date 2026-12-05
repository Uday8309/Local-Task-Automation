import pytest

pytest.importorskip("streamlit.testing.v1")

from pathlib import Path

from streamlit.testing.v1 import AppTest

from automation.database import Database
from automation.models import Step, StepResult, Workflow

ROOT = Path(__file__).resolve().parent.parent

# Mirror app.py navigation: the library sets nav_request on edit, and the
# next run renders the editor. The test script must do the same routing or
# it will keep showing the library after the edit click.
SCRIPT = (
    "import streamlit as st\n"
    "from ui import automation_editor, automation_library\n"
    "from automation.database import Database\n"
    "from automation.settings_store import get_data_dir, load_settings\n"
    "settings = load_settings()\n"
    "db = Database(get_data_dir() / 'automation.db')\n"
    "if 'page' not in st.session_state:\n"
    "    st.session_state.page = 'Automation Library'\n"
    "if 'nav_request' in st.session_state:\n"
    "    st.session_state.page = st.session_state.pop('nav_request')\n"
    "page = st.session_state.page\n"
    "if page == 'Create Automation':\n"
    "    automation_editor.render(db, settings)\n"
    "else:\n"
    "    automation_library.render(db, settings)\n"
)


def _wf(workflow_id: str = "wf_edit_test", name: str = "Edit me",
        description: str = "desc", expected_outcome: str = "done",
        steps: list[Step] | None = None) -> Workflow:
    return Workflow(
        workflow_id=workflow_id,
        name=name,
        description=description,
        version=1,
        steps=steps or [
            Step(step_id="step_1", action="open_url", url="https://example.com",
                 description="Open example", timeout=30, retry_count=2,
                 expected_result="", requires_manual=False, sensitive=False),
        ],
        timeout=600,
        expected_outcome=expected_outcome,
        created_at="2026-10-11T03:00:00+00:00",
        updated_at="2026-10-11T03:00:00+00:00",
    )


def _make_at(monkeypatch: pytest.MonkeyPatch, tmp_path: Path, wf: Workflow,
             script: str = SCRIPT) -> AppTest:
    data_dir = tmp_path / "lta_edit_test"
    data_dir.mkdir(parents=True, exist_ok=True)
    Database(data_dir / "automation.db").save_workflow(wf)
    monkeypatch.setenv("LTA_DATA_DIR", str(data_dir))
    monkeypatch.chdir(ROOT)
    at = AppTest.from_string(script, default_timeout=30)
    at.run()
    assert not at.exception, f"page raised on library: {at.exception!r}"
    return at


def test_edit_existing_workflow_loads_saved_values(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Editing an existing workflow loads its saved values into the form."""
    wf = _wf()
    at = _make_at(monkeypatch, tmp_path, wf)

    at.button(key=f"edit_{wf.workflow_id}").click().run()
    assert not at.exception, f"page raised after edit click: {at.exception!r}"

    titles = [t.value for t in at.title]
    assert any("Edit automation" in t for t in titles), (
        f"expected an edit title, got {titles}"
    )

    names = [t.value for t in at.text_input]
    assert any(n == wf.name for n in names), f"name not loaded: {names}"
    descriptions = [t.value for t in at.text_area]
    assert any(d == wf.description for d in descriptions), (
        f"description not loaded: {descriptions}"
    )


def test_edit_workflow_with_expected_outcome_loads_it(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Editing a workflow with an expected outcome loads that outcome."""
    wf = _wf(expected_outcome="Page shows the confirmation banner")
    at = _make_at(monkeypatch, tmp_path, wf)

    at.button(key=f"edit_{wf.workflow_id}").click().run()
    assert not at.exception, f"page raised after edit click: {at.exception!r}"

    titles = [t.value for t in at.title]
    assert any("Edit automation" in t for t in titles), (
        f"expected edit title, got {titles}"
    )
    outcomes = [t.value for t in at.text_input]
    assert any(wf.expected_outcome in (o or "") for o in outcomes), (
        f"expected outcome not loaded: {outcomes}"
    )


def test_editor_rejects_save_of_unflagged_risky_edit(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    wf = _wf()
    at = _make_at(monkeypatch, tmp_path, wf)
    at.button(key=f"edit_{wf.workflow_id}").click().run()

    at.selectbox(key=f"act_{wf.workflow_id}_0").set_value("click").run()
    at.text_input(key=f"tgt_{wf.workflow_id}_0").set_value(
        "role=button[name=Continue]"
    ).run()
    at.checkbox(key=f"sens_{wf.workflow_id}_0").set_value(False).run()

    save_button = next(button for button in at.button
                       if button.label == "💾 Save workflow")
    assert save_button.disabled
    assert any("mark this step sensitive" in str(message.value)
               for message in at.caption)
    stored = Database(
        tmp_path / "lta_edit_test" / "automation.db"
    ).get_workflow(wf.workflow_id)
    assert stored is not None
    assert stored.steps[0].action == "open_url"


def test_execution_monitor_open_in_editor_routes_to_edit(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Execution Monitor's 'Open in editor' must land in edit mode, not a blank create form."""
    script = (
        "import streamlit as st\n"
        "from ui import automation_editor, execution_monitor\n"
        "from automation.database import Database\n"
        "from automation.settings_store import get_data_dir, load_settings\n"
        "settings = load_settings()\n"
        "db = Database(get_data_dir() / 'automation.db')\n"
        "if 'page' not in st.session_state:\n"
        "    st.session_state.page = 'Execution Monitor'\n"
        "if 'nav_request' in st.session_state:\n"
        "    st.session_state.page = st.session_state.pop('nav_request')\n"
        "page = st.session_state.page\n"
        "if page == 'Create Automation':\n"
        "    automation_editor.render(db, settings)\n"
        "else:\n"
        "    execution_monitor.render(db, settings)\n"
    )
    invalid = _wf(workflow_id="wf_edit_invalid")
    invalid.steps[0].action = "click"
    invalid.steps[0].target = ""
    invalid.steps[0].requires_manual = True

    data_dir = tmp_path / "lta_edit_test"
    data_dir.mkdir(parents=True, exist_ok=True)
    db = Database(data_dir / "automation.db")
    with db._connect() as conn:
        conn.execute(
            "INSERT INTO workflows (workflow_id, name, description, version, "
            "yaml_content, created_at, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?)",
            (
                invalid.workflow_id,
                invalid.name,
                invalid.description,
                invalid.version,
                invalid.to_yaml(),
                invalid.created_at,
                invalid.updated_at,
            ),
        )
    monkeypatch.setenv("LTA_DATA_DIR", str(data_dir))
    monkeypatch.chdir(ROOT)
    at = AppTest.from_string(script, default_timeout=30)
    at.run()
    assert not at.exception, f"page raised on library: {at.exception!r}"

    at.button(key="open_in_editor").click().run()
    assert not at.exception, f"page raised after Open in editor: {at.exception!r}"
    assert at.session_state.get("editing_workflow_id") == "wf_edit_invalid", (
        f"edit target lost: {at.session_state.get('editing_workflow_id')!r}"
    )
    titles = [t.value for t in at.title]
    assert any("Edit automation" in t for t in titles), (
        f"expected an edit title, got {titles}"
    )
    names = [t.value for t in at.text_input]
    assert any(n == "Edit me" for n in names), f"name not loaded: {names}"


def test_actual_app_routes_create_and_edit_as_distinct_modes(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """The real navigation loads edit mode and clears it when leaving."""
    import builtins
    import sys
    import threading
    import time
    import traceback
    from datetime import datetime, timezone

    diagnostic_log = tmp_path / "apptest-startup-diagnostic.log"
    diagnostic_lock = threading.Lock()
    runner_lock = threading.Lock()
    runner_observation = {}
    previous_thread_profile = threading.getprofile()
    previous_runner_stack = None

    def record(message: str) -> None:
        thread = threading.current_thread()
        line = (
            f"{datetime.now(timezone.utc).isoformat()} "
            f"thread={thread.name!r}:{thread.ident} {message}\n"
        )
        with diagnostic_lock:
            with diagnostic_log.open("a", encoding="utf-8") as output:
                output.write(line)
                output.flush()

    def capture_threads(label: str) -> None:
        nonlocal previous_runner_stack
        frames = sys._current_frames()
        thread_lines = [f"=== {label} ===\n"]
        runner_thread_seen = False
        runner_frame = None
        for thread in threading.enumerate():
            frame = frames.get(thread.ident) if thread.ident is not None else None
            thread_lines.append(
                f"--- thread name={thread.name!r} ident={thread.ident} "
                f"native_id={thread.native_id} alive={thread.is_alive()} ---\n"
            )
            target = getattr(thread, "_target", None)
            runner = getattr(target, "__self__", None)
            if thread.name == "ScriptRunner.scriptThread":
                runner_thread_seen = True
                runner_frame = frame
                thread_lines.append(
                    f"runner_id={id(runner) if runner is not None else None} "
                    f"runner_type={type(runner).__name__ if runner is not None else None}\n"
                )
                events = getattr(runner, "events", ())
                event_data = getattr(runner, "event_data", ())
                thread_lines.append(f"runner_events={[str(event) for event in events]!r}\n")
                for event, data in zip(events, event_data):
                    details = {
                        key: repr(data[key])
                        for key in ("exception", "uncaught_exception")
                        if key in data
                    }
                    if details:
                        thread_lines.append(
                            f"runner_event_detail event={event!s} {details!r}\n"
                        )
            if frame is not None:
                thread_lines.extend(traceback.format_stack(frame))
        with runner_lock:
            observed_runner = dict(runner_observation)
        if observed_runner:
            runner = observed_runner["runner"]
            runner_thread = observed_runner["thread"]
            events = tuple(getattr(runner, "events", ()))
            event_data = tuple(getattr(runner, "event_data", ()))
            alive = runner_thread.is_alive()
            thread_lines.append(
                f"captured_runner_id={id(runner)} "
                f"thread_name={runner_thread.name!r} "
                f"thread_ident={runner_thread.ident} "
                f"thread_alive={alive} "
                f"thread_seen_in_enumerate={runner_thread_seen} "
                f"script_stopped={runner.script_stopped()}\n"
            )
            thread_lines.append(
                f"captured_runner_events={[str(event) for event in events]!r}\n"
            )
            for event, data in zip(events, event_data):
                details = {
                    key: repr(data[key])
                    for key in ("exception", "uncaught_exception")
                    if key in data
                }
                if details:
                    thread_lines.append(
                        f"captured_runner_event_detail event={event!s} {details!r}\n"
                    )
            if alive and runner_frame is not None:
                stack_signature = tuple(
                    (frame.f_code.co_filename, frame.f_code.co_name, frame.f_lineno)
                    for frame, _ in traceback.walk_stack(runner_frame)
                )
                if previous_runner_stack is None:
                    state = "alive; first stack sample"
                elif stack_signature == previous_runner_stack:
                    state = "alive; stack unchanged since previous sample"
                else:
                    state = "alive; stack changed since previous sample"
                previous_runner_stack = stack_signature
                thread_lines.append(f"runner_observation={state}\n")
            elif alive:
                thread_lines.append("runner_observation=alive; stack not available\n")
            else:
                thread_lines.append("runner_observation=thread terminated\n")
        else:
            thread_lines.append(
                "ScriptRunner thread reference not captured by profile hook.\n"
            )
        with diagnostic_lock:
            with diagnostic_log.open("a", encoding="utf-8") as output:
                output.writelines(thread_lines)
                output.flush()

    record(f"diagnostic log: {diagnostic_log}")
    record("before app import")
    import app
    record("after app import")

    wf = _wf()
    _make_at(monkeypatch, tmp_path, wf)
    other = _wf(
        workflow_id="wf_edit_second",
        name="Other workflow",
        expected_outcome="Second workflow outcome",
    )
    test_db = Database(tmp_path / "lta_edit_test" / "automation.db")
    test_db.save_workflow(other)
    execution_id = "exec_edit_flow"
    test_db.create_execution(execution_id, wf.workflow_id, wf.name, len(wf.steps))
    test_db.record_step_result(
        execution_id,
        StepResult(
            step_id=wf.steps[0].step_id,
            action=wf.steps[0].action,
            description=wf.steps[0].description,
            status="success",
        ),
    )
    monkeypatch.setattr(app, "start_thread_stack_diagnostics", lambda data_dir: None)
    scheduler_mock = lambda db, settings: object()
    monkeypatch.setattr(
        app.SCHEDULES_SERVICE, "ensure_started", scheduler_mock
    )
    app.get_database.clear()
    app._start_scheduler_once.clear()

    original_get_data_dir = app.get_data_dir

    def traced_get_data_dir():
        record("before data directory resolution")
        try:
            result = original_get_data_dir()
        except BaseException as exc:
            record(f"data directory resolution raised {type(exc).__name__}: {exc!r}")
            raise
        record(f"after data directory resolution: {result}")
        return result

    monkeypatch.setattr(app, "get_data_dir", traced_get_data_dir)

    original_database_init = Database.__init__

    def traced_database_init(self, *args, **kwargs):
        record(f"before database initialization: path={args[0] if args else kwargs.get('db_path')}")
        try:
            result = original_database_init(self, *args, **kwargs)
        except BaseException as exc:
            record(f"database initialization raised {type(exc).__name__}: {exc!r}")
            raise
        record("after database initialization")
        return result

    monkeypatch.setattr(Database, "__init__", traced_database_init)

    original_recovery = Database.recover_stale_manual_executions

    def traced_recovery(self, *args, **kwargs):
        record("before stale execution recovery")
        try:
            result = original_recovery(self, *args, **kwargs)
        except BaseException as exc:
            record(f"stale execution recovery raised {type(exc).__name__}: {exc!r}")
            raise
        record(f"after stale execution recovery: recovered={result}")
        return result

    monkeypatch.setattr(Database, "recover_stale_manual_executions", traced_recovery)

    original_load_settings = app.load_settings

    def traced_load_settings():
        record("before settings loading")
        try:
            result = original_load_settings()
        except BaseException as exc:
            record(f"settings loading raised {type(exc).__name__}: {exc!r}")
            raise
        record("after settings loading")
        return result

    monkeypatch.setattr(app, "load_settings", traced_load_settings)

    def traced_scheduler_guard(db, settings):
        record("before mocked scheduler guard")
        result = scheduler_mock(db, settings)
        record("after mocked scheduler guard")
        return result

    monkeypatch.setattr(
        app.SCHEDULES_SERVICE, "ensure_started", traced_scheduler_guard
    )

    original_dashboard_render = app.dashboard.render

    def traced_dashboard_render(db, settings):
        record("before dashboard rendering")
        try:
            result = original_dashboard_render(db, settings)
        except BaseException as exc:
            record(f"dashboard rendering raised {type(exc).__name__}: {exc!r}")
            raise
        record("after dashboard rendering")
        return result

    monkeypatch.setattr(app.dashboard, "render", traced_dashboard_render)

    marker_name = "_lta_apptest_startup_diagnostic_marker"
    previous_marker = getattr(builtins, marker_name, None)
    had_previous_marker = hasattr(builtins, marker_name)
    setattr(builtins, marker_name, record)
    stop_observer = threading.Event()

    def observe_runner() -> None:
        while not stop_observer.is_set():
            capture_threads("periodic thread snapshot")
            stop_observer.wait(0.05)

    def capture_runner_profile(frame, event, _arg) -> None:
        if (
            event != "call"
            or frame.f_code.co_name != "_run_script_thread"
            or "streamlit" not in frame.f_code.co_filename.lower()
        ):
            return
        sys.setprofile(previous_thread_profile)
        runner = frame.f_locals.get("self")
        thread = threading.current_thread()
        if runner is not None:
            with runner_lock:
                runner_observation["runner"] = runner
                runner_observation["thread"] = thread
            record(
                f"captured Streamlit script runner id={id(runner)} "
                f"thread={thread.name!r}:{thread.ident}"
            )

    observer = threading.Thread(
        target=observe_runner,
        name="lta-apptest-diagnostic-observer",
        daemon=True,
    )

    try:
        threading.setprofile(capture_runner_profile)
        observer.start()
        record("before initial real-app AppTest run")
        print(f"AppTest startup diagnostic log: {diagnostic_log}", flush=True)
        app_script = (
            "import builtins\n"
            f"builtins.{marker_name}('before AppTest script app import')\n"
            "import app\n"
            f"builtins.{marker_name}('after AppTest script app import')\n"
            "app.main()\n"
        )
        try:
            at = AppTest.from_string(app_script, default_timeout=30).run()
        except KeyboardInterrupt:
            record("KeyboardInterrupt caught around initial AppTest run")
            record(traceback.format_exc())
            capture_threads("KeyboardInterrupt thread snapshot")
            raise
        finally:
            threading.setprofile(previous_thread_profile)
            record("initial AppTest run returned or raised")
            stop_observer.set()
            observer.join(timeout=2)
            record(f"diagnostic observer stopped={not observer.is_alive()}")
            capture_threads("final thread snapshot")
            if had_previous_marker:
                setattr(builtins, marker_name, previous_marker)
            else:
                delattr(builtins, marker_name)
            print(
                f"AppTest startup diagnostic log: {diagnostic_log}\n"
                f"{diagnostic_log.read_text(encoding='utf-8')}",
                flush=True,
            )
        assert not at.exception, f"app raised on dashboard: {at.exception!r}"

        at.radio(key="page").set_value("Create Automation").run()
        assert not at.exception, f"app raised in create mode: {at.exception!r}"
        assert [title.value for title in at.title][-1] == "➕ Create automation"
        assert at.session_state.get("editing_workflow_id") is None
        assert next(x.value for x in at.text_input if x.label == "Automation name") == ""

        at.radio(key="page").set_value("Automation Library").run()
        at.button(key=f"edit_{wf.workflow_id}").click().run()
        assert not at.exception, f"app raised after library Edit: {at.exception!r}"
        assert at.session_state.get("editing_workflow_id") == wf.workflow_id
        result = at.session_state.get("parse_result")
        assert result.workflow.workflow_id == wf.workflow_id
        assert [title.value for title in at.title][-1] == f"✏️ Edit automation: {wf.name}"
        assert any(x.value == wf.name for x in at.text_input if x.label == "Automation name")
        assert any(
            x.value == wf.expected_outcome
            for x in at.text_input if x.label == "Expected outcome (optional)"
        )
        assert any(
            x.value == "https://example.com"
            for x in at.text_input if x.label == "URL (open_url / verify_url)"
        )
        assert any(
            x.value == wf.description
            for x in at.text_area if x.label == "Description"
        )
        assert any(
            x.value == wf.steps[0].description
            for x in at.text_input if x.label == "Description"
        )

        original_ids = {workflow.workflow_id for workflow in test_db.list_workflows()}
        original_execution = test_db.get_execution(execution_id)
        original_step_results = test_db.get_step_results(execution_id)
        save_button = next(button for button in at.button if button.label == "💾 Save workflow")
        save_button.click().run()
        assert not at.exception, f"app raised when saving the edited workflow: {at.exception!r}"
        saved_workflows = test_db.list_workflows()
        assert {workflow.workflow_id for workflow in saved_workflows} == original_ids
        assert sum(workflow.workflow_id == wf.workflow_id for workflow in saved_workflows) == 1
        saved = test_db.get_workflow(wf.workflow_id)
        assert saved is not None
        assert saved.workflow_id == wf.workflow_id
        assert saved.name == wf.name
        assert saved.description == wf.description
        assert saved.expected_outcome == wf.expected_outcome
        assert [step.to_dict() for step in saved.steps] == [
            step.to_dict() for step in wf.steps
        ]
        assert test_db.get_execution(execution_id) == original_execution
        assert test_db.get_step_results(execution_id) == original_step_results

        at.radio(key="page").set_value("Automation Library").run()
        at.button(key=f"edit_{other.workflow_id}").click().run()
        assert not at.exception, f"app raised after switching workflows: {at.exception!r}"
        assert at.session_state.get("editing_workflow_id") == other.workflow_id
        result = at.session_state.get("parse_result")
        assert result.workflow.workflow_id == other.workflow_id
        assert [title.value for title in at.title][-1] == (
            f"✏️ Edit automation: {other.name}"
        )
        assert any(
            x.value == other.expected_outcome
            for x in at.text_input if x.label == "Expected outcome (optional)"
        )

        at.radio(key="page").set_value("Dashboard").run()
        assert not at.exception, f"app raised when leaving the editor: {at.exception!r}"
        assert at.session_state.get("editing_workflow_id") is None

        at.radio(key="page").set_value("Create Automation").run()
        assert not at.exception, f"app raised on a fresh create visit: {at.exception!r}"
        assert [title.value for title in at.title][-1] == "➕ Create automation"
        assert next(x.value for x in at.text_input if x.label == "Automation name") == ""
        assert at.session_state.get("parse_result") is None
    finally:
        app._start_scheduler_once.clear()
        app.get_database.clear()
