"""Teach a Task page: record browser actions and convert them to a workflow.

Follows the existing UI conventions: sidebar navigation, bordered
containers, emoji action buttons, explicit confirmation for destructive
actions, and hand-off to the existing Create Automation editor for the
final step-level review/validate/save flow.
"""

from __future__ import annotations

import time
from typing import Any, Dict, List

import streamlit as st

from automation.database import Database
from automation.generator import build_parse_result
from automation.recorder import (
    RECORDER_SERVICE,
    STATUS_BROWSER_CLOSED,
    STATUS_ERROR,
    STATUS_IDLE,
    STATUS_PAUSED,
    STATUS_RECORDING,
    STATUS_STARTING,
    STATUS_STOPPED,
)
from automation.settings_store import Settings
from automation.validator import validate_workflow

_STATUS_PILLS = {
    STATUS_IDLE: ("⚪ Idle", ""),
    STATUS_STARTING: ("🟠 Starting teaching browser…", "info"),
    STATUS_RECORDING: ("🔴 Recording - perform the task in the teaching browser", "error"),
    STATUS_PAUSED: ("⏸️ Paused - events are not being captured", "warning"),
    STATUS_STOPPED: ("✅ Stopped - review the captured actions below", "success"),
    STATUS_BROWSER_CLOSED: ("⚠️ Teaching browser was closed - review what was captured", "warning"),
    STATUS_ERROR: ("❌ Recording error", "error"),
}

_REVIEWABLE = (STATUS_STOPPED, STATUS_BROWSER_CLOSED, STATUS_ERROR)
_ACTIVE = (STATUS_STARTING, STATUS_RECORDING, STATUS_PAUSED)


def render(db: Database, settings: Settings) -> None:
    """Render the Teach a Task page."""
    st.title("🎓 Teach a Task")
    st.caption("Demonstrate the task once in a dedicated browser window; "
               "the captured actions become a reviewable, reusable workflow.")

    snap: Dict[str, Any] = RECORDER_SERVICE.snapshot()
    status = snap["status"]

    if status == STATUS_IDLE:
        _start_form(settings)
        return

    pill, alert = _STATUS_PILLS.get(status, (status, "info"))
    getattr(st, alert or "info")(pill)

    _status_row(snap)
    _controls(status)

    if snap["error"]:
        st.error(f"Recording error: {snap['error']}")
    if snap["warnings"]:
        with st.expander(f"⚠️ {len(snap['warnings'])} warning(s)", expanded=True):
            for warning in snap["warnings"]:
                st.caption(f"• {warning}")

    if status in _ACTIVE:
        st.info("Use the dedicated Chromium window that just opened. Log in and "
                "navigate yourself if needed - nothing is executed automatically. "
                "Come back here to pause, stop or discard.")
        time.sleep(1.2)
        st.rerun()

    if status in _REVIEWABLE:
        if not snap["actions"]:
            st.warning("No actions were captured. Start a new session, or discard.")
            if st.button("🗑️ Discard empty session"):
                RECORDER_SERVICE.discard()
                st.rerun()
            return
        _timeline(snap)
        _convert(snap, db, settings)


def _start_form(settings: Settings) -> None:
    """Setup form shown when no teaching session exists."""
    with st.container(border=True):
        name = st.text_input("Task name", placeholder="Download monthly report")
        description = st.text_area("Description", height=80)
        start_url = st.text_input(
            "Starting URL (optional)", placeholder="https://example.com/reports"
        )
        record_values = st.checkbox(
            "Record input values for non-sensitive fields",
            value=False,
            help="Off by default: typed values and dropdown choices are withheld "
                 "and must be entered during review. Passwords, OTPs and payment "
                 "fields are NEVER recorded, even when this is on.",
        )
        st.caption("The recording happens in an isolated, visible Chromium window "
                   "with its own profile. Only events inside that window are "
                   "captured; no keystrokes are recorded globally.")
        if st.button("🔴 Start teaching session", type="primary",
                     disabled=not name.strip()):
            try:
                RECORDER_SERVICE.start(
                    name.strip(), description.strip(), settings,
                    start_url=start_url.strip(), record_values=record_values,
                )
            except ValueError as exc:
                st.error(str(exc))
            st.rerun()


