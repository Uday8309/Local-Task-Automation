"""Teach by Demonstration: convert captured actions into a Workflow.

Rules (per the enhancement spec):

* Captured actions map onto the EXISTING workflow model and action names;
  no new executable action types are invented.
* Locators prefer accessible strategies in order: role/name, label,
  placeholder, testid, name attribute, stable CSS id, short text.
* Ambiguous or unreliable locators are flagged ``requires_manual`` with an
  issue so the user must review them in the editor before running.
* Missing information is never invented: if no trustworthy locator exists,
  the generated step is marked for manual configuration.
* The existing validator runs over the generated workflow; its remaining
  errors are merged into the returned issues.
* No blind fixed delays are generated - the browser engine already waits
  on conditions (element visibility, navigation, download events).
"""

from __future__ import annotations

import re
from typing import Any, Dict, List, Optional, Tuple

from .models import ParseIssue, ParseResult, Step, Workflow, new_id, now_iso
from .recorder import CapturedAction
from .validator import classify_step_risk, validate_url, validate_workflow

# Locator strategy order (accessible first - matches the spec).
_STABLE_ID_RE = re.compile(r"^[A-Za-z][A-Za-z0-9_-]{0,39}$")
_UNSTABLE_ID_RE = re.compile(
    r"(:|__|react|radix|headless|ember|aria-|ng-|ember|uidx?)", re.I
)
_GENERATED_DIGITS_RE = re.compile(r"\d{4,}")


def _q(text: str) -> str:
    """Quote a locator name safely for the engine's selector syntax."""
    return text.replace('"', "'").strip()


def _stable_id(element_id: str) -> bool:
    """True when an element id looks hand-written rather than generated."""
    if not element_id or not _STABLE_ID_RE.match(element_id):
        return False
    if _UNSTABLE_ID_RE.search(element_id) or _GENERATED_DIGITS_RE.search(element_id):
        return False
    return True


def generate_locator(action: CapturedAction) -> Tuple[str, str]:
    """Return (locator, reason) - locator is "" when none can be trusted.

    *locator* is the best candidate string; *reason* is non-empty when the
    candidate is ambiguous or unavailable and needs manual review.
    """
    name = (action.accessible_name or "").strip()
    label = (action.label or "").strip()
    placeholder = (action.placeholder or "").strip()
    role = (action.role or "").strip()
    ambiguous = action.selector_count > 1

    # 1) Accessible role + name
    if role and name and len(name) <= 80:
        locator = f'role={role}[name="{_q(name)}"]'
        if ambiguous:
            return locator, ("No unique identifier found - several elements "
                             "share this label; verify the locator.")
        return locator, ""

    # 2) Label
    if label and len(label) <= 80:
        locator = f'label="{_q(label)}"'
        if ambiguous:
            return locator, f'Multiple elements use the label "{label}".'
        return locator, ""

    # 3) Placeholder
    if placeholder and len(placeholder) <= 80:
        locator = f'placeholder="{_q(placeholder)}"'
        if ambiguous:
            return locator, f'Multiple elements use the placeholder "{placeholder}".'
        return locator, ""

    # 4) Test id
    if action.testid:
        return f"testid={action.testid}", ""

    # 5) Name attribute on form controls
    if action.name_attr and action.tag in ("INPUT", "TEXTAREA", "SELECT"):
        locator = f"name={action.name_attr}"
        if ambiguous:
            return locator, f'Multiple elements share name="{action.name_attr}".'
        return locator, ""

    # 6) Stable CSS id
    if _stable_id(action.element_id):
        return f"css=#{action.element_id}", ""

    # 7) Short exact text for links/buttons
    text = (action.text or "").strip()
    if action.tag in ("A", "BUTTON") and 0 < len(text) <= 40:
        return f'text="{_q(text)}"', ""

    # Nothing trustworthy - never invent a selector.
    return "", ("No reliable selector was captured for this action - "
                "choose a locator manually.")


def _describe(action: CapturedAction) -> str:
    """Human readable description for a captured action."""
    subject = (
        action.accessible_name or action.label or action.placeholder
        or action.text or action.name_attr or action.element_id or action.tag
    ).strip()
    verbs = {
        "navigate": f"Open {action.page_url}",
        "click": f"Click {subject or 'element'}",
        "fill": f"Fill {subject or 'field'}",
        "select": f"Select option in {subject or 'field'}",
        "check": f"Check {subject or 'control'}",
        "uncheck": f"Uncheck {subject or 'control'}",
        "submit": f"Submit form via {subject or 'unknown control'}",
        "download": f"Download{( ' ' + action.text) if action.text else ''}",
    }
    base = verbs.get(action.kind, action.kind)
    if action.annotation:
        base = f"{base} (note: {action.annotation})"
    return base


