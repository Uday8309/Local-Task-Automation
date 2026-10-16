"""Reliability regression tests (mocked, fast).

Every test here corresponds to a defect found in the Phase E1 audit:
E-1 stop mid-step reported as failed, E-2 stop during sensitive approval,
E-3 duplicate-start race, E-4 log file-handle leak, E-5 dotted download
folder misclassification - plus retry/logging/redaction guarantees.
"""

from __future__ import annotations

import threading
import time

import pytest

import automation.runner as runner_mod
from automation.browser_engine import EngineStopped
from automation.logging_service import ExecutionLogger
from automation.models import Step, Workflow
from automation.runner import RunnerService, WorkflowRunner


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
def test_stop_during_step_reports_stopped_not_failed(settings, db):
    FakeBrowser.behavior["click"] = "stop_midway"
    wf = _wf(
        Step(step_id="s1", action="open_url", url="https://x.example"),
        Step(step_id="s2", action="click", target="btn"),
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


def test_stop_flag_during_download_wait_is_stopped(settings, db):
    # The real engine raises EngineStopped from its polling loop when the
    # stop event is set - mirror that behaviour here.
    FakeBrowser.behavior["wait_for_download"] = "stop_midway"
    wf = _wf(Step(step_id="s1", action="wait_for_download", value="dl",
                  timeout=30, retry_count=0))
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
def test_download_action_is_never_retried(settings, db):
    from automation.browser_engine import BrowserEngineError

    calls = {"n": 0}

    def flaky(engine):
        calls["n"] += 1
        raise BrowserEngineError("download failed")

    FakeBrowser.behavior["wait_for_download"] = flaky
    wf = _wf(Step(step_id="s1", action="wait_for_download", value="dl",
                  retry_count=3))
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


def test_failed_step_error_is_logged_and_persisted(settings, db):
    from automation.browser_engine import BrowserEngineError

    FakeBrowser.behavior["click"] = BrowserEngineError
    wf = _wf(
        Step(step_id="s1", action="open_url", url="https://x.example"),
        Step(step_id="s2", action="click", target="missing"),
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