def _status_row(snap: Dict[str, Any]) -> None:
    """Status, counter and current page of the session."""
    c1, c2, c3 = st.columns([2, 2, 3])
    c1.metric("Captured actions", snap["count"])
    c2.metric("Session started", (snap["started_at"] or "—").replace("T", " ")[:19])
    c3.caption(f"Current page: {snap['last_url'] or '—'}")

def _controls(status: str) -> None:
    """Recording controls: pause / resume / stop / discard."""
    cols = st.columns(4)
    if status == STATUS_RECORDING:
        if cols[0].button("⏸️ Pause", use_container_width=True):
            RECORDER_SERVICE.pause()
            st.rerun()
    if status == STATUS_PAUSED:
        if cols[0].button("▶️ Resume", use_container_width=True):
            RECORDER_SERVICE.resume()
            st.rerun()
    if status in (STATUS_RECORDING, STATUS_PAUSED, STATUS_STARTING):
        if cols[1].button("⏹️ Stop recording", type="primary", use_container_width=True):
            RECORDER_SERVICE.stop()
            st.rerun()
    # Discard (with confirmation) - available for any non-idle session.
    if cols[2].button("🗑️ Discard…", use_container_width=True):
        st.session_state.confirm_discard = True
        st.rerun()
    if st.session_state.get("confirm_discard"):
        st.warning("Discard this recording? The captured actions will be "
                   "permanently deleted and cannot be converted.")
        d1, d2 = st.columns(2)
        if d1.button("Yes, discard it", type="primary", key="discard_yes"):
            RECORDER_SERVICE.discard()
            st.session_state.pop("confirm_discard", None)
            st.rerun()
        if d2.button("Cancel", key="discard_no"):
            st.session_state.pop("confirm_discard", None)
            st.rerun()


def _timeline(snap: Dict[str, Any]) -> None:
    """Action timeline with editable details, reorder and removal."""
    st.subheader(f"📋 Captured actions ({snap['count']})")
    actions: List[Dict[str, Any]] = snap["actions"]
    readonly = snap["status"] in _ACTIVE

    for index, action in enumerate(actions):
        kind_icons = {
            "navigate": "🌐", "click": "🖱️", "fill": "⌨️", "select": "🔽",
            "check": "☑️", "uncheck": "⬜", "submit": "📤", "download": "⬇️",
        }
        icon = kind_icons.get(action["kind"], "•")
        subject = (action["accessible_name"] or action["label"]
                   or action["placeholder"] or action["text"]
                   or action["element_id"] or action["page_url"])
        title = f"{index+1}. {icon} {action['kind']}: {subject[:70]}"
        with st.expander(title):
            m1, m2 = st.columns(2)
            m1.caption(f"Captured: {action['timestamp']}")
            m2.caption(f"Page: {action['page_url']}")
            if action["warning"]:
                st.caption(f"⚠️ {action['warning']}")

            meta_bits = [
                f"role={action['role']}" if action["role"] else "",
                f"name={action['accessible_name']!r}" if action["accessible_name"] else "",
                f"label={action['label']!r}" if action["label"] else "",
                f"placeholder={action['placeholder']!r}" if action["placeholder"] else "",
                f"id={action['element_id']!r}" if action["element_id"] else "",
                f"matches={action['selector_count']}",
            ]
            st.caption(" · ".join(b for b in meta_bits if b) or "no element metadata")

            if readonly:
                st.caption(f"value: {action['value']!r}"
                           f"{' (withheld)' if not action['value_recorded'] else ''}")
            else:
                _edit_action(action)

            b1, b2, b3 = st.columns(3)
            key = action["action_id"]
            if b1.button("⬆️", key=f"up_{key}", disabled=(index == 0 or readonly),
                         help="Move earlier"):
                RECORDER_SERVICE.move_action(key, -1)
                st.rerun()
            if b2.button("⬇️", key=f"down_{key}",
                         disabled=(index == len(actions) - 1 or readonly),
                         help="Move later"):
                RECORDER_SERVICE.move_action(key, +1)
                st.rerun()
            if b3.button("🗑️", key=f"rm_{key}", disabled=readonly, help="Remove step"):
                RECORDER_SERVICE.remove_action(key)
                st.rerun()


