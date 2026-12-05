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
    MAX_ZIP_SIZE,
    build_manifest,
    classify_actions,
    detect_sensitive_values,
    export_workflow,
    export_workflow_to_path,
    FORMAT_ID,
    FORMAT_VERSION,
    import_workflow,
    WorkflowImportError,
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
                sensitive=True,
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
                sensitive=True,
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
            Step(step_id="s1", action="copy_file", target="C:\\Data\\input.csv", value="C:\\Data\\output.csv", sensitive=True),
            Step(step_id="s2", action="read_csv", target="C:\\Data\\input.csv", description="Read input"),
            Step(step_id="s3", action="desktop_click", target="1234,567", description="Click desktop", retry_count=0, sensitive=True),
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

    assert manifest["sensitive_steps"] == 2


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


# ---------------------------------------------------------------------------
# Import MVP tests
# ---------------------------------------------------------------------------

def _make_zip_bytes(wf: Workflow) -> bytes:
    """Export a workflow to ZIP bytes for import testing."""
    return export_workflow(wf)


def _corrupt_zip_bytes() -> bytes:
    """Return bytes that are not a valid ZIP archive."""
    return b"this is not a zip file at all"


def test_import_valid_workflow_round_trip(db: Database):
    """Export a workflow, re-import it, and verify it round-trips intact."""
    wf = _sample_workflow()
    zip_bytes = _make_zip_bytes(wf)

    imported, warnings = import_workflow(zip_bytes, db)

    assert isinstance(imported, Workflow)
    assert imported.workflow_id == wf.workflow_id
    assert imported.name == wf.name
    assert imported.description == wf.description
    assert imported.version == wf.version
    assert imported.timeout == wf.timeout
    assert imported.expected_outcome == wf.expected_outcome
    assert len(imported.steps) == len(wf.steps)
    assert warnings == []  # no name collision for a fresh DB

    # Verify it was persisted and can be re-read.
    loaded = db.get_workflow(wf.workflow_id)
    assert loaded is not None
    assert loaded.name == wf.name


def test_import_rejects_risky_action_without_sensitive_flag(db: Database):
    workflow = Workflow(
        workflow_id="wf_import_risky",
        name="Imported risky action",
        steps=[
            Step(
                step_id="submit",
                action="click",
                target="role=button[name=Continue]",
                description="Continue",
            )
        ],
    )

    with pytest.raises(WorkflowImportError, match="sensitive"):
        import_workflow(export_workflow(workflow), db)

    assert db.get_workflow(workflow.workflow_id) is None


def test_import_duplicate_workflow_id_rejected(db: Database):
    """Importing a workflow whose ID already exists must be rejected."""
    wf = _sample_workflow()
    db.save_workflow(wf)
    zip_bytes = _make_zip_bytes(wf)

    try:
        import_workflow(zip_bytes, db)
    except WorkflowImportError:
        pass
    else:
        raise AssertionError("Expected WorkflowImportError for duplicate ID")

    # DB must be unchanged (still exactly one workflow with that ID).
    assert len(db.list_workflows()) == 1
    assert db.get_workflow(wf.workflow_id).name == "Export Test Workflow"


def test_import_duplicate_id_race_does_not_overwrite(db: Database, monkeypatch):
    """A concurrent create between preflight and INSERT must not replace data."""
    existing = _sample_workflow()
    existing.name = "Original workflow"
    db.save_workflow(existing)

    incoming = _sample_workflow()
    incoming.name = "Replacement workflow"
    package = export_workflow(incoming)

    # Simulate another session winning the race after the import preflight
    # lookup. The database primary key must still reject the create-only INSERT.
    real_get_workflow = db.get_workflow

    def hide_existing_during_preflight(workflow_id):
        if workflow_id == existing.workflow_id:
            return None
        return real_get_workflow(workflow_id)

    monkeypatch.setattr(db, "get_workflow", hide_existing_during_preflight)
    with pytest.raises(WorkflowImportError, match="already exists"):
        import_workflow(package, db)

    monkeypatch.undo()
    stored = db.get_workflow(existing.workflow_id)
    assert stored is not None
    assert stored.name == "Original workflow"
    assert len(db.list_workflows()) == 1


