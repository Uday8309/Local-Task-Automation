"""Tests for Windows desktop automation (Phase 4).

PyAutoGUI is always replaced by a fake: unit tests never move the real
mouse, never type into other applications and never perform destructive
operations.
"""

from __future__ import annotations

import threading
import time
from datetime import timedelta
from typing import List

import pytest

import automation.runner as runner_mod
from automation.database import Database
from automation.desktop_engine import (
    DENIED_COMBINATIONS,
    MAX_WAIT_SECONDS,
    DesktopEngine,
    DesktopEngineError,
    DesktopStopped,
    parse_coordinates,
    validate_key_combination,
)
from automation.models import Step, Workflow
from automation.runner import RunnerService, WorkflowRunner
from automation.logging_service import ExecutionLogger
from automation.settings_store import Settings
from automation.validator import (
    validate_desktop_step,
    validate_step,
    validate_workflow,
)


# ---------------------------------------------------------------------------
# Fake PyAutoGUI
# ---------------------------------------------------------------------------
class FakeImage:
    def __init__(self):
        self.saved_to = []

    def save(self, path):
        self.saved_to.append(path)
        with open(path, "wb") as fh:
            fh.write(b"fake-png")


class FakeGUI:
    """Minimal stand-in for the pyautogui surface the engine uses."""

    FAILSAFE = True  # engine must never disable this

    def __init__(self, width=1920, height=1080):
        self.calls: List[str] = []
        self._size = (width, height)

    def size(self):
        return self._size

    def moveTo(self, x, y, duration=0.0):
        self.calls.append(f"moveTo:{x},{y}")

    def click(self, x=0, y=0, button="left"):
        self.calls.append(f"click:{x},{y},{button}")

    def doubleClick(self, x=0, y=0):
        self.calls.append(f"doubleClick:{x},{y}")

    def write(self, text, interval=0.0):
        self.calls.append(f"write:{text}")

    def press(self, key):
        self.calls.append(f"press:{key}")

    def hotkey(self, *keys):
        self.calls.append("hotkey:" + "+".join(keys))

    def screenshot(self):
        self.calls.append("screenshot")
        return FakeImage()


def _engine(gui=None, stop=None, settings=None) -> DesktopEngine:
    engine = DesktopEngine(settings or Settings(), stop or threading.Event(),
                           execution_id="test", gui=gui or FakeGUI())
    engine.start()
    return engine


# ---------------------------------------------------------------------------
# Coordinate validation
# ---------------------------------------------------------------------------
def test_parse_coordinates_valid():
    assert parse_coordinates("100,200") == (100, 200)
    assert parse_coordinates(" 12 , 34 ") == (12, 34)


@pytest.mark.parametrize("bad", ["", "abc", "100", "100,200,300", "-5,10",
                                 "a,b", "10001,10", "10,99999"])
def test_parse_coordinates_invalid(bad):
    with pytest.raises(DesktopEngineError):
        parse_coordinates(bad)


# ---------------------------------------------------------------------------
# Keyboard allowlist
# ---------------------------------------------------------------------------
@pytest.mark.parametrize("combo", ["enter", "a", "ctrl+c", "shift+f10",
                                   "alt+tab", "ctrl+shift+s"])
def test_key_combination_allowed(combo):
    ok, reason = validate_key_combination(combo)
    assert ok, reason


@pytest.mark.parametrize("combo", [
    "", "win+d", "meta+a", "cmd+c",          # Win/Meta never allowed
    "ctrl+alt+delete", "alt+f4",             # denied system combos
    "ctrl+shift+esc", "alt+space",
    "hyper+a", "notakey", "ctrl+ctrl+c",
    "ctrl+a+b+c", "ctrl+", "+c", "ctrl+ c",
])
def test_key_combination_rejected(combo):
    ok, reason = validate_key_combination(combo)
    assert not ok
    assert reason


def test_denied_combinations_are_covered():
    for combo in DENIED_COMBINATIONS:
        ok, _ = validate_key_combination(combo)
        assert not ok


# ---------------------------------------------------------------------------
# Desktop step schema / parameter validation
# ---------------------------------------------------------------------------
def _step(action, **kw) -> Step:
    defaults = dict(step_id="s1", action=action, timeout=15, retry_count=0)
    defaults.update(kw)
    return Step(**defaults)