def _edit_action(action: Dict[str, Any]) -> None:
    """Editable details for one captured action."""
    key = action["action_id"]
    annotation = st.text_input(
        "Annotation", value=action["annotation"], key=f"ann_{key}",
        placeholder="e.g. wait for the confirmation dialog here",
    )
    name_override = st.text_input(
        "Accessible name override (fixes the locator)",
        value=action["accessible_name"], key=f"nm_{key}",
    )
    if action["sensitive"]:
        st.caption("🔐 Sensitive field - the value was never recorded and "
                   "cannot be entered here.")
        new_value = None
    else:
        new_value = st.text_input(
            "Value" + ("" if action["value_recorded"] else " (withheld - enter to record)"),
            value=action["value"], key=f"val_{key}",
        )
    if st.button("💾 Apply edits", key=f"apply_{key}"):
        try:
            RECORDER_SERVICE.update_action(
                key,
                annotation=annotation,
                value=new_value if (new_value != action["value"]) else None,
                accessible_name=(name_override
                                 if name_override != action["accessible_name"] else None),
            )
            st.rerun()
        except ValueError as exc:
            st.error(str(exc))


def _convert(snap: Dict[str, Any], db: Database, settings: Settings) -> None:
    """Convert captured actions -> workflow, preview, validate and save."""
    st.subheader("🔄 Convert to a workflow")
    st.caption("The conversion maps each action onto the existing workflow "
               "schema. Nothing runs during conversion - you review first.")

    if st.button("⚙️ Convert captured actions", type="primary"):
        from automation.recorder import CapturedAction

        actions = [CapturedAction.from_dict(a) for a in snap["actions"]]
        st.session_state.teach_parse_result = build_parse_result(
            actions,
            snap["task_name"],
            snap["task_description"],
            default_timeout=settings.timeout_seconds,
        )
        st.rerun()

    result = st.session_state.get("teach_parse_result")
    if result is None:
        return
    workflow = result.workflow
    manual_steps = workflow.manual_steps

    # --- Preview -------------------------------------------------------
    st.markdown(f"**Preview: {workflow.name} — {len(workflow.steps)} steps**")
    rows = []
    for i, step in enumerate(workflow.steps, start=1):
        rows.append({
            "#": i,
            "action": step.action or "(manual)",
            "target": step.target,
            "value": "•••" if step.sensitive else step.value,
            "url": step.url,
            "description": step.description[:70],
            "review": "⚠️ manual" if step.requires_manual else "",
        })
    st.dataframe(rows, use_container_width=True, hide_index=True)
    if manual_steps:
        st.warning(
            f"{len(manual_steps)} step(s) need manual review before this "
            "workflow can run. Open the full editor to fix or delete them."
        )
    for issue in result.issues:
        if issue.severity == "error":
            st.caption(f"⚠️ line {issue.line_number}: {issue.message}")

    # --- Validate ------------------------------------------------------
    errors = validate_workflow(workflow)
    v1, v2, v3 = st.columns([2, 2, 2])
    if errors:
        st.error("Validation failed:")
        for error in errors:
            st.caption(f"• {error}")
    else:
        st.success("Workflow is valid and ready to run.")

    if v1.button("🔁 Validate again", use_container_width=True):
        st.rerun()

    if v2.button("💾 Validate & save", type="primary", use_container_width=True,
                 disabled=bool(errors)):
        db.save_workflow(workflow)
        st.session_state.teach_parse_result = None
        st.session_state.pop("confirm_discard", None)
        st.success(f"Saved **{workflow.name}** to the automation library.")
        st.session_state.nav_request = "Automation Library"
        st.rerun()

    if v3.button("✏️ Open in full editor", use_container_width=True):
        st.session_state.parse_result = result
        st.session_state.pop("editing_workflow", None)
        st.session_state.editing_workflow_id = None
        st.session_state.nav_request = "Create Automation"
        st.rerun()

    with st.expander("📄 Generated workflow YAML"):
        st.code(workflow.to_yaml(), language="yaml")
