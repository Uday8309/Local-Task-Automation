"""Safe, versioned ZIP export and import for workflow definitions.

The package contains exactly two UTF-8 entries:
- workflow.yaml: the portable workflow definition
- manifest.json: format/version and review metadata

Import is deliberately a preview/validate/persist sequence. It never extracts
archive paths to disk, rejects unexpected entries and oversized payloads, and
requires explicit confirmation before importing credential-like values.
"""

from __future__ import annotations

import io
import json
import re
import zipfile
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Tuple
from urllib.parse import parse_qsl, urlsplit

from .models import CSV_ACTIONS, DESKTOP_ACTIONS, FILE_ACTIONS, Workflow
from .validator import validate_workflow

FORMAT_ID = "local-task-automation-workflow"
FORMAT_VERSION = 1
MAX_ZIP_SIZE = 10 * 1024 * 1024
_REQUIRED_ENTRIES = {"manifest.json", "workflow.yaml"}
_MAX_MANIFEST_SIZE = 256 * 1024

# These are indicators, not a complete secret detector. Findings deliberately
# identify the field but never echo the potentially sensitive value.
_SECRET_KEY_RE = re.compile(
    r"(?:api[_-]?key|access[_-]?token|refresh[_-]?token|auth(?:orization)?|"
    r"password|passwd|secret|client[_-]?secret|private[_-]?key|"
    r"credential|session[_-]?token|cookie|otp|passcode|cvv|card[_-]?number)",
    re.IGNORECASE,
)
_SECRET_VALUE_RE = re.compile(
    r"(?:sk_live_[A-Za-z0-9]{12,}|gh[pousr]_[A-Za-z0-9]{20,}|"
    r"AKIA[0-9A-Z]{16}|-----BEGIN (?:RSA |EC |OPENSSH )?PRIVATE KEY-----)",
    re.IGNORECASE,
)


class WorkflowImportError(ValueError):
    """Raised when a workflow archive is unsafe, unsupported or invalid."""


def classify_actions(workflow: Workflow) -> List[str]:
    """Return the sorted, unique action names used by a workflow."""
    return sorted({step.action for step in workflow.steps if step.action})


def detect_sensitive_values(workflow: Workflow) -> List[Dict[str, str]]:
    """Find likely credentials in workflow fields without returning values."""
    findings: List[Dict[str, str]] = []

    def add(step_id: str, field: str, reason: str) -> None:
        findings.append({"step_id": step_id, "field": field, "reason": reason})

    for step in workflow.steps:
        for field_name in ("target", "value", "description", "expected_result"):
            value = str(getattr(step, field_name, "") or "")
            if _SECRET_KEY_RE.search(value) or _SECRET_VALUE_RE.search(value):
                add(step.step_id, field_name, "credential-like text")
        url = str(step.url or "")
        if url:
            try:
                query_pairs = parse_qsl(urlsplit(url).query, keep_blank_values=True)
            except ValueError:
                query_pairs = []
            for key, value in query_pairs:
                if _SECRET_KEY_RE.search(key) or _SECRET_VALUE_RE.search(value):
                    add(step.step_id, "url", "credential-like URL query parameter")
                    break
    # Keep findings deterministic and avoid duplicate field warnings.
    unique = {(f["step_id"], f["field"]): f for f in findings}
    return [unique[key] for key in sorted(unique)]


def build_manifest(workflow: Workflow) -> Dict[str, Any]:
    """Build non-secret metadata describing an exported workflow."""
    file_csv_actions = set(FILE_ACTIONS) | set(CSV_ACTIONS)
    return {
        "format": FORMAT_ID,
        "format_version": FORMAT_VERSION,
        "exported_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "workflow_id": workflow.workflow_id,
        "name": workflow.name,
        "description": workflow.description,
        "version": workflow.version,
        "step_count": len(workflow.steps),
        "actions": classify_actions(workflow),
        "file_or_csv_steps": sum(
            1 for step in workflow.steps if step.action in file_csv_actions
        ),
        "desktop_steps": sum(
            1 for step in workflow.steps if step.action in DESKTOP_ACTIONS
        ),
        "sensitive_steps": sum(1 for step in workflow.steps if step.sensitive),
        "has_sensitive_values": bool(detect_sensitive_values(workflow)),
        "sensitive_findings": detect_sensitive_values(workflow),
    }


def export_workflow(workflow: Workflow) -> bytes:
    """Serialize a workflow into a deterministic two-entry ZIP package."""
    if not isinstance(workflow, Workflow):
        raise TypeError("workflow must be a Workflow instance")
    manifest_bytes = json.dumps(
        build_manifest(workflow), ensure_ascii=False, indent=2, sort_keys=True
    ).encode("utf-8")
    yaml_bytes = workflow.to_yaml().encode("utf-8")
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, mode="w", compression=zipfile.ZIP_DEFLATED) as archive:
        archive.writestr("manifest.json", manifest_bytes)
        archive.writestr("workflow.yaml", yaml_bytes)
    result = buffer.getvalue()
    if len(result) > MAX_ZIP_SIZE:
        raise WorkflowImportError("Export package exceeds the maximum ZIP size.")
    return result


def export_workflow_to_path(workflow: Workflow, destination: str | Path) -> Path:
    """Write an export package to a caller-selected path."""
    path = Path(destination)
    data = export_workflow(workflow)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)
    return path


