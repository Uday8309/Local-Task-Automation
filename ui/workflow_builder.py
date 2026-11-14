"""Visual workflow builder page.

A lightweight drag-free step editor on top of the existing workflow schema:
add/reorder/configure/remove steps, preview, validate, save and execute.
All conversions and validation live in automation/builder.py; this module
only renders widgets and session state.

Safety properties (never bypassed here):
* rows are converted with builder.step_from_row (ALLOWED_ACTIONS only);
* save/execute both run the existing validate_workflow first and surface
  every error/warning before anything can run;
* executing requires an explicit approval checkbox, plus the desktop
  approval flag when desktop actions are present;
* opening an existing workflow preserves its workflow_id.
"""

from __future__ import annotations

from typing import Any, Dict, List

import streamlit as st

from automation import builder as B
from automation.database import Database
from automation.models import Step, Workflow
from automation.runner import RUNNER_SERVICE
from automation.settings_store import Settings
from automation.validator import classify_step_risk, summarize_actions

_CONFIRM_REMOVE_KEY = "wfb_confirm_remove"


def _session_rows() -> List[Dict[str, Any]]:
    """The draft rows being edited in this session."""
    if "wfb_rows" not in st.session_state:
        st.session_state.wfb_rows = []
    return st.session_state.wfb_rows


def _session_meta() -> Dict[str, Any]:
    """Draft workflow metadata (id/name/description are kept stable)."""
    if "wfb_meta" not in st.session_state:
        st.session_state.wfb_meta = {
            "workflow_id": "",
            "created_at": "",
            "name": "My automation",
            "description": "",
            "timeout": 600,
            "expected_outcome": "",
        }
    return st.session_state.wfb_meta


def render(db: Database, settings: Settings) -> None:
    """Render the visual workflow builder page."""
    st.title("🧱 Visual workflow builder")
    st.caption(
        "Add, reorder and configure steps from the supported action set, "
        "then preview, validate and save using the existing workflow "
        "schema. Validation errors are shown before anything can run."
    )

    _open_toolbar(db)
    _metadata_form()
    _render_rows()
    _add_step_form()
    _sidebar_actions(db, settings)


def _open_toolbar(db: Database) -> None:
    """Create a new workflow or open an existing one (keeping its id)."""
    with st.container(border=True):
        c1, c2, c3 = st.columns([3, 2, 1])
        existing = db.list_workflows()
        if existing:
            by_id = {workflow.workflow_id: workflow for workflow in existing}
            labels = _workflow_option_labels(existing)
            options = [None, *by_id]
            if st.session_state.get("wfb_open") not in options:
                st.session_state["wfb_open"] = None
            selected_id = c2.selectbox(
                "Open existing",
                options=options,
                format_func=lambda workflow_id: (
                    "(new workflow)" if workflow_id is None
                    else labels[workflow_id]
                ),
                key="wfb_open",
            )
            if selected_id is not None:
                wf = by_id[selected_id]
                if st.session_state.get("wfb_loaded_id") != wf.workflow_id:
                    _load_workflow(wf)
        if c1.button("➕ New workflow", key="wfb_new"):
            _reset_draft()
            st.rerun()
        c3.caption(
            f"Editing: **{_session_meta()['name'] or '(unnamed)'}**  \n"
            f"`{_session_meta()['workflow_id'] or 'not saved yet'}`"
        )


def _reset_draft() -> None:
    """Start a blank draft with a fresh workflow id."""
    from automation.models import new_id
    st.session_state.wfb_rows = []
    st.session_state.wfb_meta = {
        "workflow_id": new_id("wf_"),
        "created_at": "",
        "name": "My automation",
        "description": "",
        "timeout": 600,
        "expected_outcome": "",
    }
    st.session_state.wfb_loaded_id = ""


def _load_workflow(wf: Workflow) -> None:
    """Load an existing workflow into the draft - id and timestamps kept."""
    st.session_state.wfb_rows = B.rows_from_steps(wf.steps)
    st.session_state.wfb_meta = {
        "workflow_id": wf.workflow_id,       # identity preserved
        "created_at": wf.created_at,
        "name": wf.name,
        "description": wf.description,
        "timeout": wf.timeout,
        "expected_outcome": wf.expected_outcome,
    }
    st.session_state.wfb_loaded_id = wf.workflow_id


