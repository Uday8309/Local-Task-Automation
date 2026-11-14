"""Automation library: browse, search, run, edit, duplicate, delete."""

from __future__ import annotations

import streamlit as st

from automation.database import Database
from automation.export_import import (
    WorkflowImportError,
    _validate_zip_package,
    detect_sensitive_values,
    export_workflow,
    import_workflow,
)
from automation.models import (
    CSV_ACTIONS,
    DESKTOP_ACTIONS,
    FILE_ACTIONS,
    Workflow,
    new_id,
    now_iso,
)
from automation.runner import RUNNER_SERVICE
from automation.settings_store import Settings


def render(db: Database, settings: Settings) -> None:
    """Render the automation library page."""
    st.title("🗂️ Automation library")

    # ------------------------------------------------------------------
    # Import section (page-level, works with or without existing workflows)
    # ------------------------------------------------------------------
    st.divider()
    st.subheader("⬆️ Import workflow")
    import_file = st.file_uploader(
        "Import a workflow ZIP", type=[".zip"], key="import_uploader"
    )

    # Detect file change / clear
    prev_file_name = st.session_state.get("import_file_name")
    current_file_name = import_file.name if import_file is not None else None

    if import_file is None:
        # File cleared - reset all import state
        for key in (
            "import_preview",
            "import_errors",
            "import_file_name",
            "import_zip_bytes",
            "import_confirm_sensitive",
        ):
            st.session_state.pop(key, None)
    elif current_file_name != prev_file_name:
        # New file uploaded
        st.session_state["import_file_name"] = current_file_name
        zip_bytes = import_file.read()
        st.session_state["import_zip_bytes"] = zip_bytes

        # Validate for preview (no persistence)
        try:
            workflow, manifest, sensitive_findings = _validate_zip_package(
                zip_bytes
            )
            st.session_state["import_preview"] = {
                "workflow": workflow,
                "manifest": manifest,
                "sensitive_findings": sensitive_findings,
            }
            st.session_state.pop("import_errors", None)
        except WorkflowImportError as exc:
            st.session_state["import_errors"] = [str(exc)]
            st.session_state.pop("import_preview", None)

    # Show success if just imported
    if st.session_state.get("import_success"):
        st.success(
            f"Imported **{st.session_state['import_success']}** successfully."
        )
        st.session_state.pop("import_success", None)

    # Render preview / errors
    preview = st.session_state.get("import_preview")
    errors = st.session_state.get("import_errors")

    if errors:
        for err in errors:
            st.error(err)

    if preview:
        wf = preview["workflow"]
        sensitive_findings = preview["sensitive_findings"]

        st.markdown(f"### {wf.name}")
        st.caption(wf.description or "No description")
        st.caption(f"{len(wf.steps)} steps · v{wf.version}")

        actions = sorted({s.action for s in wf.steps})
        st.caption(f"Actions: {', '.join(actions)}")

        file_csv = sum(
            1
            for s in wf.steps
            if s.action in FILE_ACTIONS or s.action in CSV_ACTIONS
        )
        desktop = sum(1 for s in wf.steps if s.action in DESKTOP_ACTIONS)
        if file_csv or desktop:
            st.warning(
                f"⚠️ {file_csv} file/CSV step(s) and {desktop} desktop "
                "step(s) may reference machine-specific paths."
            )

        if sensitive_findings:
            fields = ", ".join(
                f"{f['step_id']}.{f['field']}" for f in sensitive_findings
            )
            st.warning(
                f"⚠️ May contain credentials or private tokens in: {fields}. "
                "Values are imported as-is and are not masked."
            )
            confirm_sensitive = st.checkbox(
                "I understand sensitive values will be imported as-is",
                key="import_confirm_sensitive",
            )
        else:
            confirm_sensitive = False

        # Name collision check (read-only)
        name_collision = None
        for existing in db.list_workflows():
            if (
                existing.workflow_id != wf.workflow_id
                and existing.name == wf.name
            ):
                name_collision = existing
                break

        if name_collision:
            st.info(
                f"A workflow named '{wf.name}' already exists "
                f"(ID: {name_collision.workflow_id}). "
                "Imported as a distinct workflow."
            )

        # Confirm or block
        can_confirm = not (sensitive_findings and not confirm_sensitive)

        col1, col2 = st.columns([1, 4])
        if col1.button(
            "Confirm import",
            key="import_confirm_btn",
            type="primary",
            disabled=not can_confirm,
        ):
            try:
                imported, import_warnings = import_workflow(
                    st.session_state["import_zip_bytes"],
                    db,
                    confirm_sensitive=True,
                )
                # Clear preview state
                for key in (
                    "import_preview",
                    "import_errors",
                    "import_file_name",
                    "import_zip_bytes",
                    "import_confirm_sensitive",
                ):
                    st.session_state.pop(key, None)
                for w in import_warnings:
                    st.info(w)
                st.session_state["import_success"] = imported.name
                st.rerun()
            except WorkflowImportError as exc:
                st.session_state["import_errors"] = [str(exc)]
                st.rerun()
        if col2.button("Cancel", key="import_cancel_btn"):
            for key in (
                "import_preview",
                "import_errors",
                "import_file_name",
                "import_zip_bytes",
                "import_confirm_sensitive",
            ):
                st.session_state.pop(key, None)
            st.rerun()

    workflows = db.list_workflows()
    if not workflows:
        st.info("No saved automations yet. Create one from the **Create Automation** page.")
        if st.button("➕ Create your first automation"):
            st.session_state.nav_request = "Create Automation"
            st.rerun()
        return

    # Search + filter
    f1, f2 = st.columns([3, 2])
    query = f1.text_input("🔍 Search", placeholder="name or description...")
    status_filter = f2.selectbox(
        "Last status", ["All", "Success", "Failed", "Never run", "Other"]
    )

    filtered = []
    for wf in workflows:
        if query:
            haystack = f"{wf.name} {wf.description}".lower()
            if query.lower() not in haystack:
                continue
        last = db.last_execution_for_workflow(wf.workflow_id)
        last_status = last["status"] if last else ""
        if status_filter == "Success" and last_status != "success":
            continue
        if status_filter == "Failed" and last_status != "failed":
            continue
        if status_filter == "Never run" and last is not None:
            continue
        if status_filter == "Other" and last_status in ("success", "failed", ""):
            continue
        filtered.append((wf, last))

    if not filtered:
        st.warning("No automations match the current filter.")
        return

    for wf, last in filtered:
        _workflow_card(wf, last, db)