@pytest.mark.parametrize("step", [
    _step("desktop_move", target="100,200"),
    _step("desktop_click", target="10,10", sensitive=True),
    _step("desktop_click", target="10,10", value="right", sensitive=True),
    _step("desktop_double_click", target="5,5", sensitive=True),
    _step("desktop_type", value="hello world", sensitive=True),
    _step("desktop_press", value="ctrl+c", sensitive=True),
    _step("desktop_wait", value="2"),
    _step("desktop_screenshot", target="before"),
    _step("desktop_verify_window", target="Notepad"),
])
def test_valid_desktop_steps_pass(step):
    assert validate_desktop_step(step) == []
    assert validate_step(step) == []


def test_unknown_desktop_action_rejected():
    step = _step("desktop_hotkey", target="x")
    errors = validate_step(step)
    assert any("unknown action" in e for e in errors)


def test_coordinate_steps_require_xy_target():
    for action in ("desktop_move", "desktop_click", "desktop_double_click"):
        errors = validate_desktop_step(_step(action, target="click here"))
        assert errors


def test_click_button_must_be_left_or_right():
    errors = validate_desktop_step(
        _step("desktop_click", target="1,1", value="middle"))
    assert any("button" in e for e in errors)


def test_type_requires_value():
    errors = validate_desktop_step(_step("desktop_type", value=""))
    assert any("requires a text value" in e for e in errors)


def test_type_rejects_sensitive_text():
    errors = validate_desktop_step(
        _step("desktop_type", value="", description="type my password now"))
    assert any("sensitive" in e for e in errors)


def test_wait_must_be_bounded():
    assert validate_desktop_step(_step("desktop_wait", value="5")) == []
    errors = validate_desktop_step(_step("desktop_wait", value="999"))
    assert any(str(MAX_WAIT_SECONDS) in e for e in errors)


def test_wait_requires_positive_number():
    errors = validate_desktop_step(_step("desktop_wait", value="soon"))
    assert errors


def test_desktop_step_timeout_bounded():
    step = _step("desktop_move", target="1,1", timeout=500)
    errors = validate_desktop_step(step)
    assert any("timeout" in e for e in errors)


def test_desktop_input_actions_not_retryable():
    step = _step("desktop_click", target="1,1", retry_count=2)
    errors = validate_desktop_step(step)
    assert any("not retryable" in e for e in errors)


def test_desktop_steps_reject_url_field():
    step = _step("desktop_click", target="1,1", url="https://example.com")
    errors = validate_desktop_step(step)
    assert any("url" in e.lower() for e in errors)


def test_destructive_description_requires_sensitive_flag():
    step = _step("desktop_press", value="enter",
                  description="confirm and send the payment")
    errors = validate_desktop_step(step)
    assert any("sensitive" in e for e in errors)
    step.sensitive = True
    assert validate_desktop_step(step) == []


def test_verify_window_requires_fragment():
    errors = validate_desktop_step(_step("desktop_verify_window"))
    assert errors


# ---------------------------------------------------------------------------
# Engine behaviour (all with a fake GUI)
# ---------------------------------------------------------------------------
def test_engine_actions_call_gui_in_order(settings: Settings):
    gui = FakeGUI()
    engine = _engine(gui=gui, settings=settings)
    engine.move_to("100,200")
    engine.click("10,20")
    engine.double_click("5,6")
    engine.type_text("hello")
    engine.press("ctrl+c")
    engine.close()
    assert gui.calls == [
        "moveTo:100,200", "click:10,20,left", "doubleClick:5,6",
        "write:hello", "hotkey:ctrl+c",
    ]


def test_engine_rejects_out_of_screen_coordinates(settings: Settings):
    gui = FakeGUI(width=1920, height=1080)
    engine = _engine(gui=gui, settings=settings)
    with pytest.raises(DesktopEngineError, match="outside the current screen"):
        engine.move_to("2000,100")
    with pytest.raises(DesktopEngineError, match="outside the current screen"):
        engine.click("100,2000")
    assert gui.calls == []  # nothing was ever executed


def test_engine_never_disables_failsafe(settings: Settings):
    gui = FakeGUI()
    engine = _engine(gui=gui, settings=settings)
    engine.move_to("1,1")
    assert gui.FAILSAFE is True
    engine.close()


def test_engine_refuses_failsafe_disabled(settings: Settings):
    gui = FakeGUI()
    gui.FAILSAFE = False
    engine = DesktopEngine(settings, threading.Event(), gui=gui)
    with pytest.raises(DesktopEngineError, match="fail-safe"):
        engine.start()