def _action_to_step(action: CapturedAction, index: int) -> Tuple[Step, Optional[str]]:
    """Map one captured action to a Step.

    Returns (step, manual_reason). manual_reason non-empty means the step
    requires manual configuration before it can run.
    """
    step_id = new_id("step_")
    description = _describe(action)
    timeout = 60 if action.kind in ("navigate", "download") else 30
    step = Step(
        step_id=step_id,
        action="",
        description=description,
        timeout=timeout,
        retry_count=0 if action.kind == "download" else 2,
    )
    reason: Optional[str] = None

    if action.kind == "navigate":
        ok, why = validate_url(action.page_url)
        if not ok:
            return step, f"Captured URL is not allowed: {why}"
        step.action = "open_url"
        step.url = action.page_url
        if classify_step_risk(step):
            step.sensitive = True
        return step, None

    if action.kind == "download":
        # Playback waits for the download triggered by the preceding click.
        step.action = "wait_for_download"
        step.value = ""  # configured default download directory
        step.expected_result = "Download completed"
        if action.text:
            step.description = f"{description} (expected file: {action.text})"
        if classify_step_risk(step):
            step.sensitive = True
        return step, None

    if action.kind == "submit":
        if action.has_submitter:
            locator, why = generate_locator(action)
            if not locator:
                return step, why
            step.action = "click"
            step.target = locator
            if classify_step_risk(step):
                step.sensitive = True
            if why:
                return step, why
            return step, None
        return step, ("Form was submitted without a visible submit button "
                      "(e.g. Enter key) - add the click that should submit it.")

    # Element-based actions: click, fill, select, check, uncheck
    locator, why = generate_locator(action)
    if not locator:
        return step, why
    step.target = locator
    if why:
        reason = why

    if action.kind == "click":
        step.action = "click"
        if action.target_blank and not reason:
            reason = ("This link opens a new tab; playback uses a single page "
                      "so verify or remove this step.")
    elif action.kind == "fill":
        step.action = "fill"
        if action.sensitive:
            step.sensitive = True
            reason = ("Sensitive field - the value was never recorded and must "
                      "be provided manually (or delete this step).")
        elif not action.value_recorded or action.value == "":
            reason = ("Input value was not recorded - enter the value or "
                      "delete this step.")
        else:
            step.value = action.value
    elif action.kind == "select":
        step.action = "select_option"
        if not action.value:
            reason = "The selected option value was not captured."
        else:
            step.value = action.value
    elif action.kind == "check":
        step.action = "check"
    elif action.kind == "uncheck":
        step.action = "uncheck"
    else:
        return step, f"Unsupported captured action kind: {action.kind}"

    # Recorded browser interactions are replayed actions, not static form
    # descriptions. Mark every action classified by the shared backend risk
    # policy so execution collects approval before changing remote state.
    if classify_step_risk(step):
        step.sensitive = True

    return step, reason


def build_parse_result(
    actions: List[CapturedAction],
    task_name: str,
    task_description: str,
    default_timeout: int = 30,
) -> ParseResult:
    """Convert captured actions into a ParseResult for the editor.

    The result plugs straight into the existing Create Automation editor
    (preview, step editing, validation, save) - no parallel save path.
    """
    workflow = Workflow(
        workflow_id=new_id("wf_"),
        name=(task_name or "").strip() or "Recorded task",
        description=(task_description or "").strip(),
        timeout=max(default_timeout, 600),
        created_at=now_iso(),
        updated_at=now_iso(),
    )
    issues: List[ParseIssue] = []
    instructions: List[Dict[str, Any]] = []
    flagged_step_ids: List[str] = []

    if not actions:
        issues.append(
            ParseIssue(0, "", "error", "No actions were captured - nothing to convert.")
        )
        return ParseResult(workflow=workflow, issues=issues, instructions=instructions)

    for index, action in enumerate(actions, start=1):
        step, reason = _action_to_step(action, index)
        if reason:
            step.requires_manual = True
            flagged_step_ids.append(step.step_id)
            issues.append(
                ParseIssue(index, step.description, "error", reason)
            )
        workflow.steps.append(step)
        instructions.append(
            {"line": index, "text": step.description,
             "action": step.action or "manual"}
        )

    # Validate with the existing validator; keep only errors for steps we
    # have not already flagged (no duplicate noise in the editor).
    for error in validate_workflow(workflow):
        if any(sid in error for sid in flagged_step_ids):
            continue
        issues.append(ParseIssue(0, "", "error", error))
    return ParseResult(workflow=workflow, issues=issues, instructions=instructions)


def generate_workflow(
    actions: List[CapturedAction],
    task_name: str,
    task_description: str,
    default_timeout: int = 30,
) -> Workflow:
    """Convenience wrapper returning just the generated workflow."""
    return build_parse_result(
        actions, task_name, task_description, default_timeout
    ).workflow

