"""Workflow and input validation.

Everything that is executed must pass through this module first. The rules
are deliberately strict: unknown actions, dangerous URL schemes, malformed
selectors and steps that still require manual configuration all block
execution.
"""

from __future__ import annotations

import re
from typing import Any, Dict, List, Tuple
from urllib.parse import unquote, urlparse

from .desktop_engine import (
    MAX_COORDINATE,
    MAX_TYPE_LENGTH,
    MAX_WAIT_SECONDS,
    parse_coordinates,
    validate_key_combination,
)
from .models import (
    ALLOWED_ACTIONS,
    CSV_ACTIONS,
    DESKTOP_ACTIONS,
    DESKTOP_NON_RETRYABLE,
    FILE_ACTIONS,
    LOCATOR_PREFIXES,
    SENSITIVE_KEYWORDS,
    Step,
    Workflow,
)

# URL schemes that are never allowed in workflows.
BLOCKED_SCHEMES = ("file", "javascript", "data", "vbscript", "blob", "about", "ftp")

# Desktop typing must never target credential-like content.
SENSITIVE_TEXT_RE = (
    "password", "passwd", "passcode", "secret", "token", "api key",
    "credential", "otp", "mfa", "2fa", "pin ", "cvv", "card number",
    "credit card", "iban", "ssn",
)

# Per-step timeout bound for desktop actions (seconds).
MAX_DESKTOP_STEP_TIMEOUT = 60

_RISKY_ACTION_REASONS = {
    # Root confinement limits where a folder can be created, but creation
    # still changes local state and therefore remains approval-gated.
    "create_folder": "folder creation changes the local filesystem",
    "click": "browser clicks can submit forms or change remote state",
    "fill": "browser fields can save or transmit entered data",
    "select_option": "browser selections can change remote state",
    "check": "browser checkboxes can change remote state",
    "uncheck": "browser checkboxes can change remote state",
    "wait_for_download": "downloads write externally supplied data to disk",
    "copy_file": "file copies can overwrite existing local data",
    "move_file": "moving files changes their location",
    "rename_file": "renaming files changes their location or name",
    "write_csv": "CSV output writes data to the local filesystem",
    "desktop_click": "desktop clicks can change application or system state",
    "desktop_double_click": "desktop clicks can change application or system state",
    "desktop_type": "desktop typing can change application or system state",
    "desktop_press": "desktop key presses can change application or system state",
}

_URL_MUTATION_INDICATORS = SENSITIVE_KEYWORDS + (
    "create",
    "update",
    "edit",
    "modify",
    "patch",
    "put",
    "post",
    "cancel",
    "refund",
    "subscribe",
    "unsubscribe",
    "activate",
    "deactivate",
    "archive",
    "overwrite",
    "reset",
    "save",
    "upload",
    "logout",
)

# Avoid unbounded decoding of attacker-controlled URL strings. If this limit
# is reached while another valid escape remains, the URL is treated as risky.
_MAX_URL_DECODE_PASSES = 8


def _normalize_url_risk_context(url: str) -> Tuple[str, bool]:
    """Return normalized URL components and whether decoding was bounded.

    URL parsing and percent decoding are used only to classify likely risk;
    they do not establish that a remote endpoint is safe. Repeated decoding
    catches nested escapes while a fixed limit prevents unbounded work.
    """
    parsed = urlparse(url)
    components = " ".join(
        (parsed.netloc, parsed.path, parsed.query, parsed.fragment)
    )
    decoded = components
    for _ in range(_MAX_URL_DECODE_PASSES):
        next_value = unquote(decoded)
        if next_value == decoded:
            break
        decoded = next_value
    else:
        # A further successful decode may reveal an indicator. Fail
        # conservatively rather than silently leaving a deeply encoded URL.
        if unquote(decoded) != decoded:
            return "", True
    normalized = re.sub(r"[^a-z0-9]+", " ", decoded.lower())
    return normalized, False


def workflow_has_desktop_steps(workflow: Workflow) -> bool:
    """True when the workflow drives the Windows desktop."""
    return bool(workflow.desktop_steps)


def classify_step_risk(step: Step) -> str:
    """Return why a step requires approval, or an empty string if low risk.

    Action-level rules cover operations whose effects cannot be established
    safely from workflow-authored descriptions. Navigation remains unflagged
    unless its URL components or step details contain a clear mutation
    indicator. URL indicators are conservative signals, not a way to prove a
    destination is safe: a site can mutate state on an ordinary-looking URL.
    """
    reason = _RISKY_ACTION_REASONS.get(step.action, "")
    if step.action in ("filter_rows", "select_columns") and (step.url or "").strip():
        reason = "CSV output writes data to the local filesystem"
    if reason:
        return reason

    if step.action == "open_url":
        navigation_url = (step.url or step.target or "").strip()
        url_context, decode_limit_reached = _normalize_url_risk_context(
            navigation_url
        )
        if decode_limit_reached:
            return "navigation URL contains excessively encoded content"
        if any(
            re.search(
                rf"(?:^|\s){re.escape(word)}(?:$|\s)",
                url_context,
            )
            for word in _URL_MUTATION_INDICATORS
        ):
            return "navigation URL indicates a potentially state-changing operation"

    # Text used only for verification or observation must not become an
    # approval request merely because it contains a business word such as
    # "order" (for example, verifying the "Order confirmed" banner). Mutating
    # actions are covered by the action rules above; navigation is covered by
    # its normalized URL check.
    return ""