# ---------------------------------------------------------------------------
# Workflow metadata
# ---------------------------------------------------------------------------
def _metadata_form() -> None:
    """Name / description / timeout / expected outcome for the draft."""
    meta = _session_meta()
    with st.container(border=True):
        c1, c2 = st.columns([3, 1])
        meta["name"] = c1.text_input("Workflow name", value=meta["name"],
                                     key="wfb_name")
        meta["timeout"] = c2.number_input(
            "Overall timeout (s)", min_value=30, max_value=7200,
            value=int(meta["timeout"]), key="wfb_timeout")
        meta["description"] = st.text_area(
            "Description", value=meta["description"], height=60,
            key="wfb_desc")
        meta["expected_outcome"] = st.text_input(
            "Expected outcome (optional page text checked at the end)",
            value=meta["expected_outcome"], key="wfb_outcome")


# ---------------------------------------------------------------------------
# Step rows: display, reorder, confirm-remove, inline edit
# ---------------------------------------------------------------------------
def _render_rows() -> None:
    """Render the current rows with per-row controls."""
    rows = _session_rows()
    st.subheader(f"Steps ({len(rows)})")
    if not rows:
        st.info("No steps yet - add one below.")
        return

    for index, row in enumerate(rows):
        # Legacy workflows may predate action-based approval flags. Keep the
        # visible status consistent with the same backend risk classifier
        # used by the builder conversion and validator.
        if classify_step_risk(Step.from_dict(row)):
            row["sensitive"] = True
        with st.container(border=True):
            head, controls = st.columns([6, 3])
            head.markdown(
                f"**{index + 1}. `{row['action']}`**")
            head.caption(
                f"{row.get('description') or '(no description)'} · "
                f"target=`{row.get('target', '')}` · "
                f"value=`{row.get('value', '')}` · "
                f"{'⚠️ sensitive' if row.get('sensitive') else 'normal'}")
            b1, b2, b3, b4 = controls.columns(4)
            if b1.button("⬆️", key=f"wfb_up_{index}",
                         disabled=index == 0, help="Move up"):
                st.session_state.wfb_rows = B.move_row(rows, index, -1)
                st.rerun()
            if b2.button("⬇️", key=f"wfb_down_{index}",
                         disabled=index == len(rows) - 1, help="Move down"):
                st.session_state.wfb_rows = B.move_row(rows, index, +1)
                st.rerun()
            if b3.button("✏️", key=f"wfb_edit_{index}", help="Edit in form"):
                st.session_state.wfb_edit_index = index
                st.rerun()
            if b4.button("🗑️", key=f"wfb_del_{index}", help="Remove step"):
                st.session_state[_CONFIRM_REMOVE_KEY] = index

            confirm_index = st.session_state.get(_CONFIRM_REMOVE_KEY)
            if confirm_index == index:
                st.warning(
                    f"Remove step {index + 1} (`{row['action']}`)? "
                    "This cannot be undone after saving.")
                y, n = st.columns(2)
                if y.button("Yes, remove", key=f"wfb_del_yes_{index}",
                            type="primary"):
                    st.session_state.wfb_rows = B.remove_row(rows, index)
                    st.session_state.pop(_CONFIRM_REMOVE_KEY, None)
                    st.session_state.pop("wfb_edit_index", None)
                    st.rerun()
                if n.button("Cancel", key=f"wfb_del_no_{index}"):
                    st.session_state.pop(_CONFIRM_REMOVE_KEY, None)
                    st.rerun()

    edit_index = st.session_state.get("wfb_edit_index")
    if edit_index is not None and 0 <= edit_index < len(rows):
        _edit_row_form(edit_index)


def _edit_row_form(index: int) -> None:
    """Inline editor for one row: description, expected result, sensitive."""
    rows = _session_rows()
    row = rows[index]
    risk_reason = classify_step_risk(Step.from_dict(row))
    sensitive_key = f"wfb_e_sens_{index}"
    if risk_reason:
        row["sensitive"] = True
        # Refresh a stale widget value from a pre-hardening saved row before
        # the checkbox is created in this render.
        st.session_state[sensitive_key] = True
    with st.container(border=True):
        st.markdown(f"**Edit step {index + 1} (`{row['action']}`)**")
        row["description"] = st.text_input(
            "Description", value=row.get("description", ""),
            key=f"wfb_e_desc_{index}")
        row["expected_result"] = st.text_input(
            "Expected result (what this step should achieve)",
            value=row.get("expected_result", ""),
            key=f"wfb_e_expect_{index}")
        c1, c2, c3 = st.columns([2, 2, 1])
        row["sensitive"] = c1.checkbox(
            "Sensitive (requires approval before running)",
            value=bool(row.get("sensitive")), key=sensitive_key,
            disabled=bool(risk_reason),
            help=(risk_reason or
                  "Mark this for extra approval when it may change data or state."))
        row["timeout"] = c2.number_input(
            "Step timeout (s)", min_value=1, max_value=600,
            value=int(row.get("timeout", 30)), key=f"wfb_e_to_{index}")
        if not any(f["name"] == "retry_count"
                   for f in B.fields_for(row["action"])):
            row["retry_count"] = c3.number_input(
                "Retries", min_value=0, max_value=5,
                value=int(row.get("retry_count", 0)),
                key=f"wfb_e_ret_{index}")
        if st.button("Done editing", key=f"wfb_e_done_{index}"):
            st.session_state.pop("wfb_edit_index", None)
            st.rerun()