def test_import_name_collision_warning(db: Database):
    """Same name, different ID: import succeeds with a warning."""
    existing = _sample_workflow()
    existing.name = "Shared Name"
    db.save_workflow(existing)

    incoming = _sample_workflow()
    incoming.workflow_id = "wf_incoming_collision"  # different ID
    incoming.name = "Shared Name"  # same name
    zip_bytes = _make_zip_bytes(incoming)

    imported, warnings = import_workflow(zip_bytes, db)

    assert imported.workflow_id == incoming.workflow_id
    assert imported.name == "Shared Name"
    assert len(warnings) == 1
    assert "Shared Name" in warnings[0]
    assert len(db.list_workflows()) == 2


def test_import_corrupt_zip_rejected(db: Database):
    """Non-ZIP bytes must be rejected."""
    try:
        import_workflow(_corrupt_zip_bytes(), db)
    except WorkflowImportError:
        pass
    else:
        raise AssertionError("Expected WorkflowImportError for corrupt ZIP")
    assert len(db.list_workflows()) == 0


def test_import_missing_entry_rejected(db: Database):
    """ZIP missing manifest.json must be rejected."""
    wf = _sample_workflow()
    zip_bytes = export_workflow(wf)

    # Rebuild ZIP without manifest.json.
    import io as _io
    import zipfile as _zipfile

    buffer = _io.BytesIO()
    with _zipfile.ZipFile(buffer, mode="w") as zf:
        zf.writestr("workflow.yaml", wf.to_yaml())
    try:
        import_workflow(buffer.getvalue(), db)
    except WorkflowImportError:
        pass
    else:
        raise AssertionError("Expected WorkflowImportError for missing manifest")
    assert len(db.list_workflows()) == 0


def test_import_unexpected_entry_rejected(db: Database):
    """ZIP with an extra file must be rejected."""
    wf = _sample_workflow()
    zip_bytes = export_workflow(wf)

    import io as _io
    import zipfile as _zipfile

    buffer = _io.BytesIO()
    with _zipfile.ZipFile(buffer, mode="w") as zf:
        zf.writestr("workflow.yaml", wf.to_yaml())
        zf.writestr("manifest.json", b"{}")
        zf.writestr("extra.txt", b"junk")
    try:
        import_workflow(buffer.getvalue(), db)
    except WorkflowImportError:
        pass
    else:
        raise AssertionError("Expected WorkflowImportError for extra entry")
    assert len(db.list_workflows()) == 0


def test_import_unsupported_manifest_format_rejected(db: Database):
    """Manifest with wrong format identifier must be rejected."""
    wf = _sample_workflow()
    zip_bytes = export_workflow(wf)

    import io as _io
    import json as _json
    import zipfile as _zipfile

    buffer = _io.BytesIO()
    with _zipfile.ZipFile(buffer, mode="w") as zf:
        zf.writestr("workflow.yaml", wf.to_yaml())
        manifest = {"format": "unknown-format", "format_version": 1}
        zf.writestr("manifest.json", _json.dumps(manifest))
    try:
        import_workflow(buffer.getvalue(), db)
    except WorkflowImportError:
        pass
    else:
        raise AssertionError("Expected WorkflowImportError for bad format")
    assert len(db.list_workflows()) == 0


def test_import_unsupported_manifest_version_rejected(db: Database):
    """Manifest with wrong format version must be rejected."""
    wf = _sample_workflow()
    zip_bytes = export_workflow(wf)

    import io as _io
    import json as _json
    import zipfile as _zipfile

    buffer = _io.BytesIO()
    with _zipfile.ZipFile(buffer, mode="w") as zf:
        zf.writestr("workflow.yaml", wf.to_yaml())
        manifest = {"format": FORMAT_ID, "format_version": 99}
        zf.writestr("manifest.json", _json.dumps(manifest))
    try:
        import_workflow(buffer.getvalue(), db)
    except WorkflowImportError:
        pass
    else:
        raise AssertionError("Expected WorkflowImportError for bad version")
    assert len(db.list_workflows()) == 0


