"""Phase 5 controlled integration tests.

End-to-end verification against the safe local test environment
(tests/local_site.py, 127.0.0.1 only): documentation -> parser -> validator
-> runner -> real headless browser + real sandboxed file engine.

No external network, no accounts, no destructive operations. Desktop
(mouse/keyboard) execution is deliberately NOT exercised here - it is
covered by mocked tests plus the manual-only smoke script
(scripts/desktop_smoke.py), which requires a human at the machine.
"""

from __future__ import annotations

import threading

import time
from typing import Generator

import pytest

import automation.runner as runner_mod
from automation.logging_service import ExecutionLogger
from automation.models import Step, Workflow
from automation.parser import parse_documentation
from automation.runner import WorkflowRunner
from automation.validator import validate_workflow
from tests.local_site import LocalSite


@pytest.fixture(scope="module")
def site() -> Generator[LocalSite, None, None]:
    """One local website instance for the whole module."""
    instance = LocalSite.start()
    yield instance
    instance.stop()


@pytest.fixture()
def e2e_settings(settings, allowed_dir):
    """Settings tuned for automated end-to-end tests."""
    settings.headless = True
    settings.timeout_seconds = 10
    settings.workflow_timeout_seconds = 120
    settings.capture_screenshots = True
    settings.allowed_directories = [str(allowed_dir)]
    return settings


def _execute(workflow, settings, db, execution_id):
    state = runner_mod.RunState(execution_id, workflow)
    logger = ExecutionLogger(execution_id, settings.logs_dir,
                             save_to_file=False)
    logger.on_line = state.append_log
    db.create_execution(execution_id, workflow.workflow_id, workflow.name,
                        len(workflow.steps))
    runner = WorkflowRunner(workflow, settings, db, state, logger)
    return runner.run(), state


# ---------------------------------------------------------------------------
# Documentation -> full run: navigation + verification + download + file ops
# ---------------------------------------------------------------------------
def test_documented_task_runs_end_to_end(site, e2e_settings, db,
                                         allowed_dir):
    """A pasted documented task executes completely through the runner.

    Covers: browser navigation, form fill, expected-result verification,
    download handling, and file operations restricted to a permitted
    directory - all through the parser -> validator -> runner pipeline.
    """
    docs = (
        "Monthly report order\n"
        f'Open the website {site.url("/form")}\n'
        "Verify that the page contains Order form\n"
        'Enter "Ada Lovelace" into the Full name field\n'
        "Select blue from the Color\n"
        "Check the I agree to the terms\n"
        'Click the "Place order" button\n'
        "Verify that the page contains Order confirmed\n"
        'Click the "Download the report" link\n'
        "Wait for download\n"
        "Save the report to reports\n"
        "Verify file exists reports/report.csv\n"
        f"Create folder at {allowed_dir}/inbox\n"
    )
    parsed = parse_documentation("E2E", "end-to-end", docs)
    assert not parsed.has_blocking_issues, [
        (i.line_number, i.message) for i in parsed.issues]
    assert validate_workflow(parsed.workflow) == []

    # The "Place order" click is (correctly) flagged sensitive, so the run
    # pauses for approval - this thread plays the human approver and in the
    # process verifies that the approval gate fires end-to-end.
    import threading

    state = runner_mod.RunState("exec_e2e", parsed.workflow)
    logger = ExecutionLogger("exec_e2e", e2e_settings.logs_dir,
                             save_to_file=False)
    logger.on_line = state.append_log
    db.create_execution("exec_e2e", parsed.workflow.workflow_id,
                        parsed.workflow.name, len(parsed.workflow.steps))
    runner = WorkflowRunner(parsed.workflow, e2e_settings, db, state, logger)

    approvals = {"n": 0}

    def _approve():
        granted = False
        while True:
            snap = state.snapshot()
            if snap["status"] in ("success", "failed", "stopped", "rejected"):
                return
            if snap["status"] == "awaiting_approval":
                approvals["n"] += 1
                assert state.give_approval(
                    snap["execution_id"], snap["approval_request_id"], True
                )
            time.sleep(0.05)

    threading.Thread(target=_approve, daemon=True).start()
    status = runner.run()
    snapshot = state.snapshot()

    assert status == "success", snapshot["error"]
    assert approvals["n"] >= 1             # each gated action was explicitly approved
    assert all(s["status"] == "success" for s in snapshot["steps"])

    import os
    saved = e2e_settings.download_path / "reports" / "report.csv"
    assert saved.exists()                            # download landed
    assert os.path.isdir(str(allowed_dir / "inbox"))  # sandboxed folder ok
    record = db.get_execution("exec_e2e")
    assert record["status"] == "success"


