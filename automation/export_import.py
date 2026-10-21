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

import yaml

from automation.database import Database
from automation.models import (
    CSV_ACTIONS,
    DESKTOP_ACTIONS,
    FILE_ACTIONS,
    Workflow,
)
from automation.validator import validate_workflow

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


# ---------------------------------------------------------------------------
# Import MVP (Slice 1)
# ---------------------------------------------------------------------------

MAX_ZIP_SIZE = 5 * 1024 * 1024   # 5 MB total archive size
MAX_ENTRY_SIZE = 1 * 1024 * 1024  # 1 MB per individual ZIP entry

REQUIRED_ENTRIES = frozenset({"workflow.yaml", "manifest.json"})


class WorkflowImportError(ValueError):
    """Raised when a workflow import package cannot be processed.

    All import failures surface through this exception so callers can
    distinguish them from other ValueErrors.
    """


def _read_zip_entries(zip_bytes: bytes) -> Dict[str, bytes]:
    """Read and validate all entries from a ZIP archive.

    Returns a dict mapping entry name to raw bytes.
    Raises WorkflowImportError on corrupt, oversized, or malformed archives.
    """
    if len(zip_bytes) > MAX_ZIP_SIZE:
        raise WorkflowImportError(
            f"Archive too large: {len(zip_bytes)} bytes "
            f"(max {MAX_ZIP_SIZE})."
        )

    try:
        zf = zipfile.ZipFile(io.BytesIO(zip_bytes))
    except zipfile.BadZipFile as exc:
        raise WorkflowImportError(
            f"Corrupt or invalid ZIP archive: {exc}"
        ) from exc

    names = zf.namelist()
    if len(names) != len(set(names)):
        raise WorkflowImportError("Archive contains duplicate entry names.")
    if set(names) != REQUIRED_ENTRIES:
        raise WorkflowImportError(
            f"Archive must contain exactly {sorted(REQUIRED_ENTRIES)}; "
            f"found {sorted(names)}."
        )

    entries: Dict[str, bytes] = {}
    for name in names:
        info = zf.getinfo(name)
        if info.file_size > MAX_ENTRY_SIZE:
            raise WorkflowImportError(
                f"Entry '{name}' too large: {info.file_size} bytes "
                f"(max {MAX_ENTRY_SIZE})."
            )
        entries[name] = zf.read(name)
    return entries


