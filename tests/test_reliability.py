"""Reliability regression tests (mocked, fast).

Every test here corresponds to a defect found in the Phase E1 audit:
E-1 stop mid-step reported as failed, E-2 stop during sensitive approval,
E-3 duplicate-start race, E-4 log file-handle leak, E-5 dotted download
folder misclassification - plus retry/logging/redaction guarantees.
"""

from __future__ import annotations

import threading
import time
from datetime import datetime, timedelta

import pytest

import automation.runner as runner_mod
from automation.lifecycle import shutdown_application
from automation.browser_engine import EngineStopped
from automation.logging_service import ExecutionLogger
from automation.models import STATUS_STOPPED, Step, Workflow
from automation.runner import RunnerService, WorkflowRunner
from automation.scheduler import KIND_DAILY, Schedule, SchedulerService


class FakeBrowser:
    """Scriptable stand-in for BrowserEngine."""

    instances: list = []
    behavior = {}

    def __init__(self, settings, stop_event, execution_id="exec"):
        self.settings = settings
        self.stop_event = stop_event
        self.execution_id = execution_id
        self.closed = False
        FakeBrowser.instances.append(self)

    def start(self):
        behavior = FakeBrowser.behavior.get("start")
        if isinstance(behavior, type) and issubclass(behavior, Exception):
            raise behavior("start failed")

    def close(self):
        self.closed = True

    def _react(self, action):
        behavior = FakeBrowser.behavior.get(action, "ok")
        if behavior == "ok":
            return
        if behavior == "stop_midway":
            self.stop_event.set()
            raise EngineStopped("stopped")
        if behavior == "stop_flag_only":
            self.stop_event.set()
            return
        if isinstance(behavior, type) and issubclass(behavior, Exception):
            raise behavior("simulated failure")
        if callable(behavior):
            behavior(self)
            return
        raise AssertionError(f"unknown behavior {behavior}")

    def open_url(self, url, timeout_ms):
        self._react("open_url")

    def click(self, target, timeout_ms):
        self._react("click")

    def fill(self, target, value, timeout_ms):
        self._react("fill")

    def verify_text(self, text, timeout_ms):
        self._react("verify_text")

    def wait_for_download(self, destination, timeout_ms):
        self._react("wait_for_download")

    def take_screenshot(self, name=""):
        return "fake.png"


@pytest.fixture(autouse=True)
def fake_browser(monkeypatch):
    FakeBrowser.instances = []
    FakeBrowser.behavior = {}
    monkeypatch.setattr(runner_mod, "BrowserEngine", FakeBrowser)
    yield FakeBrowser


def _wf(*steps: Step, timeout: int = 60) -> Workflow:
    return Workflow(workflow_id="wf_rel", name="Reliability", steps=list(steps),
                    timeout=timeout)


def _run(workflow, settings, db, execution_id="exec_rel"):
    state = runner_mod.RunState(execution_id, workflow)
    logger = ExecutionLogger(execution_id, settings.logs_dir, save_to_file=False)
    logger.on_line = state.append_log  # same wiring as RunnerService.start
    db.create_execution(execution_id, workflow.workflow_id, workflow.name,
                        len(workflow.steps))
    runner = WorkflowRunner(workflow, settings, db, state, logger)
    return runner.run(), state, runner


# ---------------------------------------------------------------------------
# E-1: Stop during a step must not be reported as failure
# ---------------------------------------------------------------------------
def test_stop_during_step_reports_stopped_not_failed(settings, db, monkeypatch):
    monkeypatch.setattr(
        runner_mod.RunState, "request_approval",
        lambda self, step, stop_event=None: True,
    )
    FakeBrowser.behavior["click"] = "stop_midway"
    wf = _wf(
        Step(step_id="s1", action="open_url", url="https://x.example"),
        Step(step_id="s2", action="click", target="btn", sensitive=True),
        Step(step_id="s3", action="verify_text", value="never"),
    )
    status, state, _ = _run(wf, settings, db, "exec_stop1")
    assert status == "stopped"
    record = db.get_execution("exec_stop1")
    assert record["status"] == "stopped"          # NOT failed
    assert record["error"] == "Stopped by user."
    steps = db.get_step_results("exec_stop1")
    assert steps[1]["status"] == "stopped"
    assert len(steps) == 2  # the third step never ran, so no row exists
    assert state.step_results[2].status == "pending"


