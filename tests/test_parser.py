"""Tests for the deterministic documentation parser."""

from __future__ import annotations

from automation.parser import parse_documentation
from automation.validator import validate_workflow

VALID_DOC = """# Download the monthly report

Open the website https://example.com/reports
Click the "Download report" button
Wait for download
Save the report to reports
Verify that the page contains "Thank you"
Take a screenshot
Create folder archive
"""


def test_parses_valid_documentation():
    result = parse_documentation("Report", "desc", VALID_DOC)
    actions = [s.action for s in result.workflow.steps]
    assert actions == [
        "open_url",
        "click",
        "wait_for_download",
        "verify_text",
        "take_screenshot",
        "create_folder",
    ]
    assert not [i for i in result.issues if i.severity == "error"]
    assert validate_workflow(result.workflow) == []


def test_download_save_folder_is_attached():
    result = parse_documentation("Report", "", VALID_DOC)
    download_step = next(s for s in result.workflow.steps if s.action == "wait_for_download")
    assert download_step.value == "reports"


def test_ambiguous_click_requires_manual_configuration():
    result = parse_documentation("Amb", "", "Click it\nDo something weird\n")
    assert any(s.requires_manual for s in result.workflow.steps)
    assert result.has_blocking_issues
    assert validate_workflow(result.workflow)  # not runnable


def test_password_field_marked_manual():
    result = parse_documentation(
        "Login", "", 'Fill the password field with "hunter2"\n'
    )
    step = result.workflow.steps[0]
    assert step.requires_manual is True  # never auto-run credential entry


def test_dangerous_url_scheme_rejected():
    result = parse_documentation(
        "Bad", "", "Open the website file:///etc/passwd\n"
    )
    assert any(s.requires_manual for s in result.workflow.steps)
    assert any("scheme" in i.message or "http" in i.message for i in result.issues)


def test_unrecognized_lines_become_warnings():
    result = parse_documentation("X", "", "Have a nice day\nOpen https://a.example\n")
    assert any(i.severity == "warning" for i in result.issues)
    assert any(s.action == "open_url" for s in result.workflow.steps)


def test_yaml_documentation_parses_to_steps():
    yaml_doc = """
name: YAML flow
steps:
  - action: open_url
    url: https://example.com
  - action: verify_text
    value: Hello
expected_outcome: Hello is visible
"""
    result = parse_documentation("Y", "", yaml_doc, filename="flow.yaml")
    assert [s.action for s in result.workflow.steps] == ["open_url", "verify_text"]
    assert result.workflow.expected_outcome == "Hello is visible"
    assert validate_workflow(result.workflow) == []


def test_fill_and_select_parsed():
    doc = (
        'Enter "report@example.com" into the Email field\n'
        'Select "Monthly" from the Report type field\n'
        "Check the Agree checkbox\n"
    )
    result = parse_documentation("Forms", "", doc)
    actions = [s.action for s in result.workflow.steps]
    assert actions == ["fill", "select_option", "check"]
    assert result.workflow.steps[0].value == "report@example.com"
    assert result.workflow.steps[1].value == "Monthly"


def test_sensitive_click_is_flagged():
    result = parse_documentation("Shop", "", 'Click the "Pay now" button\n')
    assert result.workflow.steps[0].sensitive is True


def test_yaml_risky_steps_are_marked_for_approval():
    yaml_doc = """\
name: Imported instructions
steps:
  - step_id: navigate
    action: open_url
    url: https://example.com/api/orders/submit
  - step_id: folder
    action: create_folder
    target: reports
"""
    result = parse_documentation("YAML", "", yaml_doc, filename="flow.yaml")
    assert [step.sensitive for step in result.workflow.steps] == [True, True]
    assert validate_workflow(result.workflow) == []


def test_verify_url_parsed():
    result = parse_documentation("V", "", "Verify the URL contains /reports\n")
    step = result.workflow.steps[0]
    assert step.action == "verify_url"
    assert "/reports" in step.value


def test_numbered_markdown_list_parses():
    doc = """# Example flow

## Instructions

1. Open the website https://example.com
2. Click the "More info" button
3. Verify that the page contains "More information"

## Notes

Some prose that is not an instruction.
"""
    result = parse_documentation("Numbered", "", doc)
    actions = [s.action for s in result.workflow.steps]
    assert actions == ["open_url", "click", "verify_text"]
    assert validate_workflow(result.workflow) == []


def test_csv_read_parsed():
    result = parse_documentation("CSV", "", "Read the CSV file data.csv\n")
    step = result.workflow.steps[0]
    assert step.action == "read_csv"
    assert step.target == "data.csv"
    assert validate_workflow(result.workflow) == []


