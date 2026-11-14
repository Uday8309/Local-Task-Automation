"""Real-browser reliability tests against the local test website.

These run a headless Chromium against tests/local_site.py - no external
network, no accounts, no destructive actions. Each scenario maps to a
Phase E2 requirement (navigation, forms, delayed/missing elements, slow
responses, downloads, invalid input, changed selectors, popups,
cancellation, repeated execution, Teach compatibility).
"""

from __future__ import annotations

import threading
import time
from typing import Generator

import pytest

import automation.runner as runner_mod
from automation.browser_engine import BrowserEngineError
from automation.logging_service import ExecutionLogger
from automation.models import Step, Workflow
from automation.runner import WorkflowRunner
from tests.local_site import LocalSite


@pytest.fixture(scope="module")
def site() -> Generator[LocalSite, None, None]:
    """One local website instance for the whole module."""
    instance = LocalSite.start()
    yield instance
    instance.stop()


@pytest.fixture()
def browser_settings(settings):
    """Settings tuned for automated browser tests (headless, short waits)."""
    settings.headless = True
    settings.timeout_seconds = 10
    settings.workflow_timeout_seconds = 120
    settings.capture_screenshots = True
    return settings


def _wf(name: str, *steps: Step, timeout: int = 120) -> Workflow:
    return Workflow(workflow_id=f"wf_{name}", name=name, steps=list(steps),
                    timeout=timeout)


def _execute(workflow, settings, db, execution_id):
    """Run a workflow synchronously with the real engine and report."""
    state = runner_mod.RunState(execution_id, workflow)
    logger = ExecutionLogger(execution_id, settings.logs_dir, save_to_file=False)
    logger.on_line = state.append_log
    db.create_execution(execution_id, workflow.workflow_id, workflow.name,
                        len(workflow.steps))
    runner = WorkflowRunner(workflow, settings, db, state, logger)
    return runner.run(), state


def _execute_with_approval(workflow, settings, db, execution_id, approvals):
    """Run a workflow and approve each action-gated step as a test operator."""
    state = runner_mod.RunState(execution_id, workflow)
    logger = ExecutionLogger(execution_id, settings.logs_dir, save_to_file=False)
    logger.on_line = state.append_log
    db.create_execution(execution_id, workflow.workflow_id, workflow.name,
                        len(workflow.steps))
    runner = WorkflowRunner(workflow, settings, db, state, logger)
    outcomes = []
    thread = threading.Thread(target=lambda: outcomes.append(runner.run()), daemon=True)
    thread.start()
    deadline = time.monotonic() + 60
    while thread.is_alive() and time.monotonic() < deadline:
        snapshot = state.snapshot()
        if snapshot["status"] == "awaiting_approval":
            approvals["count"] += 1
            state.give_approval(snapshot["execution_id"],
                                snapshot["approval_request_id"], True)
        thread.join(timeout=0.05)
    assert not thread.is_alive(), "Approval-gated workflow did not finish."
    return outcomes[0] if outcomes else state.status, state


# ---------------------------------------------------------------------------
# Normal navigation, forms and verification
# ---------------------------------------------------------------------------
def test_full_form_flow_succeeds(site, browser_settings, db):
    wf = _wf(
        "form_flow",
        Step(step_id="s1", action="open_url", url=site.url("/form"), timeout=20),
        Step(step_id="s2", action="fill", target='label="Full name"',
             value="Ada Lovelace", sensitive=True),
        Step(step_id="s3", action="select_option", target='label="Color"',
             value="blue", sensitive=True),
        Step(step_id="s4", action="check", target='label="I agree to the terms"',
             sensitive=True),
        Step(step_id="s5", action="click", target='role=button[name="Place order"]',
             sensitive=True),
        Step(step_id="s6", action="verify_text", value="Order confirmed successfully",
             timeout=10),
        Step(step_id="s7", action="verify_url", value="/thanks", timeout=5),
    )
    approvals = {"count": 0}
    status, state = _execute_with_approval(wf, browser_settings, db, "exec_form", approvals)
    assert status == "success", state.error
    assert approvals["count"] == 4


def test_invalid_input_verification_step(site, browser_settings, db):
    """Server-side validation message is observed and verified."""
    wf = _wf(
        "invalid_input",
        Step(step_id="s1", action="open_url", url=site.url("/invalid"), timeout=20),
        Step(step_id="s2", action="fill", target='label="Email"', value="not-an-email",
             sensitive=True),
        Step(step_id="s3", action="click", target='role=button[name="Register"]',
             sensitive=True),
        Step(step_id="s4", action="verify_text", value="Error: invalid email",
             timeout=10),
    )
    approvals = {"count": 0}
    status, state = _execute_with_approval(
        wf, browser_settings, db, "exec_invalid", approvals
    )
    assert status == "success", state.error
    assert approvals["count"] == 2