def test_stop_flag_during_download_wait_is_stopped(settings, db, monkeypatch):
    # The real engine raises EngineStopped from its polling loop when the
    # stop event is set - mirror that behaviour here.
    monkeypatch.setattr(
        runner_mod.RunState, "request_approval",
        lambda self, step, stop_event=None: True,
    )
    FakeBrowser.behavior["wait_for_download"] = "stop_midway"
    wf = _wf(Step(step_id="s1", action="wait_for_download", value="dl",
                  timeout=30, retry_count=0, sensitive=True))
    status, _, _ = _run(wf, settings, db, "exec_stop2")
    assert status == "stopped"
    assert db.get_execution("exec_stop2")["status"] == "stopped"


# ---------------------------------------------------------------------------
# E-2: Stop while waiting for sensitive approval resolves immediately
# ---------------------------------------------------------------------------
def test_stop_during_sensitive_approval_reports_stopped(settings, db):
    service = RunnerService()
    wf = _wf(
        Step(step_id="s1", action="open_url", url="https://x.example"),
        Step(step_id="s2", action="click", target="pay", sensitive=True),
    )
    db.save_workflow(wf)
    service.start(wf, settings, db)
    deadline = time.time() + 10
    while time.time() < deadline:
        snap = service.snapshot()
        if snap and snap["status"] == "awaiting_approval":
            break
        time.sleep(0.05)
    assert service.snapshot()["status"] == "awaiting_approval"
    started = time.monotonic()
    service.stop()
    service._thread.join(timeout=10)
    elapsed = time.monotonic() - started
    assert elapsed < 5  # released immediately, not after the 180s timeout
    snap = service.snapshot()
    assert snap["status"] == "stopped"
    assert db.get_execution(snap["execution_id"])["status"] == "stopped"


def _observed_approval_event(state, requests=1):
    class ObservedEvent(threading.Event):
        def __init__(self):
            super().__init__()
            self.wait_started = [threading.Event() for _ in range(requests)]
            self.wait_count = 0

        def wait(self, timeout=None):
            index = self.wait_count
            self.wait_count += 1
            self.wait_started[index].set()
            return super().wait(timeout)

    approval_event = ObservedEvent()
    state._approval = approval_event
    return approval_event


def _sensitive_step(step_id="sensitive"):
    return Step(
        step_id=step_id,
        action="click",
        target="confirm",
        sensitive=True,
    )


def test_approval_requires_matching_execution_and_request_ids():
    state = runner_mod.RunState("exec_bound", _wf(_sensitive_step()))
    approval_event = _observed_approval_event(state)
    result = []
    thread = threading.Thread(
        target=lambda: result.append(state.request_approval(_sensitive_step()))
    )
    thread.start()
    assert approval_event.wait_started[0].wait(timeout=5)
    snapshot = state.snapshot()
    request_id = snapshot["approval_request_id"]

    assert request_id
    assert not state.give_approval("another_execution", request_id, True)
    assert not state.give_approval("exec_bound", "another_request", True)
    assert state.give_approval("exec_bound", request_id, True)
    assert not state.give_approval("exec_bound", request_id, False)

    thread.join(timeout=5)
    assert not thread.is_alive()
    assert result == [True]
    resolved = state.snapshot()
    assert resolved["approval_request_id"] is None
    assert resolved["status"] == "running"


