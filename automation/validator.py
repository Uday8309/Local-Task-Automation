"""Workflow and input validation.

Everything that is executed must pass through this module first. The rules
are deliberately strict: unknown actions, dangerous URL schemes, malformed
selectors and steps that still require manual configuration all block
execution.
"""

from __future__ import annotations

import re
from typing import Any, Dict, List, Tuple
from urllib.parse import urlparse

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


def workflow_has_desktop_steps(workflow: Workflow) -> bool:
    """True when the workflow drives the Windows desktop."""
    return bool(workflow.desktop_steps)


def step_needs_extra_approval(step: Step) -> bool:
    """True when a desktop step requires additional user confirmation.

    Destructive or account-affecting desktop actions (deleting, payments,
    publishing, account changes...) must be flagged ``sensitive`` so the
    runner pauses for approval before executing them.
    """
    haystack = f"{step.description} {step.value}".lower()
    return any(re.search(rf"\b{re.escape(word)}\b", haystack)
               for word in SENSITIVE_KEYWORDS)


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

    # Additional-approval gate: destructive desktop actions must be flagged.
    if not step.sensitive and step_needs_extra_approval(step):
        errors.append(
            f"{label}: this desktop action looks destructive or "
            "account-affecting - it must be marked sensitive so the user "
            "confirms it before execution.")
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
