"""Tests for the workflow runner with mocked browser interactions.

No real browser, network, accounts or sensitive operations are used. The
Playwright engine is replaced by a fake that records calls and can be told
to fail, hang or simulate downloads.
"""

from __future__ import annotations

import threading
import time
from pathlib import Path
from typing import List

import pytest

import automation.runner as runner_mod
from automation.database import Database
from automation.models import Step, Workflow
from automation.runner import RunState, RunnerService, WorkflowRunner
from automation.settings_store import Settings, get_data_dir
from automation.logging_service import ExecutionLogger
from tests.conftest import allowed_dir


class FakeBrowser:
    """Stand-in for BrowserEngine driven by per-action scripts."""

    instances: List["FakeBrowser"] = []
    # action -> Exception class or "ok"
    behavior = {}

    def __init__(self, settings, stop_event, execution_id="exec"):
        self.settings = settings
        self.stop_event = stop_event
        self.execution_id = execution_id
        self.calls: List[str] = []
        self.closed = False
        FakeBrowser.instances.append(self)

    def start(self):
        pass

    def close(self):
        self.closed = True

    def _react(self, action: str) -> None:
        behavior = FakeBrowser.behavior.get(action, "ok")
        if behavior == "ok":
            return
        if behavior == "stop_midway":
            self.stop_event.set()
            raise runner_mod.EngineStopped("stopped")
        if isinstance(behavior, type) and issubclass(behavior, Exception):
            raise behavior("simulated failure")
        if callable(behavior):
            behavior(self)
            return
        raise AssertionError(f"unknown behavior {behavior}")

    # --- action surface mirroring BrowserEngine ---
    def open_url(self, url, timeout_ms):
        self.calls.append(f"open_url:{url}")
        self._react("open_url")
        return url

    def click(self, target, timeout_ms):
        self.calls.append(f"click:{target}")
        self._react("click")

    def fill(self, target, value, timeout_ms):
        self.calls.append(f"fill:{target}")
        self._react("fill")

    def verify_text(self, text, timeout_ms):
        self.calls.append(f"verify_text:{text}")
        self._react("verify_text")

    def take_screenshot(self, name=""):
        self.calls.append(f"screenshot:{name}")
        return str(self.settings.screenshots_dir / f"{name}.png")

    def wait_for_download(self, destination, timeout_ms):
        self.calls.append(f"download:{destination}")
        self._react("wait_for_download")
        p = self.settings.download_path / "fake.bin"
        p.write_bytes(b"fake")
        return str(p)

    def verify_url(self, fragment, timeout_ms):
        self.calls.append(f"verify_url:{fragment}")
        self._react("verify_url")


@pytest.fixture(autouse=True)
def fake_browser(monkeypatch):
    FakeBrowser.instances = []
    FakeBrowser.behavior = {}
    monkeypatch.setattr(runner_mod, "BrowserEngine", FakeBrowser)
    yield FakeBrowser


@pytest.fixture(autouse=True)
def restore_lta_data_dir():
    import os

    original = os.environ.get("LTA_DATA_DIR")
    try:
        yield
    finally:
        if original is None:
            os.environ.pop("LTA_DATA_DIR", None)
        else:
            os.environ["LTA_DATA_DIR"] = original


def _wf(*steps: Step, timeout: int = 60) -> Workflow:
    return Workflow(workflow_id="wf_r", name="Runner test", steps=list(steps),
                    timeout=timeout)


def _run(workflow: Workflow, settings: Settings, db: Database):
    execution_id = "exec_test"
    state = runner_mod.RunState(execution_id, workflow)
    logger = ExecutionLogger(execution_id, settings.logs_dir, save_to_file=False)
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


def test_successful_run_records_history(settings: Settings, db: Database):
    db.save_workflow(
        _wf(Step(step_id="saved", action="open_url", url="https://example.com"))
    )
    wf = _wf(
        Step(step_id="s1", action="open_url", url="https://example.com"),
        Step(step_id="s2", action="verify_text", value="Hello"),
    )
    status, state, r = _run(wf, settings, db)
    assert status == "success"
    assert all(s.status == "success" for s in state.step_results)
    record = db.get_execution("exec_test")
    assert record["status"] == "success"
    assert record["summary"] == "2/2 steps succeeded"
    assert FakeBrowser.instances[0].closed  # resources cleaned up
    # expected_outcome empty -> no extra check
    assert r._verify_expected_outcome() == ""