def test_approval_timeout_clears_request_and_rejects_late_decision(monkeypatch):
    monkeypatch.setattr(runner_mod, "SENSITIVE_APPROVAL_TIMEOUT", 0)
    state = runner_mod.RunState("exec_timeout", _wf(_sensitive_step()))

    class TimedOutApprovalEvent(threading.Event):
        def __init__(self):
            super().__init__()
            self.request_snapshot = None

        def wait(self, timeout=None):
            self.request_snapshot = state.snapshot()
            return False

    timeout_event = TimedOutApprovalEvent()
    state._approval = timeout_event
    assert not state.request_approval(_sensitive_step())
    snapshot = state.snapshot()
    assert snapshot["approval_request_id"] is None
    assert snapshot["status"] == "running"
    timed_out_request = timeout_event.request_snapshot
    assert timed_out_request is not None
    assert not state.give_approval(
        timed_out_request["execution_id"],
        timed_out_request["approval_request_id"],
        True,
    )


def test_concurrent_approval_decisions_accept_only_the_first():
    state = runner_mod.RunState("exec_race", _wf(_sensitive_step()))
    approval_event = _observed_approval_event(state)
    result = []
    request_thread = threading.Thread(
        target=lambda: result.append(state.request_approval(_sensitive_step()))
    )
    request_thread.start()
    assert approval_event.wait_started[0].wait(timeout=5)
    snapshot = state.snapshot()
    barrier = threading.Barrier(3)
    decisions = [True, False]
    accepted = []

    def decide(decision):
        barrier.wait()
        accepted.append(
            state.give_approval(
                snapshot["execution_id"],
                snapshot["approval_request_id"],
                decision,
            )
        )

    decision_threads = [
        threading.Thread(target=decide, args=(decision,))
        for decision in decisions
    ]
    for thread in decision_threads:
        thread.start()
    barrier.wait()
    for thread in decision_threads:
        thread.join(timeout=5)
    request_thread.join(timeout=5)

    assert all(not thread.is_alive() for thread in decision_threads)
    assert not request_thread.is_alive()
    assert sum(accepted) == 1
    winning_decision = state.approval_decision
    assert winning_decision in decisions
    assert result == [winning_decision]


def test_stop_rejects_pending_approval_and_wins_against_late_decision():
    state = runner_mod.RunState("exec_stop_approval", _wf(_sensitive_step()))
    approval_event = _observed_approval_event(state)
    request_result = []
    request_thread = threading.Thread(
        target=lambda: request_result.append(
            state.request_approval(_sensitive_step())
        )
    )
    request_thread.start()
    assert approval_event.wait_started[0].wait(timeout=5)
    snapshot = state.snapshot()

    class SignalingStopEvent(threading.Event):
        def __init__(self):
            super().__init__()
            self.was_set = threading.Event()

        def set(self):
            super().set()
            self.was_set.set()

    stop_event = SignalingStopEvent()
    service = RunnerService()
    service._state = state
    service._runner = type(
        "RunnerStub",
        (),
        {
            "stop_event": stop_event,
            "logger": type("LoggerStub", (), {"info": lambda *_args: None})(),
        },
    )()

    state._lock.acquire()
    stop_thread = threading.Thread(target=service.stop)
    stop_thread.start()
    assert stop_event.was_set.wait(timeout=5)
    approval_result = []
    approval_thread = threading.Thread(
        target=lambda: approval_result.append(
            service.approve_sensitive(
                snapshot["execution_id"],
                snapshot["approval_request_id"],
                True,
            )
        )
    )
    approval_thread.start()
    state._lock.release()

    stop_thread.join(timeout=5)
    approval_thread.join(timeout=5)
    request_thread.join(timeout=5)
    assert not stop_thread.is_alive()
    assert not approval_thread.is_alive()
    assert not request_thread.is_alive()
    assert approval_result == [False]
    assert request_result == [False]
    assert stop_event.is_set()