def _validate_zip_package(
    zip_bytes: bytes,
) -> Tuple[Workflow, dict, List[Dict[str, str]]]:
    """Validate a workflow ZIP package without persisting anything.

    Runs every non-database validation: ZIP structure, manifest format and
    version, YAML parsing, manifest/YAML consistency, workflow validation,
    and sensitive-value detection.

    Returns (workflow, manifest, sensitive_findings).
    Raises WorkflowImportError on any validation failure.
    """
    entries = _read_zip_entries(zip_bytes)

    # --- Manifest ---
    try:
        manifest = json.loads(entries["manifest.json"].decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise WorkflowImportError(f"Invalid manifest JSON: {exc}") from exc

    if not isinstance(manifest, dict):
        raise WorkflowImportError("Manifest must be a JSON object.")

    if manifest.get("format") != FORMAT_ID:
        raise WorkflowImportError(
            f"Unsupported export format: {manifest.get('format')!r} "
            f"(expected {FORMAT_ID!r})."
        )
    if manifest.get("format_version") != FORMAT_VERSION:
        raise WorkflowImportError(
            f"Unsupported manifest version: "
            f"{manifest.get('format_version')!r} "
            f"(expected {FORMAT_VERSION})."
        )

    manifest_wf_id = manifest.get("workflow_id")
    manifest_name = manifest.get("name")
    manifest_step_count = manifest.get("step_count")
    if not manifest_wf_id or not manifest_name or manifest_step_count is None:
        raise WorkflowImportError(
            "Manifest missing required metadata fields "
            "(workflow_id, name, step_count)."
        )

    # --- Workflow YAML ---
    try:
        yaml_text = entries["workflow.yaml"].decode("utf-8")
    except UnicodeDecodeError as exc:
        raise WorkflowImportError(
            f"Invalid workflow YAML encoding: {exc}"
        ) from exc

    try:
        workflow = Workflow.from_yaml(yaml_text)
    except yaml.YAMLError as exc:
        raise WorkflowImportError(f"Invalid workflow YAML: {exc}") from exc

    # --- Consistency checks: manifest vs YAML ---
    if workflow.workflow_id != manifest_wf_id:
        raise WorkflowImportError(
            f"Manifest workflow_id ({manifest_wf_id}) does not match "
            f"YAML workflow_id ({workflow.workflow_id})."
        )
    if workflow.name != manifest_name:
        raise WorkflowImportError(
            f"Manifest name ({manifest_name}) does not match "
            f"YAML name ({workflow.name})."
        )
    if len(workflow.steps) != manifest_step_count:
        raise WorkflowImportError(
            f"Manifest step_count ({manifest_step_count}) does not match "
            f"YAML step count ({len(workflow.steps)})."
        )

    # --- Workflow validation ---
    validation_errors = validate_workflow(workflow)
    if validation_errors:
        raise WorkflowImportError(
            "Workflow validation failed: " + "; ".join(validation_errors)
        )

    # --- Sensitive values (detect only; do not reject here) ---
    sensitive_findings = detect_sensitive_values(workflow)

    return workflow, manifest, sensitive_findings


def import_workflow(
    zip_bytes: bytes,
    db: Database,
    *,
    confirm_sensitive: bool = False,
) -> Tuple[Workflow, List[str]]:
    """Import a workflow from a versioned ZIP package.

    Parameters
    ----------
    zip_bytes:
        Raw bytes of a ZIP archive produced by :func:`export_workflow`.
    db:
        Database instance to persist the imported workflow into.
    confirm_sensitive:
        If False (default), finding credential-like values in step fields
        causes rejection. If True, such values are imported as-is without
        masking.

    Returns
    -------
    (workflow, warnings)
        ``workflow`` is the imported :class:`~automation.models.Workflow`.
        ``warnings`` is a list of non-blocking warning strings (e.g. name
        collisions with existing workflows).

    Raises
    ------
    WorkflowImportError
        If the archive is invalid, the manifest or YAML fails validation,
        a workflow with the same ID already exists, or sensitive values are
        detected without ``confirm_sensitive=True``.

    Notes
    -----
    Every validation and duplicate check runs before
    :meth:`Database.save_workflow` is called. That method is invoked exactly
    once, and only after all checks pass. ``save_workflow`` mutates
    ``workflow.updated_at`` in place; the returned ``workflow`` object
    reflects that post-save timestamp.
    """
    # --- Non-persisting validation/preview ---
    workflow, manifest, sensitive_findings = _validate_zip_package(zip_bytes)

    # --- Sensitive values: reject unless confirmed ---
    if sensitive_findings and not confirm_sensitive:
        fields = ", ".join(
            f"{f['step_id']}.{f['field']}" for f in sensitive_findings
        )
        raise WorkflowImportError(
            f"Workflow may contain credentials or private tokens in: {fields}. "
            "Values are imported as-is and are not masked. "
            "Re-import with confirm_sensitive=True to proceed."
        )

    # --- Duplicate ID check (always reject) ---
    if db.get_workflow(workflow.workflow_id) is not None:
        raise WorkflowImportError(
            f"Workflow with ID '{workflow.workflow_id}' already exists. "
            "Importing a duplicate workflow ID is not permitted."
        )

    # --- Name collision warning (non-blocking) ---
    warnings: List[str] = []
    for existing in db.list_workflows():
        if (
            existing.workflow_id != workflow.workflow_id
            and existing.name == workflow.name
        ):
            warnings.append(
                f"A workflow named '{workflow.name}' already exists "
                f"(ID: {existing.workflow_id}). Imported as a distinct workflow."
            )
            break

    # --- Persist (exactly once, after all checks pass) ---
    db.save_workflow(workflow)

    return workflow, warnings