def step_needs_extra_approval(step: Step) -> bool:
    """True when backend risk classification requires user approval."""
    return bool(classify_step_risk(step))


def validate_url(url: str) -> Tuple[bool, str]:
    """Validate that a URL is a safe http(s) address.

    Returns (ok, reason). Blocks file://, javascript:, data: and friends.
    """
    url = (url or "").strip()
    if not url:
        return False, "URL is empty."
    parsed = urlparse(url)
    scheme = (parsed.scheme or "").lower()
    if scheme in BLOCKED_SCHEMES:
        return False, f"Blocked URL scheme: {scheme}://"
    if scheme not in ("http", "https"):
        return False, "Only http:// and https:// URLs are allowed."
    if not parsed.netloc:
        return False, "URL has no host."
    return True, ""


def validate_selector(target: str) -> Tuple[bool, str]:
    """Validate a locator target.

    Supported syntax: ``role=...``, ``text=...``, ``label=...``,
    ``placeholder=...``, ``testid=...``, ``name=...`` or a CSS selector
    (``css=...`` or anything that looks like CSS).
    """
    target = (target or "").strip()
    if not target:
        return False, "Target selector is empty."
    for prefix in LOCATOR_PREFIXES:
        if target.startswith(prefix):
            rest = target[len(prefix):].strip()
            if not rest:
                return False, f"Selector '{prefix}' has no value."
            return True, ""
    # Implicit CSS selector (e.g. "#id", ".cls", "div > span", "[data-x='y']")
    if target[0] in "#.[" or ">" in target or " " in target:
        return True, ""
    # Bare word: treat as a friendly name lookup, allow it.
    return True, ""


def validate_step(step: Step) -> List[str]:
    """Return a list of validation errors for a single step (empty = valid)."""
    errors: List[str] = []
    label = f"Step {step.step_id or '?'} ({step.action or 'no action'})"

    if not step.action:
        errors.append(f"{label}: action is required.")
        return errors
    if step.action not in ALLOWED_ACTIONS:
        errors.append(f"{label}: unknown action '{step.action}'.")
        return errors

    # The visual builder and Teach generator apply this same canonical flag
    # before save. This is a defensive invariant for imported/legacy steps:
    # approval is still enforced by the runner, never skipped here.
    if classify_step_risk(step):
        step.sensitive = True
    if step.requires_manual:
        errors.append(f"{label}: still requires manual configuration.")
    if step.timeout <= 0:
        errors.append(f"{label}: timeout must be a positive integer.")
    if step.retry_count < 0:
        errors.append(f"{label}: retry_count must be >= 0.")

    action = step.action
    if action == "open_url":
        target = step.url or step.target
        ok, reason = validate_url(target)
        if not ok:
            errors.append(f"{label}: {reason}")
    elif action in ("click", "check", "uncheck", "wait_for_element", "extract_text"):
        ok, reason = validate_selector(step.target)
        if not ok:
            errors.append(f"{label}: {reason}")
    elif action == "fill":
        ok, reason = validate_selector(step.target)
        if not ok:
            errors.append(f"{label}: {reason}")
        if not step.value:
            errors.append(f"{label}: fill requires a value.")
    elif action == "select_option":
        ok, reason = validate_selector(step.target)
        if not ok:
            errors.append(f"{label}: {reason}")
        if not step.value:
            errors.append(f"{label}: select_option requires an option value.")
    elif action == "verify_text":
        if not (step.value or step.target):
            errors.append(f"{label}: verify_text requires text to verify.")
    elif action == "verify_url":
        check_value = step.value or step.url or step.target
        if not check_value:
            errors.append(f"{label}: verify_url requires a URL or fragment.")
        elif step.url:
            ok, reason = validate_url(step.url)
            if not ok:
                errors.append(f"{label}: {reason}")
    elif action in FILE_ACTIONS:
        if not step.target:
            errors.append(f"{label}: a file/folder path is required.")
        if action in ("copy_file", "move_file") and not step.value:
            errors.append(f"{label}: a destination path is required.")
    elif action in CSV_ACTIONS:
        if not step.target:
            errors.append(f"{label}: a CSV input path is required.")
        if action in ("filter_rows", "select_columns", "calculate_summary") \
                and not step.value:
            errors.append(f"{label}: {action} requires an operation, e.g. "
                          "eq(column, \"value\"), select_columns(a, b) or sum(column).")
        if action == "write_csv" and not step.value:
            errors.append(f"{label}: write_csv requires an output path.")
    elif action in DESKTOP_ACTIONS:
        errors.extend(validate_desktop_step(step, label))
    if action not in DESKTOP_ACTIONS:
        risk = classify_step_risk(step)
        if risk and not step.sensitive:
            errors.append(
                f"{label}: {risk}; mark this step sensitive to require "
                "execution-bound approval."
            )
    return errors