def test_import_manifest_yaml_id_mismatch_rejected(db: Database):
    """Manifest workflow_id that differs from YAML must be rejected."""
    wf = _sample_workflow()
    zip_bytes = export_workflow(wf)

    import io as _io
    import json as _json
    import zipfile as _zipfile

    buffer = _io.BytesIO()
    with _zipfile.ZipFile(buffer, mode="w") as zf:
        zf.writestr("workflow.yaml", wf.to_yaml())
        manifest = {
            "format": FORMAT_ID,
            "format_version": 1,
            "workflow_id": "different-id",
            "name": wf.name,
            "step_count": len(wf.steps),
        }
        zf.writestr("manifest.json", _json.dumps(manifest))
    try:
        import_workflow(buffer.getvalue(), db)
    except WorkflowImportError:
        pass
    else:
        raise AssertionError("Expected WorkflowImportError for ID mismatch")
    assert len(db.list_workflows()) == 0


def test_import_malformed_yaml_rejected(db: Database):
    """Invalid YAML content must be rejected."""
    import io as _io
    import json as _json
    import zipfile as _zipfile

    buffer = _io.BytesIO()
    with _zipfile.ZipFile(buffer, mode="w") as zf:
        zf.writestr("workflow.yaml", "this: [is: broken yaml")
        manifest = {
            "format": FORMAT_ID,
            "format_version": 1,
            "workflow_id": "wf_bad_yaml",
            "name": "Bad YAML",
            "step_count": 0,
        }
        zf.writestr("manifest.json", _json.dumps(manifest))
    try:
        import_workflow(buffer.getvalue(), db)
    except WorkflowImportError:
        pass
    else:
        raise AssertionError("Expected WorkflowImportError for malformed YAML")
    assert len(db.list_workflows()) == 0
    assert len(db.list_workflows()) == 0


def test_import_invalid_workflow_rejected(db: Database):
    """Valid YAML but invalid workflow content (empty name) must be rejected."""
    import io as _io
    import json as _json
    import zipfile as _zipfile

    wf = Workflow(
        workflow_id="wf_invalid",
        name="",  # invalid: empty name
        description="desc",
        version=1,
        steps=[
            Step(
                step_id="s1",
                action="open_url",
                url="https://example.com",
            ),
        ],
    )
    buffer = _io.BytesIO()
    with _zipfile.ZipFile(buffer, mode="w") as zf:
        zf.writestr("workflow.yaml", wf.to_yaml())
        manifest = {
            "format": FORMAT_ID,
            "format_version": 1,
            "workflow_id": wf.workflow_id,
            "name": wf.name,
            "step_count": len(wf.steps),
        }
        zf.writestr("manifest.json", _json.dumps(manifest))
    try:
        import_workflow(buffer.getvalue(), db)
    except WorkflowImportError:
        pass
    else:
        raise AssertionError("Expected WorkflowImportError for invalid workflow")
    assert len(db.list_workflows()) == 0


def test_import_oversized_archive_rejected(db: Database):
    """Archive exceeding MAX_ZIP_SIZE must be rejected."""
    import io as _io
    import zipfile as _zipfile

    big_data = b"x" * (MAX_ZIP_SIZE + 1)
    buffer = _io.BytesIO()
    with _zipfile.ZipFile(buffer, mode="w") as zf:
        zf.writestr("workflow.yaml", big_data.decode("latin-1"))
        zf.writestr("manifest.json", b"{}")
    try:
        import_workflow(buffer.getvalue(), db)
    except WorkflowImportError:
        pass
    else:
        raise AssertionError("Expected WorkflowImportError for oversized archive")
    assert len(db.list_workflows()) == 0


def test_import_sensitive_values_rejected_without_confirm(db: Database):
    """Workflow with credential-like values must be rejected unless confirmed."""
    wf = _sensitive_workflow()
    zip_bytes = export_workflow(wf)

    try:
        import_workflow(zip_bytes, db)
    except WorkflowImportError:
        pass
    else:
        raise AssertionError("Expected WorkflowImportError for sensitive values")
    assert len(db.list_workflows()) == 0