def test_engine_stops_before_action_when_stop_event_set(settings: Settings):
    gui = FakeGUI()
    stop = threading.Event()
    engine = _engine(gui=gui, stop=stop, settings=settings)
    stop.set()
    with pytest.raises(DesktopStopped):
        engine.move_to("1,1")
    with pytest.raises(DesktopStopped):
        engine.click("1,1")
    with pytest.raises(DesktopStopped):
        engine.type_text("x")
    assert gui.calls == []


def test_engine_wait_is_interruptible(settings: Settings):
    stop = threading.Event()
    engine = _engine(stop=stop, settings=settings)
    started = threading.Event()

    def _stop_soon():
        started.set()
        time.sleep(0.05)
        stop.set()

    threading.Thread(target=_stop_soon, daemon=True).start()
    started.wait(1.0)
    t0 = time.monotonic()
    with pytest.raises(DesktopStopped):
        engine.wait(10.0)  # would take 10s if not interruptible
    assert time.monotonic() - t0 < 5.0


def test_engine_wait_bounds(settings: Settings):
    engine = _engine(settings=settings)
    engine.wait(0.01)  # short waits are fine
    with pytest.raises(DesktopEngineError, match="exceeds"):
        engine.wait(MAX_WAIT_SECONDS + 1)


def test_engine_press_revalidates_keys(settings: Settings):
    gui = FakeGUI()
    engine = _engine(gui=gui, settings=settings)
    with pytest.raises(DesktopEngineError):
        engine.press("win+r")
    assert gui.calls == []


def test_engine_screenshot_writes_file(settings: Settings, tmp_path):
    gui = FakeGUI()
    engine = _engine(gui=gui, settings=settings)
    path = engine.screenshot("my shot")
    assert path.endswith(".png")
    assert "desktop_my shot_" in path.replace("\\", "/")
    import os
    assert os.path.exists(path)
    engine.close()


def test_verify_window_without_pygetwindow_fails_safe(settings: Settings,
                                                      monkeypatch):
    import sys
    monkeypatch.setitem(sys.modules, "pygetwindow", None)  # force ImportError
    engine = _engine(settings=settings)
    with pytest.raises(DesktopEngineError, match="pygetwindow"):
        engine.verify_window("Notepad")


# ---------------------------------------------------------------------------
# Runner integration (desktop engine replaced by a fake)
# ---------------------------------------------------------------------------
class FakeDesktop:
    """Records desktop engine calls; mirrors the engine's surface."""

    instances: List["FakeDesktop"] = []

    def __init__(self, settings, stop_event, execution_id="exec"):
        self.settings = settings
        self.stop_event = stop_event
        self.execution_id = execution_id
        self.calls: List[str] = []
        FakeDesktop.instances.append(self)

    def start(self):
        pass

    def close(self):
        self.calls.append("close")

    def move_to(self, target, duration=0.25):
        self.calls.append(f"move_to:{target}")

    def click(self, target, button="left"):
        self.calls.append(f"click:{target}:{button}")

    def double_click(self, target):
        self.calls.append(f"double_click:{target}")

    def type_text(self, text):
        self.calls.append(f"type_text:{text}")

    def press(self, combination):
        self.calls.append(f"press:{combination}")

    def wait(self, seconds):
        self.calls.append(f"wait:{seconds}")
        if self.stop_event.is_set():
            raise DesktopStopped("stopped")

    def screenshot(self, name="desktop"):
        self.calls.append(f"screenshot:{name}")
        return str(self.settings.screenshots_dir / f"{name}.png")

    def verify_window(self, title):
        self.calls.append(f"verify_window:{title}")
        return True


@pytest.fixture(autouse=True)
def fake_desktop(monkeypatch):
    FakeDesktop.instances = []
    monkeypatch.setattr(runner_mod, "DesktopEngine", FakeDesktop)
    yield FakeDesktop


def _desktop_wf(*steps: Step, timeout: int = 120) -> Workflow:
    return Workflow(workflow_id="wf_d", name="Desktop test",
                    steps=list(steps), timeout=timeout)


def _run(workflow: Workflow, settings: Settings, db: Database):
    execution_id = "exec_desktop"
    state = runner_mod.RunState(execution_id, workflow)
    logger = ExecutionLogger(execution_id, settings.logs_dir,
                             save_to_file=False)
    db.create_execution(execution_id, workflow.workflow_id, workflow.name,
                        len(workflow.steps))
    r = WorkflowRunner(workflow, settings, db, state, logger)

    def approve_sensitive_steps():
        while True:
            snapshot = state.snapshot()
            if snapshot["status"] in ("success", "failed", "stopped", "rejected"):
                return
            if snapshot["status"] == "awaiting_approval":
                state.give_approval(
                    snapshot["execution_id"],
                    snapshot["approval_request_id"],
                    True,
                )
            time.sleep(0.01)

    approver = threading.Thread(target=approve_sensitive_steps, daemon=True)
    approver.start()
    status = r.run()
    approver.join(timeout=5)
    return status, state, r