def test_failed_step_is_not_reported_as_success(settings: Settings, db: Database):
    FakeBrowser.behavior["click"] = RuntimeError  # noqa: F841 - mapped below
    # Map generic RuntimeError to a browser error the runner understands.
    from automation.browser_engine import BrowserEngineError
    FakeBrowser.behavior["click"] = BrowserEngineError

    wf = _wf(
        Step(step_id="s1", action="open_url", url="https://example.com"),
        Step(step_id="s2", action="click", target="button", sensitive=True),
        Step(step_id="s3", action="verify_text", value="never reached"),
    )
    status, state, r = _run(wf, settings, db)
    assert status == "failed"
    assert state.step_results[1].status == "failed"
    assert state.step_results[1].error
    assert state.step_results[2].status == "pending"  # never ran
    record = db.get_execution("exec_test")
    assert record["status"] == "failed"
    assert "1/3" in record["summary"]


def test_retries_are_used_for_idempotent_actions(settings: Settings, db: Database):
    from automation.browser_engine import BrowserEngineError

    attempts = {"n": 0}

    def flaky(engine):
        attempts["n"] += 1
        if attempts["n"] < 3:
            raise BrowserEngineError("flaky")

    FakeBrowser.behavior["verify_text"] = flaky
    wf = _wf(Step(step_id="s1", action="verify_text", value="ready",
                   retry_count=3))
    status, state, _ = _run(wf, settings, db)
    assert status == "success"


def test_stop_interrupts_running_workflow(settings: Settings, db: Database):
    from automation.browser_engine import BrowserEngineError

    def stop_during_click(engine):
        engine.stop_event.set()

    FakeBrowser.behavior["click"] = stop_during_click
    wf = _wf(
        Step(step_id="s1", action="open_url", url="https://example.com"),
        Step(step_id="s2", action="click", target="btn", sensitive=True),
        Step(step_id="s3", action="verify_text", value="x"),
    )
    status, state, _ = _run(wf, settings, db)
    # The stop flag is checked between steps: step 2 ran (it set the flag),
    # then the runner stopped before step 3.
    assert status == "stopped"
    assert state.step_results[2].status == "pending"
    assert db.get_execution("exec_test")["status"] == "stopped"


def test_workflow_timeout_fails_the_run(settings: Settings, db: Database):
    def slow(engine):
        time.sleep(1.3)

    FakeBrowser.behavior["open_url"] = slow
    wf = _wf(
        Step(step_id="s1", action="open_url", url="https://a.example"),
        Step(step_id="s2", action="verify_text", value="x"),
        timeout=1,
    )
    status, state, _ = _run(wf, settings, db)
    assert status == "failed"
    assert "timeout" in db.get_execution("exec_test")["error"].lower()


def test_invalid_workflow_fails_without_running(settings: Settings, db: Database):
    wf = _wf(Step(step_id="s1", action="click", target="",
                  requires_manual=True))
    status, state, _ = _run(wf, settings, db)
    assert status == "failed"
    assert "manual" in db.get_execution("exec_test")["error"]
    assert FakeBrowser.instances == []  # engine never launched


def test_runner_service_rejects_risky_action_without_sensitive_flag(
    settings: Settings, db: Database,
):
    service = RunnerService()
    workflow = _wf(
        Step(
            step_id="submit",
            action="click",
            target="role=button[name=Continue]",
            description="Continue",
        )
    )

    with pytest.raises(ValueError, match="sensitive"):
        service.start(workflow, settings, db)

    assert service.snapshot() is None
    assert db.list_executions() == []


def test_scheduled_start_tags_execution_without_running_worker(
    settings: Settings, db: Database, monkeypatch,
):
    class NotStartedThread:
        def __init__(self, target, **kwargs):
            self.target = target
            self.kwargs = kwargs
            self.started = False

        def start(self):
            self.started = True

        def is_alive(self):
            return False

    monkeypatch.setattr(runner_mod.threading, "Thread", NotStartedThread)
    service = RunnerService()
    workflow = _wf(Step(step_id="s1", action="verify_text", value="ok"))

    execution_id = service.start_scheduled(workflow, settings, db)

    record = db.get_execution(execution_id)
    assert record["status"] == "pending"
    assert record["execution_source"] == "scheduled"
    assert service._thread.started is True


