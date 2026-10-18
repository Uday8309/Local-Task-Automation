"""Tests for workflow/step validation and URL/selector safety."""

from __future__ import annotations

from automation.models import Step, Workflow
from automation.validator import (
    is_workflow_runnable,
    summarize_actions,
    validate_selector,
    validate_step,
    validate_url,
    validate_workflow,
)


def _wf(*steps: Step) -> Workflow:
    return Workflow(workflow_id="wf_t", name="Test", steps=list(steps))


def test_valid_url_accepted():
    assert validate_url("https://example.com/path")[0] is True
    assert validate_url("http://localhost:8080")[0] is True


def test_dangerous_schemes_blocked():
    for bad in (
        "file:///etc/passwd",
        "javascript:alert(1)",
        "data:text/html,<script>",
        "vbscript:msgbox",
        "ftp://example.com",
        "",
        "not a url",
    ):
        ok, reason = validate_url(bad)
        assert ok is False, f"{bad} should be rejected"
        assert reason


def test_unknown_action_rejected():
    step = Step(step_id="s1", action="run_shell_command", target="rm -rf /")
    errors = validate_step(step)
    assert any("unknown action" in e for e in errors)


def test_fill_requires_value():
    step = Step(step_id="s1", action="fill", target='label="Email"')
    assert any("value" in e for e in validate_step(step))


def test_manual_step_blocks_execution():
    step = Step(step_id="s1", action="click", target="", requires_manual=True)
    wf = _wf(step)
    assert not is_workflow_runnable(wf)
    assert any("manual" in e for e in validate_workflow(wf))


def test_empty_workflow_invalid():
    wf = Workflow(workflow_id="wf", name="Empty")
    errors = validate_workflow(wf)
    assert any("no steps" in e for e in errors)


def test_missing_name_invalid():
    wf = Workflow(workflow_id="wf", name="  ")
    assert any("name" in e.lower() for e in validate_workflow(wf))


def test_open_url_requires_valid_url():
    step = Step(step_id="s1", action="open_url", url="file:///tmp")
    assert validate_step(step)


def test_selector_validation():
    assert validate_selector('role=button[name="Save"]')[0] is True
    assert validate_selector("css=#main")[0] is True
    assert validate_selector("#main")[0] is True
    assert validate_selector("")[0] is False
    assert validate_selector("role=")[0] is False


def test_gap_cases_targeted_to_validator_semantics():
    from automation.models import Step

    # verify_text: target-only acceptance (validator accepts value OR target)
    assert validate_step(Step(step_id="s1", action="verify_text",
                              target='role="heading"')) == []

    # verify_url: text-fragment value acceptance (validator accepts value)
    assert validate_step(Step(step_id="s2", action="verify_url",
                              value="example")) == []

    # Out-of-range desktop coordinates rejection (validate_desktop_step)
    bad_coords = Step(step_id="s3", action="desktop_move",
                      target="10001,10001", retry_count=0)
    assert any("outside the allowed range" in e for e in validate_step(bad_coords))

    # Sensitive desktop_type content rejection (validate_desktop_step)
    sensitive = Step(step_id="s4", action="desktop_type",
                     value="password", description="type password")
    assert any("desktop typing must never handle sensitive" in e for e in validate_step(sensitive))


def test_file_action_requires_paths():
    step = Step(step_id="s1", action="copy_file", target="a.txt")
    assert any("destination" in e for e in validate_step(step))


def test_duplicate_step_ids_rejected():
    wf = _wf(
        Step(step_id="dup", action="take_screenshot"),
        Step(step_id="dup", action="take_screenshot"),
    )
    assert any("Duplicate" in e for e in validate_workflow(wf))


def test_negative_timeout_rejected():
    step = Step(step_id="s1", action="take_screenshot", timeout=0)
    assert any("timeout" in e for e in validate_step(step))


def test_summarize_actions_shape():
    wf = _wf(Step(step_id="s1", action="open_url", url="https://x.example"))
    summary = summarize_actions(wf)
    assert summary[0]["action"] == "open_url"
    assert "sensitive" in summary[0]
