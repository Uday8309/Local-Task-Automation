"""Tests for the workflow export MVP (automation/export_import.py).

Covers ZIP structure, YAML round-trip, manifest metadata/flags,
non-mutation of the workflow and database, and sensitive-value detection.
"""

from __future__ import annotations

import io
import json
import zipfile
from pathlib import Path

import pytest
from automation.database import Database
from automation.export_import import (
    build_manifest,
    classify_actions,
    detect_sensitive_values,
    export_workflow,
    export_workflow_to_path,
    FORMAT_ID,
    FORMAT_VERSION,
)
from automation.models import Step, Workflow


def _sample_workflow() -> Workflow:
    return Workflow(
        workflow_id="wf_export_test",
        name="Export Test Workflow",
        description="A workflow used to test export.",
        version=2,
        steps=[
            Step(
                step_id="s1",
                action="open_url",
                url="https://example.com",
                description="Open example",
                timeout=30,
                retry_count=2,
            ),
            Step(
                step_id="s2",
                action="click",
                target="role=button[name=Submit]",
                description="Click submit",
                timeout=30,
                retry_count=1,
            ),
        ],
        timeout=600,
        expected_outcome="Page loaded and submitted",
    )


def _sensitive_workflow() -> Workflow:
    return Workflow(
        workflow_id="wf_sensitive",
        name="Sensitive Workflow",
        description="Contains credentials.",
        version=1,
        steps=[
            Step(
                step_id="s1",
                action="fill",
                target="label=API key",
                value="sk_live_51AbCdEfGhIjKlMnOpQrStUvWxYz",
                description="Enter API key",
            ),
            Step(
                step_id="s2",
                action="open_url",
                url="https://example.com/api?token=abc123secret&user=me",
                description="Call private endpoint",
            ),
            Step(
                step_id="s3",
                action="open_url",
                url="https://example.com/public",
                description="Public page",
            ),
        ],
    )


def _machine_specific_workflow() -> Workflow:
    return Workflow(
        workflow_id="wf_machine",
        name="Machine Specific",
        description="Uses local files and desktop.",
        version=1,
        steps=[
            Step(step_id="s1", action="copy_file", target="C:\\Data\\input.csv", value="C:\\Data\\output.csv"),
            Step(step_id="s2", action="read_csv", target="C:\\Data\\input.csv", description="Read input"),
            Step(step_id="s3", action="desktop_click", target="1234,567", description="Click desktop"),
        ],
    )


# ---------------------------------------------------------------------------
# ZIP structure
# ---------------------------------------------------------------------------

def test_export_zip_has_exactly_two_entries():
    wf = _sample_workflow()
    data = export_workflow(wf)

    with zipfile.ZipFile(io.BytesIO(data)) as zf:
        names = sorted(zf.namelist())
        assert names == ["manifest.json", "workflow.yaml"]

        # Both entries parse.
        yaml_text = zf.read("workflow.yaml").decode("utf-8")
        manifest = json.loads(zf.read("manifest.json").decode("utf-8"))
        assert yaml_text.strip()
        assert isinstance(manifest, dict)


# ---------------------------------------------------------------------------
# YAML round-trip
# ---------------------------------------------------------------------------

def test_export_workflow_yaml_round_trips():
    from automation.models import Workflow as Wf

    wf = _sample_workflow()
    data = export_workflow(wf)

    with zipfile.ZipFile(io.BytesIO(data)) as zf:
        yaml_text = zf.read("workflow.yaml").decode("utf-8")

    loaded = Wf.from_yaml(yaml_text)
    assert loaded.workflow_id == wf.workflow_id
    assert loaded.name == wf.name
    assert loaded.description == wf.description
    assert loaded.version == wf.version
    assert loaded.timeout == wf.timeout
    assert loaded.expected_outcome == wf.expected_outcome
    assert len(loaded.steps) == len(wf.steps)
    for orig, loaded_step in zip(wf.steps, loaded.steps):
        assert loaded_step.step_id == orig.step_id
        assert loaded_step.action == orig.action
        assert loaded_step.target == orig.target
        assert loaded_step.value == orig.value
        assert loaded_step.url == orig.url
        assert loaded_step.description == orig.description
        assert loaded_step.timeout == orig.timeout
        assert loaded_step.retry_count == orig.retry_count
        assert loaded_step.expected_result == orig.expected_result
        assert loaded_step.requires_manual == orig.requires_manual
        assert loaded_step.sensitive == orig.sensitive