def _dstep(action, **kw) -> Step:
    defaults = dict(step_id=f"s_{action}", action=action, timeout=15,
                    retry_count=0,
                    sensitive=action in (
                        "desktop_click",
                        "desktop_double_click",
                        "desktop_type",
                        "desktop_press",
                    ))
    defaults.update(kw)
    return Step(**defaults)


def test_runner_executes_desktop_actions_in_order(settings: Settings,
                                                  db: Database):
    wf = _desktop_wf(
        _dstep("desktop_move", target="100,200"),
        _dstep("desktop_click", target="100,200"),
        _dstep("desktop_type", value="hello"),
        _dstep("desktop_press", value="enter"),
        _dstep("desktop_wait", value="0.01"),
    )
    status, state, _ = _run(wf, settings, db)
    assert status == "success"
    calls = FakeDesktop.instances[0].calls
    assert calls[:5] == ["move_to:100,200", "click:100,200:left",
                         "type_text:hello", "press:enter", "wait:0.01"]
    assert "close" in calls
    record = db.get_execution("exec_desktop")
    assert record["status"] == "success"


def test_runner_reports_failure_without_retry(settings: Settings,
                                              db: Database):
    class FailingDesktop(FakeDesktop):
        def click(self, target, button="left"):
            raise DesktopEngineError("simulated failure")

    runner_mod.DesktopEngine = FailingDesktop
    wf = _desktop_wf(_dstep("desktop_click", target="1,1"))
    status, state, _ = _run(wf, settings, db)
    assert status == "failed"
    assert "simulated failure" in state.snapshot()["error"]


def test_runner_stop_between_desktop_steps(settings: Settings,
                                           db: Database):
    class StoppingDesktop(FakeDesktop):
        def click(self, target, button="left"):
            self.stop_event.set()  # user presses Stop mid-run
            super().click(target, button)

    runner_mod.DesktopEngine = StoppingDesktop
    wf = _desktop_wf(
        _dstep("desktop_click", target="1,1"),
        _dstep("desktop_type", value="never typed"),
    )
    status, state, _ = _run(wf, settings, db)
    assert status == "stopped"
    calls = FakeDesktop.instances[0].calls
    assert "type_text:never typed" not in calls


def test_runner_stop_during_desktop_wait(settings: Settings, db: Database):
    class WaitThenStopDesktop(FakeDesktop):
        def wait(self, seconds):
            self.stop_event.set()
            raise DesktopStopped("stopped during wait")

    runner_mod.DesktopEngine = WaitThenStopDesktop
    wf = _desktop_wf(_dstep("desktop_wait", value="5"))
    status, state, _ = _run(wf, settings, db)
    assert status == "stopped"
    assert state.snapshot()["status"] == "stopped"


def test_runner_timeout_aborts_desktop_run(settings: Settings,
                                           db: Database):
    wf = _desktop_wf(_dstep("desktop_wait", value="0.01"), timeout=0)
    # timeout must be positive for validation; force deadline expiry instead
    wf.timeout = 1
    r_state = runner_mod.RunState("exec_to", wf)
    logger = ExecutionLogger("exec_to", settings.logs_dir, save_to_file=False)
    db.create_execution("exec_to", wf.workflow_id, wf.name, len(wf.steps))
    r = WorkflowRunner(wf, settings, db, r_state, logger)
    r._started_at = time.monotonic() - 100  # pretend the deadline passed
    status = r.run()
    assert status == "failed"
    assert "timeout" in r_state.snapshot()["error"].lower()


# ---------------------------------------------------------------------------
# Approval gate: desktop workflows need explicit approval to start
# ---------------------------------------------------------------------------
def test_runner_service_refuses_desktop_without_approval(settings: Settings,
                                                         db: Database):
    wf = _desktop_wf(_dstep("desktop_move", target="1,1"))
    service = RunnerService()
    with pytest.raises(ValueError, match="desktop actions"):
        service.start(wf, settings, db)  # no desktop_approved flag
    assert not service.is_running()