def test_old_execution_approval_token_cannot_approve_new_execution():
    old_state = runner_mod.RunState("exec_old", _wf(_sensitive_step()))
    old_event = _observed_approval_event(old_state)
    old_result = []
    old_thread = threading.Thread(
        target=lambda: old_result.append(
            old_state.request_approval(_sensitive_step())
        )
    )
    old_thread.start()
    assert old_event.wait_started[0].wait(timeout=5)
    old_snapshot = old_state.snapshot()

    new_state = runner_mod.RunState("exec_new", _wf(_sensitive_step()))
    new_event = _observed_approval_event(new_state)
    new_result = []
    new_thread = threading.Thread(
        target=lambda: new_result.append(
            new_state.request_approval(_sensitive_step())
        )
    )
    new_thread.start()
    assert new_event.wait_started[0].wait(timeout=5)
    new_snapshot = new_state.snapshot()
    service = RunnerService()
    service._state = new_state

    assert not service.approve_sensitive(
        old_snapshot["execution_id"],
        old_snapshot["approval_request_id"],
        True,
    )
    assert service.approve_sensitive(
        new_snapshot["execution_id"],
        new_snapshot["approval_request_id"],
        True,
    )
    assert old_state.give_approval(
        old_snapshot["execution_id"],
        old_snapshot["approval_request_id"],
        False,
    )
    new_thread.join(timeout=5)
    old_thread.join(timeout=5)
    assert not new_thread.is_alive()
    assert not old_thread.is_alive()
    assert new_result == [True]
    assert old_result == [False]


def test_consecutive_approval_requests_reject_previous_request_id():
    state = runner_mod.RunState(
        "exec_consecutive", _wf(_sensitive_step("first"), _sensitive_step("second"))
    )
    approval_event = _observed_approval_event(state, requests=2)
    results = []

    def request_both():
        results.append(state.request_approval(_sensitive_step("first")))
        results.append(state.request_approval(_sensitive_step("second")))

    thread = threading.Thread(target=request_both)
    thread.start()
    assert approval_event.wait_started[0].wait(timeout=5)
    first = state.snapshot()
    assert state.give_approval(
        first["execution_id"], first["approval_request_id"], True
    )
    assert approval_event.wait_started[1].wait(timeout=5)
    second = state.snapshot()

    assert second["approval_request_id"] != first["approval_request_id"]
    assert not state.give_approval(
        second["execution_id"], first["approval_request_id"], True
    )
    assert state.give_approval(
        second["execution_id"], second["approval_request_id"], True
    )
    thread.join(timeout=5)

    assert not thread.is_alive()
    assert results == [True, True]


def test_resolved_approval_is_hidden_from_execution_monitor(
    settings, monkeypatch,
):
    from streamlit.testing.v1 import AppTest
    from ui import execution_monitor

    class DatabaseStub:
        def get_step_results(self, _execution_id):
            return []

    class RunnerStub:
        def is_running(self):
            return False

    monkeypatch.setattr(execution_monitor, "RUNNER_SERVICE", RunnerStub())
    state = runner_mod.RunState("exec_ui", _wf(_sensitive_step()))
    approval_event = _observed_approval_event(state)
    request_result = []
    request_thread = threading.Thread(
        target=lambda: request_result.append(state.request_approval(_sensitive_step()))
    )
    request_thread.start()
    assert approval_event.wait_started[0].wait(timeout=5)
    pending = state.snapshot()
    assert state.give_approval(
        pending["execution_id"], pending["approval_request_id"], False
    )
    request_thread.join(timeout=5)
    assert not request_thread.is_alive()
    assert request_result == [False]
    state.set_status("rejected")
    snapshot = state.snapshot()

    app = AppTest.from_function(
        lambda: execution_monitor._live_view(DatabaseStub(), snapshot, settings)
    ).run()

    button_labels = [button.label for button in app.button]
    assert "✅ Approve and continue" not in button_labels
    assert "🛑 Reject and stop" not in button_labels



# ---------------------------------------------------------------------------
# E-3: Two concurrent start() calls must never double-start an execution
# ---------------------------------------------------------------------------
def test_concurrent_start_never_double_runs(settings, db):
    service = RunnerService()
    wf = _wf(Step(step_id="s1", action="verify_text", value="hi"))
    db.save_workflow(wf)
    results = []
    errors = []

    def attempt():
        try:
            service.start(wf, settings, db)
            results.append("started")
        except ValueError as exc:
            errors.append(str(exc))

    threads = [threading.Thread(target=attempt) for _ in range(4)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=10)
    service._thread.join(timeout=10)
    # Exactly one start succeeds; the rest are rejected while it runs.
    assert len(results) == 1, f"started={results} errors={errors}"
    assert len(errors) == 3
    assert all("already running" in e for e in errors)


