"""Tests for converting captured actions into workflows."""

from __future__ import annotations

from automation.database import Database
from automation.generator import _stable_id, build_parse_result, generate_locator
from automation.recorder import CapturedAction
from automation.validator import validate_workflow


def cap(**kwargs) -> CapturedAction:
    defaults = {"action_id": "a1", "kind": "click", "selector_count": 1}
    defaults.update(kwargs)
    return CapturedAction(**defaults)


# ---------------------------------------------------------------------------
# Locator strategies
# ---------------------------------------------------------------------------

def test_locator_prefers_role_then_label_then_placeholder():
    assert generate_locator(cap(role="button", accessible_name="Save"))[0] == \
        'role=button[name="Save"]'
    assert generate_locator(cap(tag="INPUT", label="Email"))[0] == 'label="Email"'
    assert generate_locator(cap(tag="INPUT", placeholder="Search…"))[0] == \
        'placeholder="Search…"'
    assert generate_locator(cap(testid="submit-btn"))[0] == "testid=submit-btn"
    assert generate_locator(cap(tag="INPUT", name_attr="username"))[0] == \
        "name=username"
    assert generate_locator(cap(tag="A", text="More info…", element_id=""))[0] == \
        'text="More info…"'


def test_locator_uses_stable_id_only_when_stable():
    assert generate_locator(cap(element_id="main-content"))[0] == "css=#main-content"
    # Generated-looking ids are rejected -> falls through -> no locator.
    for bad in ("react-root-42", "headlessui-menu-item-7", "ember123", "x" * 50,
                "item20260101", ":r3:"):
        assert not _stable_id(bad), bad
    locator, reason = generate_locator(cap(tag="SPAN", element_id="ember123"))
    assert locator == ""
    assert reason


def test_no_invented_locator():
    locator, reason = generate_locator(cap(tag="DIV"))
    assert locator == ""
    assert "manually" in reason


def test_ambiguous_identifier_is_flagged():
    locator, reason = generate_locator(cap(role="button", accessible_name="OK",
                                           selector_count=3))
    assert locator == 'role=button[name="OK"]'
    assert reason  # flagged for manual review


# ---------------------------------------------------------------------------
# Workflow generation
# ---------------------------------------------------------------------------

def test_full_mapping_to_existing_actions():
    actions = [
        cap(kind="navigate", page_url="https://x.example/form"),
        cap(kind="click", role="button", accessible_name="Submit"),
        cap(kind="fill", tag="INPUT", label="Email", value="a@b.c",
            value_recorded=True),
        cap(kind="select", tag="SELECT", role="combobox", accessible_name="Color",
            value="blue"),
        cap(kind="check", tag="INPUT", role="checkbox", accessible_name="Agree"),
        cap(kind="uncheck", tag="INPUT", role="checkbox", accessible_name="News"),
        cap(kind="download", text="report.pdf"),
    ]
    result = build_parse_result(actions, "Flow", "desc")
    wf = result.workflow
    assert [s.action for s in wf.steps] == [
        "open_url", "click", "fill", "select_option", "check", "uncheck",
        "wait_for_download",
    ]
    assert wf.steps[2].value == "a@b.c"
    assert wf.steps[3].value == "blue"
    assert "report.pdf" in wf.steps[6].description
    assert validate_workflow(wf) == []
    assert not result.has_blocking_issues


def test_withheld_value_marks_manual():
    result = build_parse_result(
        [cap(kind="fill", tag="INPUT", label="Email", value="",
             value_recorded=False)],
        "Flow", "",
    )
    step = result.workflow.steps[0]
    assert step.requires_manual
    assert any("value" in i.message.lower() for i in result.issues)


def test_sensitive_fill_is_flagged_and_masked():
    result = build_parse_result(
        [cap(kind="fill", tag="INPUT", label="Password", input_type="password",
             sensitive=True, value="", value_recorded=False)],
        "Login", "",
    )
    step = result.workflow.steps[0]
    assert step.sensitive and step.requires_manual
    assert step.value == ""
    assert validate_workflow(result.workflow)  # blocked until reviewed


def test_dangerous_navigation_becomes_manual():
    result = build_parse_result(
        [cap(kind="navigate", page_url="file:///etc/passwd")], "Bad", ""
    )
    step = result.workflow.steps[0]
    assert step.requires_manual
    assert any("not allowed" in i.message for i in result.issues)