# ---------------------------------------------------------------------------
# Manifest metadata and flags
# ---------------------------------------------------------------------------

def test_manifest_has_version_and_metadata():
    wf = _sample_workflow()
    data = export_workflow(wf)

    with zipfile.ZipFile(io.BytesIO(data)) as zf:
        manifest = json.loads(zf.read("manifest.json").decode("utf-8"))

    assert manifest["format"] == FORMAT_ID
    assert manifest["format_version"] == FORMAT_VERSION
    assert "exported_at" in manifest
    assert manifest["workflow_id"] == wf.workflow_id
    assert manifest["name"] == wf.name
    assert manifest["description"] == wf.description
    assert manifest["version"] == wf.version
    assert manifest["step_count"] == len(wf.steps)


def test_manifest_actions_and_flags():
    wf = _machine_specific_workflow()
    data = export_workflow(wf)

    with zipfile.ZipFile(io.BytesIO(data)) as zf:
        manifest = json.loads(zf.read("manifest.json").decode("utf-8"))

    assert "copy_file" in manifest["actions"]
    assert "read_csv" in manifest["actions"]
    assert "desktop_click" in manifest["actions"]
    assert manifest["file_or_csv_steps"] == 2
    assert manifest["desktop_steps"] == 1


def test_manifest_sensitive_steps_flag():
    wf = _sample_workflow()
    wf.steps[0].sensitive = True
    data = export_workflow(wf)

    with zipfile.ZipFile(io.BytesIO(data)) as zf:
        manifest = json.loads(zf.read("manifest.json").decode("utf-8"))

    assert manifest["sensitive_steps"] == 1


# ---------------------------------------------------------------------------
# Non-mutation
# ---------------------------------------------------------------------------

def test_export_does_not_mutate_workflow(db: Database):
    wf = _sample_workflow()
    before = wf.to_dict()

    export_workflow(wf)

    assert wf.to_dict() == before
    assert db.get_workflow(wf.workflow_id) is None  # export never touches DB


def test_export_to_path_writes_only_two_files(tmp_path: Path):
    wf = _sample_workflow()
    dest = tmp_path / "exports" / "my_flow.zip"
    export_workflow_to_path(wf, dest)

    assert dest.exists()
    with zipfile.ZipFile(dest) as zf:
        assert sorted(zf.namelist()) == ["manifest.json", "workflow.yaml"]


# ---------------------------------------------------------------------------
# Sensitive-value detection
# ---------------------------------------------------------------------------

def test_detect_sensitive_values_finds_credential():
    wf = _sensitive_workflow()
    findings = detect_sensitive_values(wf)

    step_ids = {f["step_id"] for f in findings}
    assert "s1" in step_ids  # api_key value
    assert "s2" in step_ids  # token in URL query
    # s3 has a public URL with no private params -> no finding
    assert "s3" not in step_ids


def test_detect_sensitive_values_empty_for_clean_workflow():
    wf = _sample_workflow()
    findings = detect_sensitive_values(wf)
    assert findings == []


def test_manifest_flags_has_sensitive_values():
    wf = _sensitive_workflow()
    data = export_workflow(wf)

    with zipfile.ZipFile(io.BytesIO(data)) as zf:
        manifest = json.loads(zf.read("manifest.json").decode("utf-8"))

    assert manifest["has_sensitive_values"] is True
    assert len(manifest["sensitive_findings"]) == 2


def test_manifest_no_sensitive_values_for_clean_workflow():
    wf = _sample_workflow()
    data = export_workflow(wf)

    with zipfile.ZipFile(io.BytesIO(data)) as zf:
        manifest = json.loads(zf.read("manifest.json").decode("utf-8"))

    assert manifest["has_sensitive_values"] is False
    assert manifest["sensitive_findings"] == []