def test_runner_service_allows_next_run_after_worker_exits(settings, db):
    service = RunnerService()
    wf = _wf(Step(step_id="s1", action="verify_text", value="hi"))

    first_execution_id = service.start(wf, settings, db)
    first_thread = service._thread
    assert first_thread is not None
    first_thread.join(timeout=10)

    assert not first_thread.is_alive()
    assert not service.is_running()
    assert db.get_execution(first_execution_id)["status"] == "success"

    second_execution_id = service.start(wf, settings, db)
    second_thread = service._thread
    assert second_thread is not None
    second_thread.join(timeout=10)

    assert not second_thread.is_alive()
    assert db.get_execution(second_execution_id)["status"] == "success"
    assert len(db.list_executions(workflow_id=wf.workflow_id)) == 2


def test_runner_service_keeps_guard_during_blocked_cleanup(
    settings, db, monkeypatch,
):
    service = RunnerService()
    wf = _wf(Step(step_id="s1", action="verify_text", value="hi"))
    cleanup_entered = threading.Event()
    release_cleanup = threading.Event()
    original_close = ExecutionLogger.close
    close_calls = 0

    def block_first_cleanup(logger):
        nonlocal close_calls
        close_calls += 1
        if close_calls == 1:
            cleanup_entered.set()
            release_cleanup.wait(timeout=10)
        original_close(logger)

    monkeypatch.setattr(ExecutionLogger, "close", block_first_cleanup)

    first_execution_id = service.start(wf, settings, db)
    first_thread = service._thread
    assert first_thread is not None
    try:
        assert cleanup_entered.wait(timeout=10)
        assert db.get_execution(first_execution_id)["status"] == "success"
        assert service.is_running()

        with pytest.raises(
            ValueError, match="Another execution is already running"
        ):
            service.start(wf, settings, db)
        assert len(db.list_executions(workflow_id=wf.workflow_id)) == 1
    finally:
        release_cleanup.set()
        first_thread.join(timeout=10)

    assert not first_thread.is_alive()
    assert not service.is_running()

    second_execution_id = service.start(wf, settings, db)
    second_thread = service._thread
    assert second_thread is not None
    second_thread.join(timeout=10)

    assert not second_thread.is_alive()
    assert db.get_execution(second_execution_id)["status"] == "success"
    assert len(db.list_executions(workflow_id=wf.workflow_id)) == 2


def test_runner_shutdown_reports_incomplete_then_waits_for_active_step(
    settings, db
):
    entered = threading.Event()
    release = threading.Event()

    def blocked_open(browser):
        entered.set()
        assert release.wait(timeout=5)

    FakeBrowser.behavior["open_url"] = blocked_open
    wf = _wf(
        Step(step_id="s1", action="open_url", url="https://x.example"),
        Step(step_id="s2", action="verify_text", value="never"),
    )
    db.save_workflow(wf)
    service = RunnerService()
    service.start(wf, settings, db)
    try:
        assert entered.wait(timeout=5)
        assert service.shutdown(timeout=0) is False
        assert service.is_running()
    finally:
        release.set()
    assert service.shutdown(timeout=5) is True
    assert service.shutdown(timeout=0) is True
    snapshot = service.snapshot()
    assert snapshot["status"] == STATUS_STOPPED
    assert db.get_execution(snapshot["execution_id"])["status"] == STATUS_STOPPED


def test_runner_shutdown_resolves_pending_approval(monkeypatch, settings, db):
    approval_waiting = threading.Event()
    original_init = runner_mod.RunState.__init__

    class ObservedEvent(threading.Event):
        def wait(self, timeout=None):
            approval_waiting.set()
            return super().wait(timeout)

    def observed_init(state, *args, **kwargs):
        original_init(state, *args, **kwargs)
        state._approval = ObservedEvent()

    monkeypatch.setattr(runner_mod.RunState, "__init__", observed_init)
    wf = _wf(_sensitive_step())
    db.save_workflow(wf)
    service = RunnerService()
    service.start(wf, settings, db)
    assert approval_waiting.wait(timeout=5)
    assert service.shutdown(timeout=5) is True
    assert service.snapshot()["status"] == STATUS_STOPPED