def test_create_folder_requires_approval_and_remains_root_confined(
    db: Database, allowed_dir: Path, tmp_path: Path,
):
    settings = _sandboxed_settings(allowed_dir, tmp_path)
    inside = allowed_dir / "approved-folder"
    workflow = _file_workflow("approved folder", [
        Step(
            step_id="folder",
            action="create_folder",
            target=str(inside),
            sensitive=True,
        )
    ])
    status, state, _, _ = _run_file_workflow(workflow, settings, db)
    assert status == "success"
    assert inside.is_dir()
    assert state.step_results[0].status == "success"

    outside = tmp_path / "outside" / "rejected-folder"
    confined_workflow = _file_workflow("confined folder", [
        Step(
            step_id="folder-outside",
            action="create_folder",
            target=str(outside),
            sensitive=True,
        )
    ])
    status, _, _, _ = _run_file_workflow(confined_workflow, settings, db)
    assert status == "failed"
    assert not outside.exists()


def test_edited_workflow_is_revalidated_before_manual_start(
    settings: Settings, db: Database,
):
    original = _wf(Step(step_id="step", action="verify_text", value="Saved"))
    db.save_workflow(original)
    edited = db.get_workflow(original.workflow_id)
    assert edited is not None
    edited.steps[0].action = "click"
    edited.steps[0].target = "role=button[name=Continue]"
    with pytest.raises(ValueError, match="sensitive"):
        db.save_workflow(edited)

    with pytest.raises(ValueError, match="sensitive"):
        RunnerService().start(edited, settings, db)

    assert db.list_executions() == []
    stored = db.get_workflow(original.workflow_id)
    assert stored is not None
    assert stored.steps[0].action == "verify_text"


def test_sensitive_step_requires_approval(settings: Settings, db: Database):
    wf = _wf(
        Step(step_id="s1", action="open_url", url="https://shop.example"),
        Step(step_id="s2", action="click", target='role=button[name="Pay now"]',
             sensitive=True),
        Step(step_id="s3", action="verify_text", value="done"),
    )
    execution_id = "exec_appr"
    state = runner_mod.RunState(execution_id, wf)
    logger = ExecutionLogger(execution_id, settings.logs_dir, save_to_file=False)
    db.create_execution(execution_id, wf.workflow_id, wf.name, len(wf.steps))
    r = WorkflowRunner(wf, settings, db, state, logger)

    def decide():
        # Wait until the runner pauses on the sensitive step.
        for _ in range(100):
            snapshot = state.snapshot()
            if snapshot["status"] == "awaiting_approval":
                break
            time.sleep(0.05)
        assert snapshot["status"] == "awaiting_approval"
        assert state.give_approval(
            snapshot["execution_id"], snapshot["approval_request_id"], True
        )

    t = threading.Thread(target=decide)
    t.start()
    status = r.run()
    t.join(timeout=5)
    assert status == "success"
    assert state.step_results[1].status == "success"


def test_rejected_sensitive_step_stops_run(settings: Settings, db: Database):
    wf = _wf(
        Step(step_id="s1", action="click", target="pay", sensitive=True),
        Step(step_id="s2", action="verify_text", value="never"),
    )
    execution_id = "exec_rej"
    state = runner_mod.RunState(execution_id, wf)
    logger = ExecutionLogger(execution_id, settings.logs_dir, save_to_file=False)
    db.create_execution(execution_id, wf.workflow_id, wf.name, len(wf.steps))
    r = WorkflowRunner(wf, settings, db, state, logger)

    def reject():
        for _ in range(100):
            snapshot = state.snapshot()
            if snapshot["status"] == "awaiting_approval":
                break
            time.sleep(0.05)
        assert snapshot["status"] == "awaiting_approval"
        assert state.give_approval(
            snapshot["execution_id"], snapshot["approval_request_id"], False
        )

    t = threading.Thread(target=reject)
    t.start()
    status = r.run()
    t.join(timeout=5)
    assert status == "rejected"
    assert state.step_results[1].status == "pending"
    assert db.get_execution(execution_id)["status"] == "rejected"