def test_runner_service_runs_desktop_with_approval(settings: Settings,
                                                   db: Database):
    wf = _desktop_wf(_dstep("desktop_move", target="1,1"))
    service = RunnerService()
    exec_id = service.start(wf, settings, db, desktop_approved=True)
    deadline = time.monotonic() + 10
    while service.is_running() and time.monotonic() < deadline:
        time.sleep(0.05)
    snapshot = service.snapshot()
    assert snapshot["status"] == "success"
    assert db.get_execution(exec_id)["status"] == "success"


def test_non_desktop_workflows_unaffected_by_approval_gate(settings: Settings,
                                                           db: Database):
    wf = Workflow(workflow_id="wf_b", name="Browser-only", steps=[
        Step(step_id="s1", action="verify_text", value="ok"),
    ])
    # Backward compatibility: browser/file workflows validate as before and
    # carry no desktop steps, so no approval flag is ever required for them.
    assert validate_workflow(wf) == []
    assert wf.desktop_steps == []
    assert not wf.desktop_steps


def test_sensitive_desktop_step_pauses_for_approval(settings: Settings,
                                                    db: Database):
    wf = _desktop_wf(
        _dstep("desktop_press", value="enter",
               description="confirm and publish the report", sensitive=True),
    )
    state = runner_mod.RunState("exec_sens", wf)
    logger = ExecutionLogger("exec_sens", settings.logs_dir,
                             save_to_file=False)
    db.create_execution("exec_sens", wf.workflow_id, wf.name, len(wf.steps))
    r = WorkflowRunner(wf, settings, db, state, logger)

    def _approve():
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            snap = state.snapshot()
            if snap["status"] == "awaiting_approval":
                assert state.give_approval(
                    snap["execution_id"], snap["approval_request_id"], True
                )
                return
            time.sleep(0.02)

    t = threading.Thread(target=_approve, daemon=True)
    t.start()
    status = r.run()
    t.join(timeout=5)
    assert status == "success"
    assert "press:enter" in FakeDesktop.instances[0].calls


def test_sensitive_desktop_step_rejection_stops_run(settings: Settings,
                                                    db: Database):
    wf = _desktop_wf(
        _dstep("desktop_press", value="enter",
               description="delete the file now", sensitive=True),
        _dstep("desktop_type", value="should never run"),
    )
    state = runner_mod.RunState("exec_rej", wf)
    logger = ExecutionLogger("exec_rej", settings.logs_dir,
                             save_to_file=False)
    db.create_execution("exec_rej", wf.workflow_id, wf.name, len(wf.steps))
    r = WorkflowRunner(wf, settings, db, state, logger)
    waiting = threading.Event()

    class ApprovalEvent(threading.Event):
        def wait(self, timeout=None):
            waiting.set()
            return super().wait(timeout)

    state._approval = ApprovalEvent()
    result = []
    runner_thread = threading.Thread(target=lambda: result.append(r.run()))
    runner_thread.start()
    assert waiting.wait(timeout=5)
    snapshot = state.snapshot()
    assert state.give_approval(
        snapshot["execution_id"], snapshot["approval_request_id"], False
    )
    runner_thread.join(timeout=5)
    assert not runner_thread.is_alive()
    status = result[0]
    assert status == "rejected"
    assert "type_text:should never run" not in FakeDesktop.instances[0].calls


# ---------------------------------------------------------------------------
# Scheduler: desktop workflows are rejected from unattended runs
# ---------------------------------------------------------------------------
def test_scheduler_blocks_desktop_workflow_unattended(settings: Settings,
                                                      db: Database):
    from automation.scheduler import (
        SCHEDULE_DISABLED,
        KIND_DAILY,
        Schedule,
        SchedulerService,
    )

    class FakeSchedRunner:
        def __init__(self):
            self.starts = []

        def is_running(self):
            return False

        def start(self, workflow, settings, db):
            self.starts.append(workflow.workflow_id)
            return "exec_never"

    wf = _desktop_wf(_dstep("desktop_click", target="1,1"))
    db.save_workflow(wf)
    schedule = Schedule(schedule_id="sched_d", workflow_id=wf.workflow_id,
                        kind=KIND_DAILY, time_of_day="09:00",
                        timezone="local")
    db.save_schedule(schedule.to_dict())

    runner = FakeSchedRunner()
    service = SchedulerService(db, settings, runner=runner)
    now = service.clock().replace(hour=10, minute=0)
    service.tick(now)                       # first tick: compute next_run_at
    service.tick(now + timedelta(days=1))   # second tick: occurrence is due

    assert runner.starts == []              # never launched
    runs = db.list_schedule_runs()
    assert runs[0]["status"] == "blocked_desktop"
    assert "unattended" in runs[0]["message"]
    stored = db.list_schedules()[0]
    assert stored["enabled"] in (0, False)
    assert stored["status"] == SCHEDULE_DISABLED