def _read_package(zip_bytes: bytes) -> Tuple[Workflow, Dict[str, Any]]:
    if not isinstance(zip_bytes, (bytes, bytearray)):
        raise WorkflowImportError("Workflow import requires ZIP file bytes.")
    if not zip_bytes:
        raise WorkflowImportError("The uploaded ZIP archive is empty.")
    if len(zip_bytes) > MAX_ZIP_SIZE:
        raise WorkflowImportError("ZIP archive exceeds the maximum allowed size.")

    try:
        archive = zipfile.ZipFile(io.BytesIO(zip_bytes), mode="r")
    except (zipfile.BadZipFile, OSError, ValueError) as exc:
        raise WorkflowImportError("Invalid ZIP archive.") from exc

    with archive:
        entries = archive.infolist()
        names = [entry.filename for entry in entries]
        if len(names) != len(set(names)):
            raise WorkflowImportError("ZIP archive contains duplicate entries.")
        if set(names) != _REQUIRED_ENTRIES or len(names) != 2:
            raise WorkflowImportError(
                "ZIP archive must contain exactly manifest.json and workflow.yaml."
            )
        if any(entry.is_dir() for entry in entries):
            raise WorkflowImportError("ZIP archive must not contain directory entries.")
        total_uncompressed = sum(entry.file_size for entry in entries)
        if total_uncompressed > MAX_ZIP_SIZE:
            raise WorkflowImportError(
                "ZIP archive expands beyond the maximum allowed size."
            )
        manifest_info = archive.getinfo("manifest.json")
        workflow_info = archive.getinfo("workflow.yaml")
        if manifest_info.file_size > _MAX_MANIFEST_SIZE:
            raise WorkflowImportError("Workflow manifest is too large.")
        try:
            manifest_raw = archive.read(manifest_info)
            yaml_raw = archive.read(workflow_info)
        except (OSError, RuntimeError, zipfile.BadZipFile) as exc:
            raise WorkflowImportError("Could not read ZIP archive contents.") from exc

    try:
        manifest = json.loads(manifest_raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise WorkflowImportError("Workflow manifest is not valid UTF-8 JSON.") from exc
    if not isinstance(manifest, dict):
        raise WorkflowImportError("Workflow manifest must be a JSON object.")
    if manifest.get("format") != FORMAT_ID:
        raise WorkflowImportError("Unsupported workflow package format.")
    if manifest.get("format_version") != FORMAT_VERSION:
        raise WorkflowImportError("Unsupported workflow package version.")

    try:
        yaml_text = yaml_raw.decode("utf-8")
        workflow = Workflow.from_yaml(yaml_text)
    except (UnicodeDecodeError, ValueError, TypeError) as exc:
        raise WorkflowImportError("Workflow YAML is malformed or invalid.") from exc
    except Exception as exc:
        # PyYAML parser errors are not ValueError subclasses on every version.
        if exc.__class__.__module__.startswith("yaml"):
            raise WorkflowImportError("Workflow YAML is malformed or invalid.") from exc
        raise

    manifest_workflow_id = manifest.get("workflow_id")
    if manifest_workflow_id is not None and manifest_workflow_id != workflow.workflow_id:
        raise WorkflowImportError("Manifest workflow_id does not match workflow YAML.")
    manifest_name = manifest.get("name")
    if manifest_name is not None and manifest_name != workflow.name:
        raise WorkflowImportError("Manifest workflow name does not match workflow YAML.")
    manifest_count = manifest.get("step_count")
    if manifest_count is not None and manifest_count != len(workflow.steps):
        raise WorkflowImportError("Manifest step_count does not match workflow YAML.")
    return workflow, manifest


def _validate_zip_package(
    zip_bytes: bytes,
) -> Tuple[Workflow, Dict[str, Any], List[Dict[str, str]]]:
    """Validate an uploaded package for a non-mutating UI preview."""
    workflow, _manifest = _read_package(zip_bytes)
    errors = validate_workflow(workflow)
    if errors:
        raise WorkflowImportError("Imported workflow is invalid: " + "; ".join(errors))
    findings = detect_sensitive_values(workflow)
    return workflow, _manifest, findings


def import_workflow(
    zip_bytes: bytes,
    db,
    confirm_sensitive: bool = False,
) -> Tuple[Workflow, List[str]]:
    """Validate and persist a workflow package; never overwrite an existing ID."""
    workflow, manifest, findings = _read_package(zip_bytes)
    errors = validate_workflow(workflow)
    if errors:
        raise WorkflowImportError("Imported workflow is invalid: " + "; ".join(errors))

    if findings and not confirm_sensitive:
        fields = ", ".join(f"{item['step_id']}.{item['field']}" for item in findings)
        raise WorkflowImportError(
            "Import contains credential-like or private values "
            f"({fields}); explicit sensitive-value confirmation is required."
        )
    if db.get_workflow(workflow.workflow_id) is not None:
        raise WorkflowImportError(
            f"Workflow ID '{workflow.workflow_id}' already exists; import was not applied."
        )

    warnings: List[str] = []
    if any(existing.name == workflow.name for existing in db.list_workflows()):
        warnings.append(
            f"A workflow named '{workflow.name}' already exists; "
            "the imported workflow has a different ID."
        )
    try:
        # Create-only persistence closes the check-then-upsert race: an import
        # must never replace an existing workflow with the same ID.
        db.create_workflow(workflow)
    except Exception as exc:
        # sqlite3.IntegrityError is intentionally handled here without
        # importing SQLite implementation details into the ZIP module.
        if exc.__class__.__name__ == "IntegrityError":
            raise WorkflowImportError(
                f"Workflow ID '{workflow.workflow_id}' already exists; import was not applied."
            ) from exc
        if isinstance(exc, (ValueError, OSError)):
            raise WorkflowImportError(f"Could not save imported workflow: {exc}") from exc
        raise
    return workflow, warnings