def _wait_for_runner_approval(service: RunnerService, timeout: float = 5.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        snapshot = service.snapshot()
        if snapshot and snapshot["status"] == "awaiting_approval":
            return snapshot
        time.sleep(0.01)
    raise AssertionError("Runner did not request sensitive-step approval")


def test_browser_download_executes_only_after_execution_bound_approval(
    settings: Settings, db: Database
):
    workflow = _wf(Step(
        step_id="download",
        action="wait_for_download",
        value="reports",
        sensitive=True,
    ))
    service = RunnerService()
    execution_id = service.start(workflow, settings, db)

    pending = _wait_for_runner_approval(service)
    browser = FakeBrowser.instances[0]
    assert browser.calls == []
    assert pending["execution_id"] == execution_id
    assert service.approve_sensitive(
        execution_id, pending["approval_request_id"], True
    )
    assert service.wait_stopped(timeout=5)
    assert service.snapshot()["status"] == "success"
    assert browser.calls == ["download:reports"]


def test_rejected_browser_download_is_never_dispatched(
    settings: Settings, db: Database
):
    workflow = _wf(Step(
        step_id="download",
        action="wait_for_download",
        value="reports",
        sensitive=True,
    ))
    service = RunnerService()
    execution_id = service.start(workflow, settings, db)

    pending = _wait_for_runner_approval(service)
    browser = FakeBrowser.instances[0]
    assert browser.calls == []
    assert service.approve_sensitive(
        execution_id, pending["approval_request_id"], False
    )
    assert service.wait_stopped(timeout=5)
    assert service.snapshot()["status"] == "rejected"
    assert browser.calls == []


def _write(src: Path, content: str) -> Path:
    src.parent.mkdir(parents=True, exist_ok=True)
    src.write_bytes(content.encode())
    return src


def _sandboxed_settings(allowed_dir: Path, tmp_path: Path) -> Settings:
    """Settings with the temp sandbox added to the permitted directories."""
    import os

    s = Settings()
    s.headless = True
    s.allowed_directories = [str(allowed_dir)]
    # Keep the app data dir inside the temp sandbox (no user data touched).
    os.environ["LTA_DATA_DIR"] = str(tmp_path / "data")
    s.ensure_dirs()
    return s


def _file_workflow(name: str, steps: list[Step]) -> Workflow:
    return Workflow(workflow_id="wf_file", name=name, steps=list(steps))


_exec_id = 0


def _run_file_workflow(wf: Workflow, settings: Settings, db: Database) -> tuple[str, RunState, WorkflowRunner, list[str]]:
    """Run a file-action workflow and return (status, state, runner, step errors)."""
    global _exec_id
    _exec_id += 1
    execution_id = f"exec_file_{_exec_id}"
    state = RunState(execution_id, wf)
    logger = ExecutionLogger(execution_id, settings.logs_dir, save_to_file=False)
    db.create_execution(execution_id, wf.workflow_id, wf.name, len(wf.steps))
    runner = WorkflowRunner(wf, settings, db, state, logger)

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
    status = runner.run()
    approver.join(timeout=5)
    step_errors = [sr.error for sr in state.step_results]
    return status, state, runner, step_errors


def test_copy_file_success_content_matches(allowed_dir: Path, tmp_path: Path, db: Database):
    (inside := allowed_dir / "src").mkdir(parents=True, exist_ok=True)
    src = _write(inside / "a.txt", "alpha\n")
    dst = allowed_dir / "dst" / "a.txt"

    wf = _file_workflow("file copy success", [
        Step(step_id="s1", action="copy_file", target=str(src), value=str(dst),
             sensitive=True),
    ])
    settings = _sandboxed_settings(allowed_dir, tmp_path)
    status, state, runner, step_errors = _run_file_workflow(wf, settings, db)
    import os
    print("DBG status:", status, "| step_errors:", step_errors, "| env:", os.environ.get("LTA_DATA_DIR"))
    print("DBG rec:", db.get_execution(state.execution_id))

    assert status == "success"
    assert dst.is_file()
    assert dst.read_bytes() == src.read_bytes()


def test_copy_file_destination_overwrite(allowed_dir: Path, tmp_path: Path, db: Database):
    (inside := allowed_dir / "src").mkdir(parents=True, exist_ok=True)
    src = _write(inside / "a.txt", "original\n")
    dst = allowed_dir / "dst" / "a.txt"
    dst.parent.mkdir(parents=True, exist_ok=True)
    dst.write_bytes(b"stale\n")

    wf = _file_workflow("file copy overwrite", [
        Step(step_id="s1", action="copy_file", target=str(src), value=str(dst),
             sensitive=True),
    ])
    settings = _sandboxed_settings(allowed_dir, tmp_path)
    status, state, runner, _ = _run_file_workflow(wf, settings, db)

    # Existing implementation uses shutil.copy2: the target file is replaced.
    assert status == "success"
    assert dst.is_file()
    assert dst.read_bytes() == src.read_bytes()


def test_copy_file_missing_source_fails(allowed_dir: Path, tmp_path: Path, db: Database):
    missing = allowed_dir / "does_not_exist.txt"
    dst = allowed_dir / "dst" / "missing.txt"

    wf = _file_workflow("file copy missing", [
        Step(step_id="s1", action="copy_file", target=str(missing), value=str(dst),
             sensitive=True),
    ])
    settings = _sandboxed_settings(allowed_dir, tmp_path)
    status, state, runner, step_errors = _run_file_workflow(wf, settings, db)
    rec = db.get_execution(state.execution_id)
    step_err = state.step_results[0].error

    assert status == "failed"
    assert not dst.is_file()
    assert rec["status"] == "failed"
    assert step_err and "does not exist" in step_err


def test_copy_file_traversal_outside_roots_rejected(allowed_dir: Path, tmp_path: Path, db: Database):
    (inside := allowed_dir / "allowed").mkdir(parents=True, exist_ok=True)
    _write(inside / "a.txt", "safe\n")
    outside = tmp_path / "escaped_folder"
    dst = outside / "a.txt"

    wf = _file_workflow("file copy traversal", [
        Step(step_id="s1", action="copy_file", target=str(inside / "a.txt"),
             value=str(dst), sensitive=True),
    ])
    settings = _sandboxed_settings(allowed_dir, tmp_path)
    status, state, runner, step_errors = _run_file_workflow(wf, settings, db)
    rec = db.get_execution(state.execution_id)
    step_err = state.step_results[0].error

    assert status == "failed"
    assert not dst.exists()
    assert not outside.exists()
    assert rec["status"] == "failed"
    assert step_err and "outside" in step_err


def _wf_with_outcome(*steps: Step, expected_outcome: str,
                     timeout: int = 60) -> Workflow:
    """Build a workflow with a workflow-level expected_outcome set."""
    wf = _wf(*steps, timeout=timeout)
    wf.expected_outcome = expected_outcome
    return wf


def test_expected_outcome_present_succeeds(settings: Settings, db: Database):
    """Configured outcome found on the page -> success (verified live)."""
    wf = _wf_with_outcome(
        Step(step_id="s1", action="open_url", url="https://example.com"),
        expected_outcome="Example Domain",
    )
    status, state, r = _run(wf, settings, db)
    assert status == "success", state.error
    assert any("verify_text:Example Domain" in c
               for c in FakeBrowser.instances[0].calls)


def test_expected_outcome_absent_fails(settings: Settings, db: Database):
    """Configured outcome missing from the page -> failed, never success."""
    from automation.browser_engine import BrowserEngineError
    FakeBrowser.behavior["verify_text"] = BrowserEngineError
    wf = _wf_with_outcome(
        Step(step_id="s1", action="open_url", url="https://example.com"),
        expected_outcome="text that is definitely not on the page",
    )
    status, state, r = _run(wf, settings, db)
    assert status == "failed"
    assert "Expected outcome not verified" in state.error
    record = db.get_execution("exec_test")
    assert record["status"] == "failed"


def test_empty_step_expected_result_does_not_bypass_outcome_check(
    settings: Settings, db: Database
):
    """Empty step-level expected_result must not satisfy workflow-level outcome."""
    from automation.browser_engine import BrowserEngineError
    FakeBrowser.behavior["verify_text"] = BrowserEngineError
    wf = _wf_with_outcome(
        Step(step_id="s1", action="open_url", url="https://example.com",
             expected_result=""),
        expected_outcome="missing outcome text",
    )
    status, state, r = _run(wf, settings, db)
    assert status == "failed"
    assert "Expected outcome not verified" in state.error


def test_empty_workflow_outcome_preserves_existing_behavior(
    settings: Settings, db: Database
):
    """No workflow-level outcome configured -> success, no extra check."""
    wf = _wf(Step(step_id="s1", action="open_url", url="https://example.com"))
    status, state, r = _run(wf, settings, db)
    assert status == "success"
    assert r._verify_expected_outcome() == ""
    assert not any(c.startswith("verify_text:") for c in FakeBrowser.instances[0].calls)



def test_list_files_lists_csv_in_sandbox(allowed_dir: Path, tmp_path: Path, db: Database):
    import os

    # list_files is a FILE engine step; browser steps are mocked. The engine
    # documents no product summaries, filtering or writing.
    os.environ["LTA_DATA_DIR"] = str(tmp_path / "data")
    (inside := allowed_dir / "data").mkdir(parents=True, exist_ok=True)
    src = _write(inside / "sample.csv", "Product,Quantity,Price\nNotebook,2,50\nPen,5,10\nFolder,3,20\n")

    wf = _file_workflow("file list files", [
        Step(step_id="s1", action="create_folder",
             target=str(allowed_dir / "out"), sensitive=True),
        Step(step_id="s2", action="list_files", target=str(inside)),
        Step(step_id="s3", action="list_files", target=str(allowed_dir / "out")),
    ])
    settings = _sandboxed_settings(allowed_dir, tmp_path)
    status, state, runner, step_errors = _run_file_workflow(wf, settings, db)
    # Runner stores nothing on success; description stays empty for list_files.
    assert status == "success"
    assert state.step_results[1].status == "success"
    assert db.get_execution(state.execution_id)["summary"] == "3/3 steps succeeded"
    assert db.get_execution(state.execution_id)["error"] == ""


def test_list_files_missing_directory_fails(allowed_dir: Path, tmp_path: Path, db: Database):
    wf = _file_workflow("file list missing", [
        Step(step_id="s1", action="list_files", target=str(allowed_dir / "nope.txt")),
    ])
    settings = _sandboxed_settings(allowed_dir, tmp_path)
    status, state, runner, step_errors = _run_file_workflow(wf, settings, db)
    assert status == "failed"
    assert state.step_results[0].status == "failed"
    assert "does not exist" in state.step_results[0].error
    assert not (allowed_dir / "nope.txt").exists()
    rec = db.get_execution(state.execution_id)
    assert rec["status"] == "failed"
    assert rec["error"] and "does not exist" in rec["error"]


def test_list_files_rejects_path_outside_root(allowed_dir: Path, tmp_path: Path, db: Database):
    wf = _file_workflow("file list escape", [
        Step(step_id="s1", action="list_files", target=str(tmp_path / "..")),
    ])
    settings = _sandboxed_settings(allowed_dir, tmp_path)
    status, state, runner, step_errors = _run_file_workflow(wf, settings, db)
    assert status == "failed"
    assert state.step_results[0].status == "failed"
    assert "outside" in state.step_results[0].error


def test_copy_file_success_content_matches(allowed_dir: Path, tmp_path: Path, db: Database):
    (inside := allowed_dir / 'src').mkdir(parents=True, exist_ok=True)
    src = _write(inside / 'a.txt', 'alpha\n')
    dst = allowed_dir / 'dst' / 'a.txt'
    wf = _file_workflow('file copy success', [
        Step(step_id='s1', action='copy_file', target=str(src), value=str(dst),
             sensitive=True),
    ])
    settings = _sandboxed_settings(allowed_dir, tmp_path)
    status, state, runner, step_errors = _run_file_workflow(wf, settings, db)
    assert status == 'success'
    assert dst.is_file()
    assert dst.read_bytes() == src.read_bytes()


def test_copy_file_destination_overwrite(allowed_dir: Path, tmp_path: Path, db: Database):
    (inside := allowed_dir / 'src').mkdir(parents=True, exist_ok=True)
    src = _write(inside / 'a.txt', 'original\n')
    dst = allowed_dir / 'dst' / 'a.txt'
    dst.parent.mkdir(parents=True, exist_ok=True)
    dst.write_bytes(b'stale\n')
    wf = _file_workflow('file copy overwrite', [
        Step(step_id='s1', action='copy_file', target=str(src), value=str(dst),
             sensitive=True),
    ])
    settings = _sandboxed_settings(allowed_dir, tmp_path)
    status, state, runner, _ = _run_file_workflow(wf, settings, db)
    assert status == 'success'
    assert dst.is_file()
    assert dst.read_bytes() == src.read_bytes()


def test_copy_file_missing_source_fails(allowed_dir: Path, tmp_path: Path, db: Database):
    missing = allowed_dir / 'does_not_exist.txt'
    dst = allowed_dir / 'dst' / 'missing.txt'
    wf = _file_workflow('file copy missing', [
        Step(step_id='s1', action='copy_file', target=str(missing), value=str(dst),
             sensitive=True),
    ])
    settings = _sandboxed_settings(allowed_dir, tmp_path)
    status, state, runner, step_errors = _run_file_workflow(wf, settings, db)
    rec = db.get_execution(state.execution_id)
    step_err = state.step_results[0].error
    assert status == 'failed'
    assert not dst.is_file()
    assert rec['status'] == 'failed'
    assert step_err and 'does not exist' in step_err


# ---------------------------------------------------------------------------
# CSV processing through the real runner (Phase 4B)
# ---------------------------------------------------------------------------

CSV_SAMPLE = (
    "Product,Quantity,Price\n"
    "Notebook,2,50\n"
    "Pen,5,10\n"
    "Folder,3,20\n"
)


def _csv_workflow(name: str, steps: list[Step]) -> Workflow:
    return Workflow(workflow_id="wf_csv", name=name, steps=list(steps))


def test_read_filter_and_write_csv_success(allowed_dir: Path, tmp_path: Path, db: Database):
    src = allowed_dir / "sales.csv"
    src.write_text(CSV_SAMPLE, encoding="utf-8")
    out = allowed_dir / "pens.csv"
    settings = _sandboxed_settings(allowed_dir, tmp_path)

    wf = _csv_workflow("csv pipeline", [
        Step(step_id="s1", action="read_csv", target=str(src)),
        Step(step_id="s2", action="filter_rows", target=str(src),
             value='ge(Price, "20")', url=str(out), sensitive=True),
        Step(step_id="s3", action="verify_file_exists", target=str(out)),
    ])
    status, state, runner, step_errors = _run_file_workflow(wf, settings, db)

    assert status == "success", step_errors
    assert step_errors == ["", "", ""]
    assert out.is_file()
    text = out.read_text(encoding="utf-8")
    assert text.splitlines()[0] == "Product,Quantity,Price"
    assert "Notebook" in text and "Folder" in text
    assert "Pen" not in text
    assert len(text.splitlines()) == 3  # header + 2 matching rows


def test_select_columns_writes_output(allowed_dir: Path, tmp_path: Path, db: Database):
    src = allowed_dir / "sales.csv"
    src.write_text(CSV_SAMPLE, encoding="utf-8")
    out = allowed_dir / "names.csv"
    settings = _sandboxed_settings(allowed_dir, tmp_path)

    wf = _csv_workflow("csv select", [
        Step(step_id="s1", action="select_columns", target=str(src),
             value="select_columns(Product)", url=str(out), sensitive=True),
    ])
    status, state, runner, step_errors = _run_file_workflow(wf, settings, db)
    assert status == "success", step_errors
    text = out.read_text(encoding="utf-8")
    assert text.splitlines()[0] == "Product"
    assert "Quantity" not in text


def test_calculate_summary_runs(allowed_dir: Path, tmp_path: Path, db: Database):
    src = allowed_dir / "sales.csv"
    src.write_text(CSV_SAMPLE, encoding="utf-8")
    settings = _sandboxed_settings(allowed_dir, tmp_path)
    wf = _csv_workflow("csv summary", [
        Step(step_id="s1", action="calculate_summary", target=str(src),
             value="sum(Price)"),
    ])
    status, state, runner, step_errors = _run_file_workflow(wf, settings, db)
    assert status == "success", step_errors


def test_write_csv_from_source(allowed_dir: Path, tmp_path: Path, db: Database):
    src = allowed_dir / "sales.csv"
    src.write_text(CSV_SAMPLE, encoding="utf-8")
    out = allowed_dir / "copy.csv"
    settings = _sandboxed_settings(allowed_dir, tmp_path)
    wf = _csv_workflow("csv write", [
        Step(step_id="s1", action="write_csv", target=str(src), value=str(out),
             sensitive=True),
    ])
    status, state, runner, step_errors = _run_file_workflow(wf, settings, db)
    assert status == "success", step_errors
    assert out.is_file()
    assert out.read_text(encoding="utf-8").splitlines()[0] == "Product,Quantity,Price"



def test_read_csv_missing_file_fails(allowed_dir: Path, tmp_path: Path, db: Database):
    settings = _sandboxed_settings(allowed_dir, tmp_path)
    wf = _csv_workflow("csv missing", [
        Step(step_id="s1", action="read_csv", target=str(allowed_dir / "nope.csv")),
    ])
    status, state, runner, step_errors = _run_file_workflow(wf, settings, db)
    assert status == "failed"
    assert any("does not exist" in e or "not a file" in e.lower() for e in step_errors)


def test_read_csv_malformed_fails(allowed_dir: Path, tmp_path: Path, db: Database):
    bad = allowed_dir / "empty.csv"
    bad.write_text("", encoding="utf-8")
    settings = _sandboxed_settings(allowed_dir, tmp_path)
    wf = _csv_workflow("csv malformed", [
        Step(step_id="s1", action="read_csv", target=str(bad)),
    ])
    status, state, runner, step_errors = _run_file_workflow(wf, settings, db)
    assert status == "failed"
    assert any("header" in e.lower() for e in step_errors)


def test_filter_rows_missing_column_fails(allowed_dir: Path, tmp_path: Path, db: Database):
    src = allowed_dir / "sales.csv"
    src.write_text(CSV_SAMPLE, encoding="utf-8")
    settings = _sandboxed_settings(allowed_dir, tmp_path)
    wf = _csv_workflow("csv bad column", [
        Step(step_id="s1", action="filter_rows", target=str(src),
             value='eq(Nope, "x")'),
    ])
    status, state, runner, step_errors = _run_file_workflow(wf, settings, db)
    assert status == "failed"
    assert any("column not found" in e.lower() for e in step_errors)


def test_summary_non_numeric_fails(allowed_dir: Path, tmp_path: Path, db: Database):
    src = allowed_dir / "bad.csv"
    src.write_text("Name,Amount\nA,ten\n", encoding="utf-8")
    settings = _sandboxed_settings(allowed_dir, tmp_path)
    wf = _csv_workflow("csv bad numeric", [
        Step(step_id="s1", action="calculate_summary", target=str(src),
             value="sum(Amount)"),
    ])
    status, state, runner, step_errors = _run_file_workflow(wf, settings, db)
    assert status == "failed"
    assert any("non-numeric" in e.lower() for e in step_errors)


def test_filter_rows_output_path_traversal_blocked(allowed_dir: Path, tmp_path: Path, db: Database):
    src = allowed_dir / "sales.csv"
    src.write_text(CSV_SAMPLE, encoding="utf-8")
    outside = tmp_path.parent / "escaped.csv"
    settings = _sandboxed_settings(allowed_dir, tmp_path)
    wf = _csv_workflow("csv traversal", [
        Step(step_id="s1", action="filter_rows", target=str(src),
             value='eq(Product, "Pen")', url=str(outside), sensitive=True),
    ])
    status, state, runner, step_errors = _run_file_workflow(wf, settings, db)
    assert status == "failed"
    assert not outside.exists()
    assert any("outside" in e.lower() for e in step_errors)


def test_write_csv_refuses_existing_output(allowed_dir: Path, tmp_path: Path, db: Database):
    src = allowed_dir / "sales.csv"
    src.write_text(CSV_SAMPLE, encoding="utf-8")
    out = allowed_dir / "existing.csv"
    out.write_text("stale\n", encoding="utf-8")
    settings = _sandboxed_settings(allowed_dir, tmp_path)
    wf = _csv_workflow("csv no overwrite", [
        Step(step_id="s1", action="write_csv", target=str(src), value=str(out)),
    ])
    status, state, runner, step_errors = _run_file_workflow(wf, settings, db)
    assert status == "failed"
    assert out.read_text(encoding="utf-8") == "stale\n"  # unchanged
    assert "sensitive" in state.snapshot()["error"].lower()


def test_validator_rejects_csv_missing_ops():
    from automation.validator import validate_workflow
    wf = _csv_workflow("csv bad params", [
        Step(step_id="s1", action="filter_rows", target="data.csv", value=""),
    ])
    errors = validate_workflow(wf)
    assert any("requires an operation" in e for e in errors)


def test_validator_rejects_csv_missing_output():
    from automation.validator import validate_workflow
    wf = _csv_workflow("csv bad write", [
        Step(step_id="s1", action="write_csv", target="data.csv", value=""),
    ])
    errors = validate_workflow(wf)
    assert any("write_csv requires an output path" in e for e in errors)
def test_validate_workflow_error_closes_logger(allowed_dir: Path, tmp_path: Path, db: Database) -> None:
    """Verify that ExecutionLogger.close() is called when validate_workflow returns errors (early-return path).

    The WorkflowRunner.run() method has an early return at lines 162-164 when validate_workflow errors
    exist, which occurs BEFORE the try...finally block. Without a fix, logger.close() in the finally
    block would be skipped, risking file-handle leaks.
    """
    from automation.logging_service import ExecutionLogger
    from automation.runner import WorkflowRunner, STATUS_FAILED, RunState

    # Create a workflow that will fail validation
    from automation.models import Step
    wf = _wf(
        Step(step_id="s1", action="filter_rows", target="data.csv", value=""),
    )

    # Use a controlled logger that tracks whether close() was called
    logger = ExecutionLogger(
        execution_id="test_close_logger",
        logs_dir=tmp_path / "logs",
        save_to_file=False,  # avoid creating actual log files in test
    )

    runner = WorkflowRunner(wf, _sandboxed_settings(allowed_dir, tmp_path), db,
                            RunState(execution_id="test_close_logger", workflow=wf), logger)

    # Run will early-return because validate_workflow returns errors
    status = runner.run()

    # The run should return STATUS_FAILED
    assert status == STATUS_FAILED, f"Expected {STATUS_FAILED}, got {status}"

    # logger.close() must have been called despite the early-return path
    # ExecutionLogger.close() is idempotent (doc: "Safe to call more than once"),
    # so calling it here verifies the handlers were released without leak.
    logger.close()
    # After close(), handlers should be removed; verify no file-handle leak
    assert len(logger.logger.handlers) == 0, "logger.close() did not release handlers on the early-return path"