def test_coordinated_shutdown_waits_for_scheduled_workflow(
    monkeypatch, fake_browser, settings, db
):
    import automation.scheduler as scheduler_mod

    poller_started = threading.Event()
    runner_entered = threading.Event()

    def stop_aware_open(browser):
        runner_entered.set()
        if browser.stop_event.wait(timeout=5):
            raise EngineStopped("shutdown requested")
        raise AssertionError("controlled workflow was not stopped")

    FakeBrowser.behavior["open_url"] = stop_aware_open
    wf = _wf(
        Step(step_id="s1", action="open_url", url="https://x.example"),
        Step(step_id="s2", action="verify_text", value="never"),
    )
    db.save_workflow(wf)
    runner = RunnerService()
    scheduler = SchedulerService(db, settings, runner=runner)
    normal_tick = scheduler.tick
    first_tick = True

    def observed_tick(*args, **kwargs):
        nonlocal first_tick
        if first_tick:
            first_tick = False
            poller_started.set()
            return []
        return normal_tick(*args, **kwargs)

    monkeypatch.setattr(scheduler_mod, "POLL_SECONDS", 0.01)
    monkeypatch.setattr(scheduler, "tick", observed_tick)
    scheduler.start()
    assert poller_started.wait(timeout=5)

    now = datetime.now().astimezone()
    planned = (now - timedelta(minutes=1)).replace(second=0, microsecond=0)
    schedule = Schedule(
        schedule_id="shutdown_schedule",
        workflow_id=wf.workflow_id,
        kind=KIND_DAILY,
        time_of_day=planned.strftime("%H:%M"),
        next_run_at=planned.isoformat(timespec="minutes"),
    )
    db.save_schedule(schedule.to_dict())
    try:
        assert runner_entered.wait(timeout=5)
        result = shutdown_application(
            timeout=5,
            runner_service=runner,
            scheduler_service=scheduler,
        )
    finally:
        runner.request_shutdown()
        scheduler.request_shutdown()
        runner.wait_stopped(timeout=5)
        scheduler.wait_stopped(timeout=5)

    assert result.completed
    assert result.runner_stopped and result.scheduler_stopped
    assert not runner.is_running()
    assert not scheduler.is_running()
    assert db.get_execution(runner.snapshot()["execution_id"])["status"] == STATUS_STOPPED
    assert all(
        row["status"] != "running" for row in db.list_schedule_runs(limit=10)
    )


# ---------------------------------------------------------------------------
# E-4: Log handlers are closed after a run (no file-handle leak)
# ---------------------------------------------------------------------------
def test_log_handlers_closed_after_run(settings, db):
    settings.save_logs = True
    wf = _wf(Step(step_id="s1", action="verify_text", value="hi"))
    state = runner_mod.RunState("exec_log", wf)
    logger = ExecutionLogger("exec_log", settings.logs_dir, save_to_file=True)
    db.create_execution("exec_log", wf.workflow_id, wf.name, 1)
    runner = WorkflowRunner(wf, settings, db, state, logger)
    runner.run()
    assert logger.logger.handlers == []  # every handler closed & removed
    # The log file still holds the recorded lines.
    content = logger.log_file.read_text(encoding="utf-8")
    assert "Execution finished" in content


def test_execution_logger_close_is_idempotent(settings):
    logger = ExecutionLogger("exec_x", settings.logs_dir, save_to_file=True)
    logger.close()
    logger.close()  # must not raise
    assert logger.logger.handlers == []