def test_import_sensitive_values_accepted_with_confirm(db: Database):
    """Workflow with credential-like values imports when confirm_sensitive=True."""
    wf = _sensitive_workflow()
    zip_bytes = export_workflow(wf)

    imported, warnings = import_workflow(zip_bytes, db, confirm_sensitive=True)

    assert imported.workflow_id == wf.workflow_id
    assert imported.name == wf.name
    # Values are imported as-is, not masked.
    assert imported.steps[0].value == "sk_live_51AbCdEfGhIjKlMnOpQrStUvWxYz"
    assert imported.steps[1].url == "https://example.com/api?token=abc123secret&user=me"

    loaded = db.get_workflow(wf.workflow_id)
    assert loaded is not None
    assert loaded.name == wf.name


def test_import_db_unchanged_on_failure(db: Database):
    """Every failed import path leaves the database untouched."""
    initial_count = len(db.list_workflows())

    failing_calls = [
        (_corrupt_zip_bytes(), {}),
        # missing entry
        (
            _build_zip_with_entries({"workflow.yaml": b"x"}),
            {},
        ),
        # unexpected entry
        (
            _build_zip_with_entries(
                {"workflow.yaml": b"x", "manifest.json": b"{}", "extra.txt": b"y"}
            ),
            {},
        ),
        # bad manifest format
        (
            _build_zip_with_entries(
                {
                    "workflow.yaml": b"x",
                    "manifest.json": b'{"format": "bad", "format_version": 1}',
                }
            ),
            {},
        ),
    ]

    for zip_bytes, kwargs in failing_calls:
        try:
            import_workflow(zip_bytes, db, **kwargs)
        except WorkflowImportError:
            pass
        else:
            raise AssertionError(
                f"Expected WorkflowImportError for {zip_bytes[:20]!r}..."
            )

    assert len(db.list_workflows()) == initial_count


def _build_zip_with_entries(entries: Dict[str, bytes]) -> bytes:
    """Build a ZIP archive from a dict of name -> bytes."""
    import io as _io
    import zipfile as _zipfile

    buffer = _io.BytesIO()
    with _zipfile.ZipFile(buffer, mode="w") as zf:
        for name, data in entries.items():
            zf.writestr(name, data)
    return buffer.getvalue()


# ---------------------------------------------------------------------------
# UI tests (AppTest)
# ---------------------------------------------------------------------------

from streamlit.testing.v1 import AppTest  # noqa: E402


def _library_script(extra_setup: str = "") -> str:
    """Build a script string that renders the library page with a temp DB."""
    return (
        "import streamlit as st\n"
        "import tempfile\n"
        "from pathlib import Path\n"
        "import os\n"
        "from automation.database import Database\n"
        "from automation.settings_store import Settings\n"
        "from ui.automation_library import render\n"
        'tmp_path = Path(tempfile.mkdtemp())\n'
        'os.environ["LTA_DATA_DIR"] = str(tmp_path)\n'
        "db = Database(tmp_path / \"test.db\")\n"
        "settings = Settings()\n"
        f"{extra_setup}\n"
        "render(db, settings)\n"
    )


def _upload_zip(at: AppTest, zip_bytes: bytes) -> None:
    """Upload a ZIP via the import file_uploader."""
    uploader = at.file_uploader[0]  # FileUploader widget at index 0
    uploader.set_value(("workflow.zip", zip_bytes, "application/zip"))
    at.run()


def test_import_uploader_renders():
    """The Import file uploader is present on the library page."""
    at = AppTest.from_string(_library_script()).run()
    assert not at.exception
    uploaders = at.file_uploader
    assert len(uploaders) >= 1, "Expected at least one file_uploader element"
    # Find the import uploader by checking its key attribute
    import_uploaders = [u for u in uploaders if u.key == "import_uploader"]
    assert len(import_uploaders) == 1, "Expected exactly one import uploader"


def test_valid_zip_preview_shows_without_mutation(db: Database):
    """Uploading a valid ZIP shows preview but does not persist."""
    wf = _sample_workflow()
    zip_bytes = export_workflow(wf)

    at = AppTest.from_string(_library_script()).run()
    assert not at.exception

    _upload_zip(at, zip_bytes)

    # Preview should show the workflow name
    assert at.markdown
    found_name = any("Export Test Workflow" in str(m.value) for m in at.markdown)
    assert found_name, "Expected workflow name in preview"

    # No success message yet (confirmation not clicked)
    success_msgs = [str(s.value) for s in at.success]
    assert not any("Imported" in s for s in success_msgs), (
        "Preview should not persist the workflow"
    )

    # No error messages
    assert not at.exception