# ---------------------------------------------------------------------------
# Delayed element, missing element, slow responses / timeouts
# ---------------------------------------------------------------------------
def test_delayed_element_is_awaited(site, browser_settings, db):
    wf = _wf(
        "delayed",
        Step(step_id="s1", action="open_url", url=site.url("/delayed"), timeout=20),
        Step(step_id="s2", action="wait_for_element", target="css=#late", timeout=8),
    )
    status, state = _execute(wf, browser_settings, db, "exec_delayed")
    assert status == "success", state.error


def test_missing_element_fails_with_error_and_screenshot(site, browser_settings, db):
    wf = _wf(
        "missing",
        Step(step_id="s1", action="open_url", url=site.url("/missing"), timeout=20),
        Step(step_id="s2", action="wait_for_element", target="css=#never",
             timeout=2, retry_count=0),
    )
    status, state = _execute(wf, browser_settings, db, "exec_missing")
    assert status == "failed"
    assert state.error
    steps = state.step_results
    assert steps[1].status == "failed"
    assert steps[1].screenshot_path  # failure screenshot captured


def test_slow_response_times_out(site, browser_settings, db):
    wf = _wf(
        "slow",
        Step(step_id="s1", action="open_url", url=site.url("/slow?ms=4000"),
             timeout=1, retry_count=0),
    )
    status, state = _execute(wf, browser_settings, db, "exec_slow")
    assert status == "failed"
    assert "Timeout" in state.error or "timed out" in state.error.lower()


# ---------------------------------------------------------------------------
# Downloads: success, failure, verification
# ---------------------------------------------------------------------------
def test_successful_download_saves_and_verifies(site, browser_settings, db):
    wf = _wf(
        "download_ok",
        Step(step_id="s1", action="open_url", url=site.url("/thanks"), timeout=20),
        Step(step_id="s2", action="click", target='role=link[name="Download the report"]',
             sensitive=True),
        Step(step_id="s3", action="wait_for_download", value="reports",
             timeout=15, retry_count=0, sensitive=True),
        Step(step_id="s4", action="verify_file_exists", target="reports/report.csv"),
    )
    approvals = {"count": 0}
    status, state = _execute_with_approval(
        wf, browser_settings, db, "exec_dl_ok", approvals
    )
    assert status == "success", state.error
    assert approvals["count"] == 2
    saved = browser_settings.download_path / "reports" / "report.csv"
    assert saved.exists()
    assert b"month,amount" in saved.read_bytes()


def test_failed_download_reports_failure(site, browser_settings, db):
    wf = _wf(
        "download_bad",
        Step(step_id="s1", action="open_url", url=site.url("/thanks"), timeout=20),
        Step(step_id="s2", action="click", target='role=link[name="Broken download"]',
             sensitive=True),
        Step(step_id="s3", action="wait_for_download", value="broken",
             timeout=10, retry_count=0, sensitive=True),
    )
    approvals = {"count": 0}
    status, state = _execute_with_approval(
        wf, browser_settings, db, "exec_dl_bad", approvals
    )
    # The truncated download must surface as a failure, never as success.
    assert status == "failed"
    assert state.error


# ---------------------------------------------------------------------------
# Changed selectors: accessible roles survive; raw ids do not
# ---------------------------------------------------------------------------
def test_changed_selector_accessible_role_still_works(site, browser_settings, db):
    wf = _wf(
        "changed_ok",
        Step(step_id="s1", action="open_url", url=site.url("/changed"), timeout=20),
        Step(step_id="s2", action="click", target="testid=stable-target", sensitive=True),
        Step(step_id="s3", action="verify_text", value="clicked", timeout=5),
    )
    approvals = {"count": 0}
    status, state = _execute_with_approval(
        wf, browser_settings, db, "exec_changed", approvals
    )
    assert status == "success", state.error
    assert approvals["count"] == 1


def test_changed_selector_raw_id_fails_cleanly(site, browser_settings, db):
    """A stale id-based selector fails with a clear error, not silently."""
    wf = _wf(
        "changed_bad",
        Step(step_id="s1", action="open_url", url=site.url("/changed"), timeout=20),
        Step(step_id="s2", action="click", target="css=#target-does-not-exist",
             timeout=2, retry_count=0, sensitive=True),
    )
    approvals = {"count": 0}
    status, state = _execute_with_approval(
        wf, browser_settings, db, "exec_changed_bad", approvals
    )
    assert status == "failed"
    assert approvals["count"] == 1
    assert "Cannot click" in state.error


# ---------------------------------------------------------------------------
# Unexpected popups do not break the engine (single-page playback)
# ---------------------------------------------------------------------------
def test_popup_click_keeps_main_page_usable(site, browser_settings, db):
    wf = _wf(
        "popup",
        Step(step_id="s1", action="open_url", url=site.url("/popup"), timeout=20),
        Step(step_id="s2", action="click", target="css=#open", timeout=5,
             sensitive=True),
        Step(step_id="s3", action="verify_text", value="Popup page", timeout=5),
    )
    approvals = {"count": 0}
    status, state = _execute_with_approval(
        wf, browser_settings, db, "exec_popup", approvals
    )
    assert status == "success", state.error
    assert approvals["count"] == 1



