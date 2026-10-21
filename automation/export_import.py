"""Workflow export: serialize a Workflow to a versioned ZIP package.

Exports a single workflow to an in-memory ZIP containing exactly two entries:

* ``workflow.yaml`` — the workflow serialized with :meth:`Workflow.to_yaml`.
* ``manifest.json`` — versioned metadata about the export.

The exporter is independent of the database, writes nothing to app data, and
never rewrites, masks, or silently alters workflow values. It only inspects
step values to surface a warning when they look like credentials or private
tokens, and flags file/CSV/desktop steps as potentially machine-specific.
"""

from __future__ import annotations

import io
import json
import re
import zipfile
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Tuple
from urllib.parse import parse_qs, urlparse

from automation.models import (
    CSV_ACTIONS,
    DESKTOP_ACTIONS,
    FILE_ACTIONS,
    Workflow,
)

FORMAT_ID = "lta-workflow"
FORMAT_VERSION = 1

# Heuristic patterns that suggest a step value may contain a credential or
# private token. Used only to surface a warning before download; values are
# never altered or masked.
_CREDENTIAL_PATTERNS = (
    r"\b(pass(?:word|word)?|passwd|pwd|secret|api.?key|apikey|token|access.?token|"
    r"private.?key|client.?secret|credential|otp|mfa|2fa|cvv|ssn|"
    r"credit.?card|card.?number|authorization)\b",
    r"\b(?:token|api[_-]?key|secret|password|passwd|api_secret|access_token)\b\s*[:=]\s*\S+",
    r"\b[0-9a-f]{32,}\b",  # hex-like secrets / hashes (text is lowered first)
)

# URL query parameter names that often carry private values.
_PRIVATE_URL_PARAMS = (
    "token",
    "access_token",
    "api_key",
    "apikey",
    "secret",
    "password",
    "passwd",
    "pwd",
    "client_secret",
    "authorization",
    "credential",
    "session",
    "session_id",
    "otp",
    "mfa",
)

# Step action families whose values commonly carry machine-specific paths or
# coordinates. Flagged in the manifest; never rewritten.
_MACHINE_SPECIFIC_ACTIONS = set(FILE_ACTIONS) | set(CSV_ACTIONS) | set(DESKTOP_ACTIONS)


def _has_credential_pattern(text: str) -> bool:
    """True when *text* looks like it contains a credential or private token."""
    if not text:
        return False
    lowered = text.lower()
    for pattern in _CREDENTIAL_PATTERNS:
        if re.search(pattern, lowered):
            return True
    return False


def _url_has_private_params(url: str) -> bool:
    """True when a URL's query string contains a likely private parameter."""
    if not url:
        return False
    try:
        parsed = urlparse(url)
        params = parse_qs(parsed.query or "")
    except Exception:
        return False
    return any(key.lower() in _PRIVATE_URL_PARAMS for key in params)


def detect_sensitive_values(workflow: Workflow) -> List[Dict[str, str]]:
    """Return findings of likely credential/private content in step fields.

    Each finding is ``{"step_id": ..., "field": ...}`` where *field* is one of
    ``target``, ``value``, ``url``, or ``description``. This is a heuristic
    used only to surface a warning before download; workflow values are never
    altered or masked.
    """
    findings: List[Dict[str, str]] = []
    for step in workflow.steps:
        step_flagged = False
        for field_name, text in (
            ("target", step.target),
            ("value", step.value),
            ("url", step.url),
            ("description", step.description),
        ):
            if _has_credential_pattern(text):
                findings.append({"step_id": step.step_id, "field": field_name})
                step_flagged = True
                break
        if step.url and not step_flagged and _url_has_private_params(step.url):
            findings.append({"step_id": step.step_id, "field": "url"})
    return findings


def classify_actions(workflow: Workflow) -> Dict[str, Any]:
    """Return action classification metadata for the manifest."""
    actions = sorted({step.action for step in workflow.steps})
    file_or_csv_steps = sum(
        1
        for step in workflow.steps
        if step.action in FILE_ACTIONS or step.action in CSV_ACTIONS
    )
    desktop_steps = sum(
        1 for step in workflow.steps if step.action in DESKTOP_ACTIONS
    )
    return {
        "actions": actions,
        "file_or_csv_steps": file_or_csv_steps,
        "desktop_steps": desktop_steps,
    }


def build_manifest(workflow: Workflow) -> Dict[str, Any]:
    """Build the versioned manifest dictionary for a workflow export."""
    sensitive_findings = detect_sensitive_values(workflow)
    action_info = classify_actions(workflow)
    return {
        "format": FORMAT_ID,
        "format_version": FORMAT_VERSION,
        "exported_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "workflow_id": workflow.workflow_id,
        "name": workflow.name,
        "description": workflow.description,
        "version": workflow.version,
        "step_count": len(workflow.steps),
        "actions": action_info["actions"],
        "sensitive_steps": len(workflow.sensitive_steps),
        "file_or_csv_steps": action_info["file_or_csv_steps"],
        "desktop_steps": action_info["desktop_steps"],
        "has_sensitive_values": len(sensitive_findings) > 0,
        "sensitive_findings": sensitive_findings,
    }


def export_workflow(workflow: Workflow) -> bytes:
    """Serialize a workflow to an in-memory ZIP package.

    Returns the ZIP file bytes. The ZIP contains exactly two entries:
    ``workflow.yaml`` and ``manifest.json``.

    The workflow is not mutated. Nothing is written to disk or to app data.
    """
    yaml_text = workflow.to_yaml()
    manifest = build_manifest(workflow)

    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, mode="w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("workflow.yaml", yaml_text)
        zf.writestr("manifest.json", json.dumps(manifest, indent=2, sort_keys=False))
    return buffer.getvalue()


def export_workflow_to_path(workflow: Workflow, destination: Path | str) -> Path:
    """Export a workflow ZIP to an explicitly supplied destination path.

    Returns the destination path. The workflow is not mutated.
    """
    destination = Path(destination)
    data = export_workflow(workflow)
    destination.parent.mkdir(parents=True, exist_ok=True)
    destination.write_bytes(data)
    return destination