# ---------------------------------------------------------------------------
# Add step
# ---------------------------------------------------------------------------
def _add_step_form() -> None:
    """Pick an action, fill its parameters, append a validated row."""
    st.subheader("Add step")
    groups = B.catalog_groups()
    g1, g2 = st.columns([1, 2])
    group = g1.selectbox("Engine", list(groups), key="wfb_group")
    action = g2.selectbox("Action", groups[group], key="wfb_action",
                          format_func=lambda a: f"{a} — {B.fields_for(a)[0]['label'] if B.fields_for(a) else a}")

    values: Dict[str, Any] = {}
    for spec in B.fields_for(action):
        label = spec["label"]
        if spec["kind"] == "textarea":
            values[spec["name"]] = st.text_area(
                label, key=f"wfb_f_{spec['name']}", help=spec.get("help"))
        elif spec["kind"] == "select":
            options = spec.get("options") or [""]
            values[spec["name"]] = st.selectbox(
                label, options, key=f"wfb_f_{spec['name']}",
                help=spec.get("help"))
        elif spec["kind"] == "number":
            values[spec["name"]] = st.number_input(
                label, min_value=0.0, max_value=120.0, value=1.0, step=0.5,
                key=f"wfb_f_{spec['name']}", help=spec.get("help"))
        else:
            values[spec["name"]] = st.text_input(
                label, key=f"wfb_f_{spec['name']}", help=spec.get("help"))

    description = st.text_input(
        "Description (shown in review before execution)",
        key="wfb_new_desc",
        value=B.ACTION_CATALOG.get(action, [{}])[0].get("label", action))
    risk_preview = Step(
        step_id="risk-preview",
        action=action,
        target=str(values.get("target", "")),
        value=str(values.get("value", "")),
        url=str(values.get("url", "")),
        description=description,
    )


    risk_reason = classify_step_risk(risk_preview)
    if risk_reason:
        st.session_state["wfb_new_sens"] = True
    c1, c2 = st.columns([3, 1])
    sensitive = c1.checkbox(
        "Sensitive (pause for approval)", value=bool(risk_reason),
        key="wfb_new_sens",
        disabled=bool(risk_reason),
        help=(risk_reason or
              "Tick this for anything destructive or account-affecting; "
              "the validator refuses to run such steps without it."))
    if c2.button("➕ Add step", key="wfb_add_step", type="primary"):
        row: Dict[str, Any] = {
            "action": action,
            "description": description,
            "sensitive": bool(sensitive) or bool(risk_reason)
            or B.suggest_sensitive(description, str(values.get("value", ""))),
            "timeout": 30,
            # Desktop input actions and anything non-idempotent defaults to
            # zero retries; the validator enforces 0 for desktop inputs.
            "retry_count": 0 if action.startswith("desktop_") else 2,
            "expected_result": "",
            "requires_manual": False,
        }
        row.update(values)
        errors = B.validate_rows([row])
        if errors:
            for err in errors:
                st.error(err)
        else:
            st.session_state.wfb_rows.append(row)
            st.rerun()


# ---------------------------------------------------------------------------
# Preview / validate / save / execute
# ---------------------------------------------------------------------------
def _assemble() -> Workflow:
    """Build the draft Workflow from session state (no side effects)."""
    meta = _session_meta()
    if not meta["workflow_id"]:
        # First save of a blank draft: mint a stable id so the saved
        # workflow (and its database/YAML record) has a real identity.
        from automation.models import new_id
        meta["workflow_id"] = new_id("wf_")
    return B.workflow_from_rows(
        list(st.session_state.wfb_rows),
        workflow_id=meta["workflow_id"],
        name=meta["name"],
        description=meta["description"],
        timeout=int(meta["timeout"]),
        expected_outcome=meta["expected_outcome"],
        created_at=meta["created_at"],
    )


