"""Automation library: browse, search, run, edit, duplicate, delete."""

from __future__ import annotations

import streamlit as st

from automation.database import Database
from automation.export_import import detect_sensitive_values, export_workflow
from automation.models import Workflow, new_id, now_iso
from automation.runner import RUNNER_SERVICE
from automation.settings_store import Settings


def render(db: Database, settings: Settings) -> None:
    """Render the automation library page."""
    st.title("🗂️ Automation library")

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
