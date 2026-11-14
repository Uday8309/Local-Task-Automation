"""Tests for workflow/step validation and URL/selector safety."""

from __future__ import annotations

import pytest

from automation.models import Step, Workflow
from automation.validator import (
    classify_step_risk,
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


@pytest.mark.parametrize(
    "step",
    [
        Step(step_id="browser", action="click", target="role=button[name=Continue]"),
        Step(step_id="file", action="copy_file", target="source.txt", value="copy.txt"),
        Step(step_id="csv", action="write_csv", target="source.csv", value="output.csv"),
        Step(step_id="desktop", action="desktop_click", target="10,20",
             retry_count=0),
    ],
)
def test_risky_actions_require_sensitive_flag(step):
    errors = validate_step(step)
    assert any("mark this step sensitive" in error for error in errors)
    assert classify_step_risk(step)

    step.sensitive = True
    assert not any("mark this step sensitive" in error
                   for error in validate_step(step))


def test_ordinary_navigation_does_not_require_approval():
    step = Step(
        step_id="navigation",
        action="open_url",
        url="https://example.com/reports/monthly",
        description="Open the report page",
    )
    assert classify_step_risk(step) == ""
    assert validate_step(step) == []


@pytest.mark.parametrize(
    "url",
    [
        "https://example.com/checkout",
        "https://example.com/api/orders/submit",
        "https://example.com/api/action?operation=delete&id=12",
        "https://example.com/%75pdate/profile",
        "https://example.com/%2575pdate/profile",
        "https://example.com/UpDaTe/profile",
        "https://example.com/delete-account",
        "https://example.com/reports?act%69on=REFUND",
        "https://example.com/#/%2570urchase/confirm",
        "https://checkout.example.com/",
        "https://update.example.com/",
        "https://cancel.example.com/",
        "https://example.com/#/profile/edit",
        "https://example.com/api/delete_account",
    ],
)
def test_state_changing_navigation_requires_sensitive_flag(url):
    step = Step(step_id="navigation", action="open_url", url=url)
    assert classify_step_risk(step)
    assert any("mark this step sensitive" in error for error in validate_step(step))

    step.sensitive = True
    assert not any("mark this step sensitive" in error for error in validate_step(step))


def test_excessively_encoded_navigation_fails_closed_for_risk():
    step = Step(
        step_id="navigation",
        action="open_url",
        url="https://example.com/" + "%2525252575pdate",
    )
    assert classify_step_risk(step)


def test_create_folder_requires_sensitive_flag():
    step = Step(step_id="folder", action="create_folder", target="reports")
    assert classify_step_risk(step)
    assert any("mark this step sensitive" in error for error in validate_step(step))

    step.sensitive = True
    assert not any("mark this step sensitive" in error for error in validate_step(step))


def test_csv_transform_with_output_requires_sensitive_flag():
    step = Step(
        step_id="csv-output",
        action="filter_rows",
        target="source.csv",
        value="eq(status, ready)",
        url="filtered.csv",
    )
    assert any("mark this step sensitive" in error for error in validate_step(step))


@pytest.mark.parametrize(
    "step",
    [
        Step(step_id="fill", action="fill", target="label=Name", value="Alex"),
        Step(step_id="select", action="select_option", target="label=Color",
             value="blue"),
        Step(step_id="check", action="check", target="label=Agree"),
        Step(step_id="uncheck", action="uncheck", target="label=Agree"),
        Step(step_id="download", action="wait_for_download"),
        Step(step_id="move", action="move_file", target="a.txt", value="b.txt"),
        Step(step_id="rename", action="rename_file", target="a.txt", value="b.txt"),
        Step(step_id="select-output", action="select_columns", target="a.csv",
             value="select_columns(Name)", url="names.csv"),
        Step(step_id="double-click", action="desktop_double_click", target="1,1",
             retry_count=0),
        Step(step_id="type", action="desktop_type", value="hello", retry_count=0),
        Step(step_id="press", action="desktop_press", value="enter", retry_count=0),
    ],
)
def test_mutating_action_families_require_sensitive_flag(step):
    assert classify_step_risk(step)
    assert any("mark this step sensitive" in error for error in validate_step(step))


def test_sensitive_language_is_classified_across_step_fields():
    step = Step(
        step_id="url",
        action="open_url",
        url="https://example.com/checkout",
    )
    assert classify_step_risk(step)
    assert any("mark this step sensitive" in error for error in validate_step(step))


def test_low_risk_read_only_actions_remain_valid():
    workflow = _wf(
        Step(step_id="open", action="open_url", url="https://example.com"),
        Step(step_id="verify", action="verify_text", value="Welcome"),
        Step(step_id="list", action="list_files", target="reports"),
        Step(step_id="read", action="read_csv", target="reports/input.csv"),
    )
    assert validate_workflow(workflow) == []


def test_risk_policy_has_an_explicit_case_for_every_supported_action():
    from automation.models import ALLOWED_ACTIONS

    examples = {
        "open_url": Step(step_id="s", action="open_url",
                         url="https://example.com/page"),
        "click": Step(step_id="s", action="click", target="role=button"),
        "fill": Step(step_id="s", action="fill", target="role=textbox", value="x"),
        "select_option": Step(step_id="s", action="select_option",
                              target="role=combobox", value="x"),
        "check": Step(step_id="s", action="check", target="role=checkbox"),
        "uncheck": Step(step_id="s", action="uncheck", target="role=checkbox"),
        "wait_for_element": Step(step_id="s", action="wait_for_element",
                                 target="role=button"),
        "wait_for_download": Step(step_id="s", action="wait_for_download"),
        "take_screenshot": Step(step_id="s", action="take_screenshot"),
        "verify_text": Step(step_id="s", action="verify_text", value="ready"),
        "verify_url": Step(step_id="s", action="verify_url", value="/reports"),
        "extract_text": Step(step_id="s", action="extract_text",
                             target="role=heading", value="title"),
        "create_folder": Step(step_id="s", action="create_folder", target="reports"),
        "list_files": Step(step_id="s", action="list_files", target="reports"),
        "copy_file": Step(step_id="s", action="copy_file", target="a", value="b"),
        "move_file": Step(step_id="s", action="move_file", target="a", value="b"),
        "rename_file": Step(step_id="s", action="rename_file", target="a", value="b"),
        "verify_file_exists": Step(step_id="s", action="verify_file_exists", target="a"),
        "read_csv": Step(step_id="s", action="read_csv", target="a.csv"),
        "filter_rows": Step(step_id="s", action="filter_rows", target="a.csv",
                            value="eq(status, ready)"),
        "select_columns": Step(step_id="s", action="select_columns", target="a.csv",
                               value="select_columns(name)"),
        "calculate_summary": Step(step_id="s", action="calculate_summary",
                                  target="a.csv", value="sum(amount)"),
        "write_csv": Step(step_id="s", action="write_csv", target="a.csv", value="b.csv"),
        "desktop_move": Step(step_id="s", action="desktop_move", target="10,10",
                             retry_count=0),
        "desktop_click": Step(step_id="s", action="desktop_click", target="10,10",
                              retry_count=0),
        "desktop_double_click": Step(step_id="s", action="desktop_double_click",
                                     target="10,10", retry_count=0),
        "desktop_type": Step(step_id="s", action="desktop_type", value="hello",
                             retry_count=0),
        "desktop_press": Step(step_id="s", action="desktop_press", value="enter",
                              retry_count=0),
        "desktop_wait": Step(step_id="s", action="desktop_wait", value="1",
                             retry_count=0),
        "desktop_screenshot": Step(step_id="s", action="desktop_screenshot",
                                   retry_count=0),
        "desktop_verify_window": Step(step_id="s", action="desktop_verify_window",
                                      target="Editor", retry_count=0),
    }
    risky_actions = {
        "click", "fill", "select_option", "check", "uncheck",
        "wait_for_download", "create_folder", "copy_file", "move_file",
        "rename_file", "filter_rows", "select_columns", "write_csv",
        "desktop_click", "desktop_double_click", "desktop_type", "desktop_press",
    }

    assert set(examples) == set(ALLOWED_ACTIONS)
    for action, step in examples.items():
        if action in ("filter_rows", "select_columns"):
            assert classify_step_risk(step) == ""
            step.url = "output.csv"
        if action in risky_actions:
            assert classify_step_risk(step), action
            assert any("mark this step sensitive" in error
                       for error in validate_step(step)), action
            step.sensitive = True
            assert not any("mark this step sensitive" in error
                           for error in validate_step(step)), action
        else:
            assert classify_step_risk(step) == "", action
            assert validate_step(step) == [], action


def test_edited_workflow_is_reclassified_before_it_can_run():
    workflow = _wf(
        Step(step_id="step", action="verify_text", value="Saved"),
    )
    assert validate_workflow(workflow) == []

    workflow.steps[0].action = "click"
    workflow.steps[0].target = "role=button[name=Continue]"
    errors = validate_workflow(workflow)
    assert any("mark this step sensitive" in error for error in errors)