# ---------------------------------------------------------------------------
# Safe cancellation during a real browser step + resource cleanup
# ---------------------------------------------------------------------------
def test_cancellation_during_run_stops_and_cleans_up(site, browser_settings, db):
    wf = _wf(
        "cancel",
        Step(step_id="s1", action="open_url", url=site.url("/slow?ms=4000"),
             timeout=30),
        Step(step_id="s2", action="wait_for_element", target="css=#marker",
             timeout=20),
    )
    state = runner_mod.RunState("exec_cancel", wf)
    logger = ExecutionLogger("exec_cancel", browser_settings.logs_dir,
                             save_to_file=False)
    logger.on_line = state.append_log
    db.create_execution("exec_cancel", wf.workflow_id, wf.name, len(wf.steps))
    runner = WorkflowRunner(wf, browser_settings, db, state, logger)
    thread = threading.Thread(target=runner.run, daemon=True)
    thread.start()
    time.sleep(1.0)  # let the slow navigation get under way
    runner.stop_event.set()
    thread.join(timeout=30)
    assert not thread.is_alive()
    assert state.status == "stopped"
    assert runner.browser is None or runner.browser._page is None  # closed
    record = db.get_execution("exec_cancel")
    assert record["status"] == "stopped"


# ---------------------------------------------------------------------------
# Repeated real executions and Teach-generated workflow compatibility
# ---------------------------------------------------------------------------
def test_repeated_real_execution(site, browser_settings, db):
    wf = _wf(
        "repeat",
        Step(step_id="s1", action="open_url", url=site.url("/nav2"), timeout=20),
        Step(step_id="s2", action="verify_text", value="You navigated to page 2",
             timeout=5),
    )
    for i in range(2):
        status, state = _execute(wf, browser_settings, db, f"exec_rep{i}")
        assert status == "success", state.error
    assert len(db.list_executions(workflow_id=wf.workflow_id)) == 2


def test_recorded_workflow_replays_on_local_site(site, browser_settings, db):
    """Teach Mode compatibility: a generated workflow runs on the runner."""
    from automation.generator import build_parse_result
    from automation.recorder import CapturedAction
    from automation.validator import validate_workflow

    actions = [
        CapturedAction(action_id="a1", kind="navigate", page_url=site.url("/form")),
        CapturedAction(action_id="a2", kind="fill", role="textbox",
                       accessible_name="Full name", label="Full name",
                       value="Grace Hopper", value_recorded=True, tag="INPUT"),
        CapturedAction(action_id="a3", kind="click", role="button",
                       accessible_name="Place order", tag="BUTTON"),
        CapturedAction(action_id="a4", kind="navigate", page_url=site.url("/thanks")),
    ]
    result = build_parse_result(actions, "Recorded flow", "reliability test")
    workflow = result.workflow
    assert validate_workflow(workflow) == []
    approvals = {"count": 0}
    result, state = _execute_with_approval(
        workflow, browser_settings, db, "exec_recorded", approvals
    )
    assert result == "success", state.error
    assert approvals["count"] >= 1


def test_verify_text_matches_visible_text(site, browser_settings, db):
    wf = _wf(
        "verify_visible",
        Step(step_id="s1", action="open_url", url=site.url("/hidden"), timeout=20),
        Step(step_id="s2", action="verify_text", value="You can see me",
             timeout=5),
    )
    status, state = _execute(wf, browser_settings, db, "exec_verify_visible")
    assert status == "success", state.error


def test_verify_text_rejects_hidden_text(site, browser_settings, db):
    """Text present in the DOM but display:none must NOT verify as shown."""
    wf = _wf(
        "verify_hidden",
        Step(step_id="s1", action="open_url", url=site.url("/hidden"), timeout=20),
        Step(step_id="s2", action="verify_text", value="You cannot see me",
             timeout=5),
    )
    status, state = _execute(wf, browser_settings, db, "exec_verify_hidden")
    assert status == "failed"
    assert "was not found" in state.error


def test_verify_text_ignores_title_only_text(site, browser_settings, db):
    """Page-title text is not body text: it must NOT verify as shown text.

    ``verify_text`` checks visible page content via ``inner_text("body")``;
    there is no title fallback in this implementation, so title-only text
    ("Hidden text" is the <title> of /hidden) must fail rather than pass.
    """
    wf = _wf(
        "verify_title",
        Step(step_id="s1", action="open_url", url=site.url("/hidden"), timeout=20),
        Step(step_id="s2", action="verify_text", value="Hidden text",
             timeout=5),
    )
    status, state = _execute(wf, browser_settings, db, "exec_verify_title")
    assert status == "failed"
    assert "was not found" in state.error