def test_submit_with_submitter_becomes_click():
    result = build_parse_result(
        [cap(kind="submit", tag="INPUT", role="button", accessible_name="Send",
             has_submitter=True)],
        "Form", "",
    )
    step = result.workflow.steps[0]
    assert step.action == "click"
    assert step.target == 'role=button[name="Send"]'
    assert validate_workflow(result.workflow) == []


def test_submit_without_submitter_is_manual():
    result = build_parse_result(
        [cap(kind="submit", tag="FORM", role="", accessible_name="",
             has_submitter=False)],
        "Form", "",
    )
    step = result.workflow.steps[0]
    assert step.requires_manual
    assert any("submit button" in i.message for i in result.issues)


def test_target_blank_link_flagged_for_review():
    result = build_parse_result(
        [cap(kind="click", tag="A", role="link", accessible_name="Help",
             target_blank=True)],
        "Flow", "",
    )
    step = result.workflow.steps[0]
    assert step.action == "click"
    assert step.requires_manual
    assert any("new tab" in i.message for i in result.issues)


def test_empty_capture_reports_issue():
    result = build_parse_result([], "Empty", "")
    assert result.workflow.steps == []
    assert result.has_blocking_issues


def test_annotation_flows_into_description():
    actions = [cap(kind="click", role="button", accessible_name="Pay",
                   annotation="confirm the amount first")]
    wf = build_parse_result(actions, "Shop", "").workflow
    assert "confirm the amount first" in wf.steps[0].description


def test_generated_workflow_roundtrips_through_database(db: Database):
    actions = [
        cap(kind="navigate", page_url="https://x.example/"),
        cap(kind="click", role="link", accessible_name="Reports"),
    ]
    wf = build_parse_result(actions, "Recorded flow", "demo").workflow
    assert validate_workflow(wf) == []
    db.save_workflow(wf)
    loaded = db.get_workflow(wf.workflow_id)
    assert loaded is not None
    assert [s.action for s in loaded.steps] == ["open_url", "click"]
    assert loaded.steps[1].target == 'role=link[name="Reports"]'


def test_recorded_workflow_runs_on_existing_runner(settings, db, monkeypatch):
    """Compatibility: a generated workflow executes on the existing engine."""
    import automation.runner as runner_mod
    from automation.runner import WorkflowRunner
    from automation.logging_service import ExecutionLogger

    class FakeBrowser:
        def __init__(self, s, stop_event, execution_id="e"):
            self.calls = []
            self.stop_event = stop_event

        def start(self):
            pass

        def close(self):
            pass

        def open_url(self, url, t):
            self.calls.append(url)

        def click(self, target, t):
            self.calls.append(target)

        def fill(self, target, value, t):
            self.calls.append((target, value))

    monkeypatch.setattr(runner_mod, "BrowserEngine", FakeBrowser)
    actions = [
        cap(kind="navigate", page_url="https://x.example/start"),
        cap(kind="click", role="button", accessible_name="Go"),
        cap(kind="fill", tag="INPUT", label="Email", value="a@b.c",
            value_recorded=True),
    ]
    wf = build_parse_result(actions, "Compat", "").workflow
    assert validate_workflow(wf) == []

    state = runner_mod.RunState("exec_compat", wf)
    logger = ExecutionLogger("exec_compat", settings.logs_dir, save_to_file=False)
    db.create_execution("exec_compat", wf.workflow_id, wf.name, len(wf.steps))
    runner = WorkflowRunner(wf, settings, db, state, logger)
    import threading
    outcomes: list[str] = []
    thread = threading.Thread(target=lambda: outcomes.append(runner.run()), daemon=True)
    thread.start()
    import time
    deadline = time.monotonic() + 30
    approvals = 0
    while thread.is_alive() and time.monotonic() < deadline:
        snapshot = state.snapshot()
        if snapshot["status"] == "awaiting_approval":
            approvals += 1
            state.give_approval(snapshot["execution_id"],
                                snapshot["approval_request_id"], True)
        thread.join(timeout=0.05)
    assert not thread.is_alive(), "Generated workflow did not finish."
    assert outcomes and outcomes[0] == "success"
    assert approvals >= 1
    assert db.get_execution("exec_compat")["status"] == "success"
    assert db.get_execution("exec_compat")["status"] == "success"