# ---------------------------------------------------------------------------
# E-5: dotted folder names stay folders when saving downloads
# ---------------------------------------------------------------------------
def test_wait_for_download_dotted_folder_and_explicit_file(settings):
    class FakeDownload:
        suggested_filename = "report.csv"

        def failure(self):
            return None

        def save_as(self, path):
            from pathlib import Path
            Path(path).write_bytes(b"x")

        def cancel(self):
            pass

    from automation.browser_engine import BrowserEngine

    engine = BrowserEngine.__new__(BrowserEngine)  # no real browser needed
    engine.settings = settings
    engine.stop_event = threading.Event()
    engine._pending_download = {"download": FakeDownload(), "at": time.time()}

    # A dotted folder name must be treated as a folder, not a file.
    saved = engine.wait_for_download("reports.2026", 2000)
    assert saved.replace("\\", "/").endswith("reports.2026/report.csv")

    engine._pending_download = {"download": FakeDownload(), "at": time.time()}
    saved = engine.wait_for_download("out.csv", 2000)
    assert saved.replace("\\", "/").endswith("out.csv")


# ---------------------------------------------------------------------------
# Retries, redaction, repeated runs, failure logging
# ---------------------------------------------------------------------------
def test_download_action_is_never_retried(settings, db, monkeypatch):
    from automation.browser_engine import BrowserEngineError

    monkeypatch.setattr(
        runner_mod.RunState, "request_approval",
        lambda self, step, stop_event=None: True,
    )

    calls = {"n": 0}

    def flaky(engine):
        calls["n"] += 1
        raise BrowserEngineError("download failed")

    FakeBrowser.behavior["wait_for_download"] = flaky
    wf = _wf(Step(step_id="s1", action="wait_for_download", value="dl",
                  retry_count=3, sensitive=True))
    status, _, _ = _run(wf, settings, db, "exec_noretry")
    assert status == "failed"
    assert calls["n"] == 1  # non-retryable: exactly one attempt


def test_sensitive_values_are_redacted_in_logs(settings):
    logger = ExecutionLogger("exec_redact", settings.logs_dir, save_to_file=False)
    logger.info("Filling field", password="hunter2", value="secret-text")
    logger.info("plain password=hunter2 text")
    lines = "\n".join(logger.get_lines())
    assert "hunter2" not in lines
    assert "secret-text" not in lines
    assert "****" in lines
    logger.close()



def test_repeated_execution_of_same_workflow(settings, db):
    """The same saved workflow can run repeatedly with fresh records."""
    wf = _wf(
        Step(step_id="s1", action="open_url", url="https://x.example"),
        Step(step_id="s2", action="verify_text", value="ok"),
    )
    db.save_workflow(wf)
    for i in range(3):
        reloaded = db.get_workflow(wf.workflow_id)
        status, _, _ = _run(reloaded, settings, db, f"exec_rep{i}")
        assert status == "success"
    executions = db.list_executions(workflow_id=wf.workflow_id)
    assert len(executions) == 3
    assert all(e["status"] == "success" for e in executions)


def test_failed_step_error_is_logged_and_persisted(settings, db, monkeypatch):
    from automation.browser_engine import BrowserEngineError

    monkeypatch.setattr(
        runner_mod.RunState, "request_approval",
        lambda self, step, stop_event=None: True,
    )

    FakeBrowser.behavior["click"] = BrowserEngineError
    wf = _wf(
        Step(step_id="s1", action="open_url", url="https://x.example"),
        Step(step_id="s2", action="click", target="missing", sensitive=True),
    )
    status, state, _ = _run(wf, settings, db, "exec_fail")
    assert status == "failed"
    record = db.get_execution("exec_fail")
    assert "simulated failure" in record["error"]
    assert "1/2 steps succeeded" in record["summary"]
    step_rows = db.get_step_results("exec_fail")
    assert step_rows[1]["status"] == "failed"
    assert "simulated failure" in step_rows[1]["error"]
    assert any("Step failed" in line for line in state.log_lines)


def test_browser_start_failure_is_reported_failed(settings, db):
    class Boom(Exception):
        pass

    FakeBrowser.behavior["start"] = Boom
    wf = _wf(Step(step_id="s1", action="open_url", url="https://x.example"))
    status, _, _ = _run(wf, settings, db, "exec_boom")
    assert status == "failed"
    assert "start failed" in db.get_execution("exec_boom")["error"]