def validate_desktop_step(step: Step, label: str = "") -> List[str]:
    """Return validation errors for one desktop action (empty = valid).

    Desktop actions can affect the user's whole computer, so parameters are
    validated strictly: coordinates must parse and be in range, key presses
    must match the allowlist, waits must be bounded and typing must never
    target credential-like content. Destructive descriptions must be
    flagged ``sensitive`` so the approval gate cannot be bypassed.
    """
    errors: List[str] = []
    label = label or f"Step {step.step_id or '?'} ({step.action or 'no action'})"
    action = step.action

    if step.url:
        errors.append(f"{label}: desktop actions do not use URLs - clear the url field.")
    if step.timeout > MAX_DESKTOP_STEP_TIMEOUT:
        errors.append(
            f"{label}: desktop step timeout must be <= "
            f"{MAX_DESKTOP_STEP_TIMEOUT}s (got {step.timeout}).")
    if action in DESKTOP_NON_RETRYABLE and step.retry_count != 0:
        errors.append(
            f"{label}: desktop input actions are not retryable - set retry_count to 0.")

    if action in ("desktop_move", "desktop_click", "desktop_double_click"):
        try:
            parse_coordinates(step.target)
        except Exception as exc:  # noqa: BLE001 - normalize engine errors
            errors.append(f"{label}: {exc}")
        if action == "desktop_click" and step.value and step.value not in ("left", "right"):
            errors.append(f"{label}: click button must be 'left' or 'right'.")
    elif action == "desktop_type":
        if not step.value:
            errors.append(f"{label}: desktop_type requires a text value.")
        elif len(step.value) > MAX_TYPE_LENGTH:
            errors.append(
                f"{label}: text is too long ({len(step.value)} > "
                f"{MAX_TYPE_LENGTH}).")
        lowered = f"{step.description} {step.value}".lower()
        for word in SENSITIVE_TEXT_RE:
            if word in lowered:
                errors.append(
                    f"{label}: desktop typing must never handle sensitive "
                    f"text ('{word}' detected) - enter it manually instead.")
                break
    elif action == "desktop_press":
        ok, reason = validate_key_combination(step.value)
        if not ok:
            errors.append(f"{label}: {reason}")
    elif action == "desktop_wait":
        raw = (step.value or "").strip()
        try:
            seconds = float(raw)
        except ValueError:
            seconds = -1.0
        if seconds <= 0:
            errors.append(
                f"{label}: desktop_wait requires a positive number of seconds.")
        elif seconds > MAX_WAIT_SECONDS:
            errors.append(
                f"{label}: wait must be <= {MAX_WAIT_SECONDS}s (got {raw}).")
    elif action == "desktop_screenshot":
        if step.target:
            safe = "".join(ch for ch in step.target
                           if ch.isalnum() or ch in "-_ ")
            if safe != step.target:
                errors.append(
                    f"{label}: screenshot name may only contain letters, "
                    "digits, spaces, '-' and '_'.")
    elif action == "desktop_verify_window":
        if not (step.target or step.value):
            errors.append(
                f"{label}: desktop_verify_window requires a window title fragment.")

    risk = classify_step_risk(step)
    if risk and not step.sensitive:
        errors.append(
            f"{label}: {risk}; mark this step sensitive to require "
            "execution-bound approval."
        )
    return errors


def validate_workflow(workflow: Workflow) -> List[str]:
    """Return a list of validation errors for a workflow (empty = valid)."""
    errors: List[str] = []
    if not workflow.name or not workflow.name.strip():
        errors.append("Workflow name is required.")
    if not workflow.steps:
        errors.append("Workflow has no steps.")
    if workflow.timeout <= 0:
        errors.append("Workflow timeout must be a positive integer.")
    seen_ids = set()
    for step in workflow.steps:
        if step.step_id in seen_ids:
            errors.append(f"Duplicate step_id '{step.step_id}'.")
        seen_ids.add(step.step_id)
        errors.extend(validate_step(step))
    return errors


def is_workflow_runnable(workflow: Workflow) -> bool:
    """True when the workflow passes validation and has no manual steps."""
    if workflow.manual_steps:
        return False
    return not validate_workflow(workflow)


def summarize_actions(workflow: Workflow) -> List[Dict[str, Any]]:
    """Human readable summary of the steps, shown before approval."""
    return [
        {
            "step_id": s.step_id,
            "action": s.action,
            "description": s.description or s.target or s.value,
            "sensitive": s.sensitive,
        }
        for s in workflow.steps
    ]


def sanitize_path_string(path: str) -> str:
    """Strip surrounding quotes and whitespace from a path-like string."""
    return (path or "").strip().strip("\"'").strip()

    return errors