def test_scheduler_backend_blocks_even_valid_past_schedule(
        settings: Settings, db: Database):
    """The block lives in the backend, not the UI: any due run is refused."""
    from automation.scheduler import KIND_ONCE, Schedule, SchedulerService

    class FakeSchedRunner:
        def __init__(self):
            self.starts = []

        def is_running(self):
            return False

        def start(self, workflow, settings, db):
            self.starts.append(workflow.workflow_id)
            return "exec_never"

    wf = _desktop_wf(_dstep("desktop_type", value="hello"))
    db.save_workflow(wf)
    schedule = Schedule(schedule_id="sched_b", workflow_id=wf.workflow_id,
                        kind=KIND_ONCE, time_of_day="09:00",
                        run_date="2020-01-01", timezone="local")
    db.save_schedule(schedule.to_dict())

    runner = FakeSchedRunner()
    service = SchedulerService(db, settings, runner=runner)
    service.tick(service.clock())
    assert runner.starts == []
    runs = db.list_schedule_runs()
    assert all(r["status"] != "success" for r in runs)


# ---------------------------------------------------------------------------
# Plain English: ambiguous desktop instructions are never guessed
# ---------------------------------------------------------------------------
def test_nl_ambiguous_mouse_instructions_need_manual_config():
    from automation.nl_interpreter import interpret_task

    result = interpret_task(
        "Ambiguous desktop",
        "",
        "Move the mouse around and double-click things in the app.",
    )
    wf = result.workflow
    desktop_actions = [s for s in wf.steps if s.action.startswith("desktop_")]
    assert desktop_actions == []          # nothing was guessed
    assert any("desktop" in c.lower() for c in result.clarifications) or \
        any(s.requires_manual for s in wf.steps)


def test_nl_confident_coordinate_instruction_becomes_desktop_step():
    from automation.nl_interpreter import interpret_task

    result = interpret_task(
        "Confident desktop",
        "",
        "Click at 100, 200.",
    )
    desktop = [s for s in result.workflow.steps
               if s.action in ("desktop_click", "desktop_move")]
    assert len(desktop) == 1
    assert desktop[0].action == "desktop_click"
    assert desktop[0].target == "100,200"
    assert validate_workflow(result.workflow) == []


def test_nl_keyboard_shortcut_without_combo_is_manual():
    from automation.nl_interpreter import interpret_task

    result = interpret_task(
        "Shortcuts",
        "",
        "Press some keyboard shortcuts to speed things up.",
    )
    desktop = [s for s in result.workflow.steps
               if s.action.startswith("desktop_")]
    assert desktop == []


def test_parser_click_at_coordinates_is_desktop_not_browser():
    from automation.parser import parse_documentation

    result = parse_documentation(
        "Docs", "", "Click at 300, 400\nDouble-click at 10, 20\n"
                    "Move the mouse to 5, 6\nPress key ctrl+c\n"
                    "Wait 2 seconds\n")
    actions = [s.action for s in result.workflow.steps]
    assert actions == ["desktop_click", "desktop_double_click",
                       "desktop_move", "desktop_press", "desktop_wait"]
    assert all(
        step.sensitive
        for step in result.workflow.steps
        if step.action in ("desktop_click", "desktop_double_click", "desktop_press")
    )
    assert validate_workflow(result.workflow) == []


def test_parser_generic_click_still_browser_action():
    from automation.parser import parse_documentation

    result = parse_documentation("Docs", "", "Click the Save button\n")
    assert [s.action for s in result.workflow.steps] == ["click"]


def test_backward_compat_browser_and_file_workflows_unchanged():
    from automation.parser import parse_documentation

    result = parse_documentation(
        "Legacy", "",
        "Open the website https://example.com\n"
        "Click the Download button\n"
        "Create folder at C:/temp/out\n",
    )
    actions = [s.action for s in result.workflow.steps]
    assert "open_url" in actions
    assert "click" in actions
    assert "create_folder" in actions
    assert all(not a.startswith("desktop_") for a in actions)
    click_steps = [step for step in result.workflow.steps if step.action == "click"]
    assert click_steps and all(step.sensitive for step in click_steps)
    assert validate_workflow(result.workflow) == []