def _sidebar_actions(db: Database, settings: Settings) -> None:
    """Preview, validate, save and execute controls."""
    st.divider()
    c1, c2, c3 = st.columns(3)

    if c1.button("👁️ Preview", key="wfb_preview"):
        st.session_state.wfb_show_preview = not st.session_state.get(
            "wfb_show_preview", False)

    if c2.button("✅ Validate", key="wfb_validate"):
        errors = B.validate_rows(st.session_state.wfb_rows)
        st.session_state.wfb_errors = errors

    if c3.button("💾 Save", key="wfb_save", type="primary"):
        errors = B.validate_rows(st.session_state.wfb_rows)
        if errors:
            st.session_state.wfb_errors = errors
        else:
            wf = _assemble()
            db.save_workflow(wf)
            st.session_state.wfb_meta["workflow_id"] = wf.workflow_id
            st.session_state.wfb_meta["created_at"] = wf.created_at
            st.session_state.wfb_loaded_id = wf.workflow_id
            st.success(f"Saved **{wf.name}** ({len(wf.steps)} steps) - "
                       f"workflow id unchanged: `{wf.workflow_id}`.")

    errors = st.session_state.get("wfb_errors")
    if errors is not None:
        if errors:
            for err in errors:
                st.error(err)
            st.session_state.wfb_errors_shown = True
        else:
            st.success("Validation passed - no errors or warnings.")

    if st.session_state.get("wfb_show_preview"):
        wf = _assemble()
        st.subheader("Preview (nothing is executed)")
        for line in summarize_actions(wf):
            st.write(f"{line['step_id']}: **{line['action']}** — "
                     f"{line['description']}"
                     + ("  · ⚠️ requires approval" if line["sensitive"] else ""))
        if wf.desktop_steps:
            st.warning(
                "This workflow contains desktop actions - it will require "
                "explicit approval before execution and can never be "
                "scheduled unattended.")

    _execute_block(db, settings)


def _execute_block(db: Database, settings: Settings) -> None:
    """Execute only after validation passes and approval is given."""
    rows = st.session_state.wfb_rows
    if not rows:
        return
    errors = B.validate_rows(rows)
    wf = _assemble()
    is_desktop = bool(wf.desktop_steps)

    if errors:
        st.error("Cannot execute: fix the validation errors first "
                 "(click Validate to see them).")
        for err in errors[:5]:
            st.caption(f"• {err}")
        return

    st.subheader("Execute")
    if is_desktop:
        st.warning(
            "⚠️ Desktop actions: the mouse may move and text may be typed "
            "into the active Windows session. Emergency stop: slam the "
            "pointer into the top-left corner, or press Stop.")
    for line in summarize_actions(wf):
        st.caption(f"• {line['action']}: {line['description']}")

    if RUNNER_SERVICE.is_running():
        st.info("Another execution is running - stop it first "
                "(sidebar Stop button).")
        return

    approved = st.checkbox(
        "I have reviewed the complete sequence above and approve execution.",
        key="wfb_approve")
    if st.button("▶️ Approve & run", key="wfb_run", type="primary",
                 disabled=not approved):
        errors = B.validate_rows(st.session_state.wfb_rows)
        if errors:  # re-validate immediately before starting
            for err in errors:
                st.error(err)
            return
        db.save_workflow(wf)
        try:
            exec_id = RUNNER_SERVICE.start(
                wf, settings, db, desktop_approved=is_desktop)
            st.session_state.selected_execution = exec_id
            st.session_state["execution_history_selection"] = exec_id
            st.session_state.pop("run_workflow_id", None)
            st.rerun()
        except ValueError as exc:
            st.error(str(exc))

    if RUNNER_SERVICE.is_running() or RUNNER_SERVICE.snapshot():
        snap = RUNNER_SERVICE.snapshot()
        if snap and snap.get("workflow_id") == wf.workflow_id:
            with st.expander("📜 Live log", expanded=False):
                for line in snap.get("log_lines", [])[-20:]:
                    st.caption(line)
            if st.button("🛑 Stop execution", key="wfb_stop"):
                RUNNER_SERVICE.stop()
                st.info("Stop requested.")

def _workflow_option_labels(workflows) -> Dict[str, str]:
    """Use stable IDs as values and disambiguate duplicate display names."""
    counts: Dict[str, int] = {}
    for workflow in workflows:
        counts[workflow.name] = counts.get(workflow.name, 0) + 1
    return {
        workflow.workflow_id: (
            f"{workflow.name} ({workflow.workflow_id})"
            if counts[workflow.name] > 1
            else workflow.name
        )
        for workflow in workflows
    }