def test_failure_is_reported_accurately_end_to_end(site, e2e_settings, db):
    """A missing element produces a truthful failed status and error text."""
    wf = Workflow(workflow_id="wf_fail", name="fail", timeout=60, steps=[
        Step(step_id="s1", action="open_url", url=site.url("/form")),
        Step(step_id="s2", action="click",
             target='role=button[name="Does Not Exist"]', timeout=5,
             retry_count=0, sensitive=True),
    ])
    import threading
    state = runner_mod.RunState("exec_fail", wf)
    logger = ExecutionLogger("exec_fail", e2e_settings.logs_dir,
                             save_to_file=False)
    logger.on_line = state.append_log
    db.create_execution("exec_fail", wf.workflow_id, wf.name, len(wf.steps))
    runner = WorkflowRunner(wf, e2e_settings, db, state, logger)
    run_result: list[str] = []
    thread = threading.Thread(target=lambda: run_result.append(runner.run()),
                              daemon=True)
    thread.start()
    deadline = time.monotonic() + 20
    while thread.is_alive() and time.monotonic() < deadline:
        approval = state.snapshot()
        if approval["status"] == "awaiting_approval":
            state.give_approval(approval["execution_id"],
                                approval["approval_request_id"], True)
        thread.join(timeout=0.05)
    assert not thread.is_alive(), "Failure-path workflow did not finish."
    assert run_result
    status = run_result[0]
    assert status == "failed"
    snapshot = state.snapshot()
    assert snapshot["steps"][1]["status"] == "failed"
    assert snapshot["steps"][1]["error"]  # a real message, not silent
    assert snapshot["steps"][0]["status"] == "success"
    record = db.get_execution("exec_fail")
    assert record["status"] == "failed"


def test_file_operations_sandboxed_end_to_end(e2e_settings, db,
                                              allowed_dir, tmp_path):
    """File steps work inside the sandbox and are blocked outside it."""
    outside = tmp_path / "outside"
    outside.mkdir()
    # The sandbox roots come from settings: download dir, data dir and the
    # allowed_directories list (set by the e2e_settings fixture).
    wf = Workflow(workflow_id="wf_files", name="files", timeout=60, steps=[
        Step(step_id="s1", action="create_folder",
             target=str(allowed_dir / "inbox"), sensitive=True),
        Step(step_id="s2", action="create_folder",
             target=str(outside / "escape"), sensitive=True),
    ])
    state = runner_mod.RunState("exec_files", wf)
    logger = ExecutionLogger("exec_files", e2e_settings.logs_dir,
                             save_to_file=False)
    logger.on_line = state.append_log
    db.create_execution("exec_files", wf.workflow_id, wf.name, len(wf.steps))
    runner = WorkflowRunner(wf, e2e_settings, db, state, logger)
    run_result: list[str] = []
    import threading
    thread = threading.Thread(target=lambda: run_result.append(runner.run()),
                              daemon=True)
    thread.start()
    import time
    deadline = time.monotonic() + 20
    while thread.is_alive() and time.monotonic() < deadline:
        snapshot = state.snapshot()
        if snapshot["status"] == "awaiting_approval":
            state.give_approval(snapshot["execution_id"],
                                snapshot["approval_request_id"], True)
        thread.join(timeout=0.05)
    assert not thread.is_alive(), "File workflow did not finish."
    status = run_result[0] if run_result else state.status
    assert status == "failed"                       # step 2 blocked
    import os
    assert os.path.isdir(str(allowed_dir / "inbox"))  # step 1 succeeded
    assert not os.path.exists(str(outside / "escape"))  # sandbox held
    err = state.snapshot()["steps"][1]["error"].lower()
    assert "permitted" in err or "allowed" in err


# ---------------------------------------------------------------------------
# Cancellation and timeout through the full runner with a real browser
# ---------------------------------------------------------------------------
def test_cancellation_and_timeout_end_to_end(site, e2e_settings, db):
    """Stop during a slow step -> stopped; short budget -> failed timeout."""
    import threading

    wf_stop = Workflow(workflow_id="wf_c", name="cancel", timeout=60, steps=[
        Step(step_id="s1", action="open_url",
             url=site.url("/slow?ms=4000"), timeout=30),
        Step(step_id="s2", action="wait_for_element", target="css=#marker",
             timeout=20),
    ])
    state = runner_mod.RunState("exec_c", wf_stop)
    logger = ExecutionLogger("exec_c", e2e_settings.logs_dir,
                             save_to_file=False)
    db.create_execution("exec_c", wf_stop.workflow_id, wf_stop.name, 1)
    runner = WorkflowRunner(wf_stop, e2e_settings, db, state, logger)

    def _stop_soon():
        time.sleep(1.0)
        runner.stop_event.set()

    threading.Thread(target=_stop_soon, daemon=True).start()
    status = runner.run()
    assert status == "stopped"

    # A short step-level timeout makes the slow navigation fail accurately.
    wf_to = Workflow(workflow_id="wf_t", name="timeout", timeout=60, steps=[
        Step(step_id="s1", action="open_url",
             url=site.url("/slow?ms=5000"), timeout=2, retry_count=0),
    ])
    status2, state2 = _execute(wf_to, e2e_settings, db, "exec_t")
    assert status2 == "failed"
    assert "timed out" in state2.snapshot()["error"].lower() \
        or "timeout" in state2.snapshot()["error"].lower()