def test_csv_filter_operators_mapped():
    cases = [
        ("Filter rows in data.csv where Price = 20", "eq"),
        ("Filter rows in data.csv where Price != 20", "ne"),
        ("Filter rows in data.csv where Price > 20", "gt"),
        ("Filter rows in data.csv where Price < 20", "lt"),
        ("Filter rows in data.csv where Price >= 20 save to out.csv", "ge"),
        ("Filter rows in data.csv where Price <= 20 save to out.csv", "le"),
    ]
    for line, op in cases:
        result = parse_documentation("CSV", "", line + "\n")
        step = result.workflow.steps[0]
        assert step.action == "filter_rows", line
        assert step.target == "data.csv", line
        assert step.value == f'{op}(Price, "20")', line
        assert validate_workflow(result.workflow) == [], line
    out_step = parse_documentation(
        "CSV", "", "Filter rows in data.csv where Price >= 20 save to out.csv\n"
    ).workflow.steps[0]
    assert out_step.url == "out.csv"


def test_csv_select_columns_parsed():
    result = parse_documentation(
        "CSV", "", "Select columns Product, Price from data.csv save to out.csv\n")
    step = result.workflow.steps[0]
    assert step.action == "select_columns"
    assert step.target == "data.csv"
    assert step.value == "select_columns(Product, Price)"
    assert step.url == "out.csv"
    assert validate_workflow(result.workflow) == []


def test_csv_summary_parsed():
    for line, value in [
        ("Calculate the sum of Price in data.csv", "sum(Price)"),
        ("Calculate the average of Price in data.csv", "avg(Price)"),
        ("Calculate the count of Price in data.csv", "count(Price)"),
        ("Count rows in data.csv", "count"),
    ]:
        result = parse_documentation("CSV", "", line + "\n")
        step = result.workflow.steps[0]
        assert step.action == "calculate_summary", line
        assert step.target == "data.csv", line
        assert step.value == value, line
        assert validate_workflow(result.workflow) == [], line


def test_csv_ambiguous_lines_need_manual_configuration():
    # Incomplete CSV lines must never become confident CSV steps.
    for line in [
        "Filter rows in data.csv",
        "Select columns from data.csv",
        "Calculate the sum in data.csv",
        "Read the file data.txt",
        "Filter the report",
    ]:
        result = parse_documentation("CSV", "", line + "\n")
        assert not [s for s in result.workflow.steps
                    if s.action in ("read_csv", "filter_rows",
                                    "select_columns", "calculate_summary",
                                    "write_csv")], line


def test_csv_write_parsed():
    for line, src, dest in [
        ("Write the CSV file sales.csv to archive.csv",
         "sales.csv", "archive.csv"),
        ("Write CSV rows from sales.csv to archive.csv",
         "sales.csv", "archive.csv"),
        ("Write the csv file data.csv to output/report.csv",
         "data.csv", "output/report.csv"),
    ]:
        result = parse_documentation("CSV", "", line + "\n")
        step = result.workflow.steps[0]
        assert step.action == "write_csv", line
        assert step.target == src, line
        assert step.value == dest, line
        assert not step.requires_manual, line
        assert validate_workflow(result.workflow) == [], line


def test_csv_write_incomplete_needs_manual_configuration():
    # Missing source, missing destination, or source == destination must never
    # become a confident write_csv step (never overwrite the input).
    for line in [
        "Write the csv rows to out.csv",        # no source
        "Write csv file data.csv",              # no destination
        "Write the CSV file data.csv to data.csv",  # identical paths
    ]:
        result = parse_documentation("CSV", "", line + "\n")
        steps = result.workflow.steps
        assert steps, line
        assert not [s for s in steps if s.action == "write_csv"], line
        assert all(s.requires_manual for s in steps), line


def test_shipped_example_docs_parse():
    from pathlib import Path

    examples = Path(__file__).resolve().parent.parent / "examples"
    md = (examples / "example_report_download.md").read_text(encoding="utf-8")
    result = parse_documentation("Report", "", md)
    assert len(result.workflow.steps) >= 5
    assert not [i for i in result.issues if i.severity == "error"]
    assert validate_workflow(result.workflow) == []

    yaml_doc = (examples / "example_safe_page_check.yaml").read_text(encoding="utf-8")
    result2 = parse_documentation("Safe", "", yaml_doc, filename="x.yaml")
    assert [s.action for s in result2.workflow.steps] == [
        "open_url", "verify_text", "verify_url", "take_screenshot",
    ]
    assert validate_workflow(result2.workflow) == []