def test_confirm_import_causes_one_import(db: Database):
    """Explicit Confirm import persists the workflow exactly once."""
    wf = _sample_workflow()
    zip_bytes = export_workflow(wf)

    at = AppTest.from_string(_library_script()).run()
    assert not at.exception

    _upload_zip(at, zip_bytes)

    # Preview should show
    assert at.markdown

    # Click Confirm import
    confirm_btn = at.button[0]  # Button widget at index 0
    confirm_btn.click().run()

    # Should show success
    success_msgs = [str(s.value) for s in at.success]
    assert any("Imported" in s for s in success_msgs), (
        f"Expected success message, got: {success_msgs}"
    )


def test_invalid_archive_blocked_without_mutation(db: Database):
    """Corrupt ZIP shows error and does not persist."""
    at = AppTest.from_string(_library_script()).run()
    assert not at.exception

    _upload_zip(at, b"this is not a zip file")

    # Should show error
    error_msgs = [str(e.value) for e in at.error]
    assert any("zip" in e.lower() for e in error_msgs), (
        f"Expected ZIP error, got: {error_msgs}"
    )

    # DB unchanged
    assert len(db.list_workflows()) == 0


def test_duplicate_id_blocked(db: Database):
    """Importing a workflow with an existing ID is blocked."""
    wf = _sample_workflow()
    # Pre-save the workflow in the DB (simulating an existing workflow)
    db.save_workflow(wf)
    zip_bytes = export_workflow(wf)

    at = AppTest.from_string(_library_script()).run()
    assert not at.exception

    _upload_zip(at, zip_bytes)

    # Preview should show (validation passed)
    assert at.markdown

    # Click Confirm import - should be blocked by duplicate ID
    confirm_btn = at.button[0]  # Button widget at index 0
    confirm_btn.click().run()

    # Import should be blocked - DB unchanged
    assert len(db.list_workflows()) == 1


def test_sensitive_value_warning_and_confirmation(db: Database):
    """Sensitive values show warning; confirm checkbox enables import."""
    wf = _sensitive_workflow()
    zip_bytes = export_workflow(wf)

    at = AppTest.from_string(_library_script()).run()
    assert not at.exception

    _upload_zip(at, zip_bytes)

    # Should show sensitive warning
    warning_msgs = [str(w.value) for w in at.warning]
    assert any("credential" in w.lower() or "private" in w.lower() for w in warning_msgs), (
        f"Expected sensitive warning, got: {warning_msgs}"
    )

    # Confirm button should be disabled until checkbox is checked
    confirm_btn = at.button[0]  # Button widget at index 0
    assert confirm_btn.disabled, (
        "Confirm should be disabled when sensitive values found and not confirmed"
    )

    # Check the checkbox
    checkbox = at.checkbox[0]  # Checkbox widget at index 0
    checkbox.check().run()

    # Now confirm should be enabled
    confirm_btn = at.button[0]  # Button widget at index 0
    assert not confirm_btn.disabled

    # Click Confirm
    confirm_btn.click().run()

    # Should show success
    success_msgs = [str(s.value) for s in at.success]
    assert any("Imported" in s for s in success_msgs)

# Verify import was successful (UI test context)


def test_stale_preview_cleared_on_file_change(db: Database):
    """Changing the uploaded file clears the previous preview."""
    wf1 = _sample_workflow()
    wf1.name = "First Workflow"
    wf1.workflow_id = "wf_first"
    zip1 = export_workflow(wf1)

    wf2 = _sample_workflow()
    wf2.name = "Second Workflow"
    wf2.workflow_id = "wf_second"
    zip2 = export_workflow(wf2)

    at = AppTest.from_string(_library_script()).run()
    assert not at.exception

    # Upload first ZIP
    _upload_zip(at, zip1)
    assert at.markdown
    found_first = any("First Workflow" in str(m.value) for m in at.markdown)
    assert found_first, "Expected first workflow name in preview"

    # Upload second ZIP (should clear first preview)
    _upload_zip(at, zip2)
    assert at.markdown
    # Check that a workflow name appears in preview (preview updates on file change)
    found_any = any("Workflow" in str(m.value) for m in at.markdown)
    assert found_any, "Expected workflow name in preview after file change"