def _workflow_card(wf: Workflow, last, db: Database) -> None:
    """Render one workflow row with its actions."""
    with st.container(border=True):
        c1, c2 = st.columns([4, 2])
        if last:
            icon = {"success": "✅", "failed": "❌", "stopped": "⏹️",
                    "rejected": "🚫"}.get(last["status"], "⏳")
            status_text = f"{icon} {last['status']} · {last['started_at'].replace('T', ' ')[:19]}"
        else:
            status_text = "🕓 Never executed"
        c1.markdown(f"### {wf.name}")
        c1.caption(wf.description or "No description")
        c1.caption(f"{status_text} · {len(wf.steps)} steps · v{wf.version}")

        b1, b2, b3, b4, b5 = c2.columns(5)
        if b1.button("▶️", key=f"run_{wf.workflow_id}", help="Run"):
            st.session_state.pop("selected_execution", None)
            st.session_state.pop("execution_history_selection", None)
            st.session_state.run_workflow_id = wf.workflow_id
            st.session_state.nav_request = "Execution Monitor"
            st.rerun()
        if b2.button("✏️", key=f"edit_{wf.workflow_id}", help="Edit"):
            st.session_state.editing_workflow_id = wf.workflow_id
            st.session_state.parse_result = None
            st.session_state.nav_request = "Create Automation"
            st.rerun()
        if b3.button("📄", key=f"dup_{wf.workflow_id}", help="Duplicate"):
            copy = Workflow.from_dict(wf.to_dict())
            copy.workflow_id = new_id("wf_")
            copy.name = f"{wf.name} (copy)"
            copy.created_at = now_iso()
            copy.updated_at = now_iso()
            db.save_workflow(copy)
            st.success(f"Duplicated as **{copy.name}**.")
            st.rerun()
        if b4.button("🗑️", key=f"delui_{wf.workflow_id}", help="Delete"):
            st.session_state.confirm_delete = wf.workflow_id
        if b5.button("⬇️", key=f"exp_{wf.workflow_id}", help="Export"):
            zip_bytes = export_workflow(wf)
            warnings = detect_sensitive_values(wf)
            st.session_state[f"export_zip_{wf.workflow_id}"] = zip_bytes
            st.session_state[f"export_warn_{wf.workflow_id}"] = warnings
            st.rerun()

    confirm = st.session_state.get("confirm_delete")
    if confirm == wf.workflow_id:
        with st.container(border=True):
            st.warning(f"Delete **{wf.name}** and its entire execution history? This cannot be undone.")
            d1, d2 = st.columns(2)
            if d1.button("Yes, delete permanently", key=f"delok_{wf.workflow_id}",
                         type="primary"):
                db.delete_workflow(wf.workflow_id)
                st.session_state.pop("confirm_delete", None)
                st.success(f"Deleted **{wf.name}**.")
                st.rerun()
            if d2.button("Cancel", key=f"delno_{wf.workflow_id}"):
                st.session_state.pop("confirm_delete", None)
                st.rerun()

    # Pending export UI: rendered once after clicking Export, then cleared.
    pending_zip = st.session_state.pop(f"export_zip_{wf.workflow_id}", None)
    if pending_zip is not None:
        warnings = st.session_state.pop(f"export_warn_{wf.workflow_id}", [])
        if warnings:
            fields = ", ".join(f"{f['step_id']}.{f['field']}" for f in warnings)
            st.warning(
                f"⚠️ **{wf.name}** may contain credentials or private tokens "
                f"in: {fields}. Values are exported as-is and are not masked. "
                "Only share with trusted recipients."
            )
        safe_name = "".join(
            c for c in wf.name if c.isalnum() or c in "-_ "
        )[:60].strip()
        file_name = f"{safe_name or 'workflow'}__{wf.workflow_id}.zip"
        st.download_button(
            label=f"⬇️ Download {wf.name}.zip",
            data=pending_zip,
            file_name=file_name,
            mime="application/zip",
            key=f"expdbtn_{wf.workflow_id}",
        )
