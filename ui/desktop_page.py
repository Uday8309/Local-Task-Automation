"""Desktop Automation page: build, review, validate and interactively run
desktop (mouse/keyboard) workflows.

Safety rules enforced here (and in the backend):
* Opening, editing or previewing a workflow NEVER executes desktop actions.
* Execution requires ticking an explicit confirmation checkbox after the
  complete action sequence has been shown.
* Stop is always one click away while a run is active.
"""

from __future__ import annotations

import threading
from typing import List, Optional

import streamlit as st

from automation.database import Database
from automation.desktop_engine import (
    ALLOWED_KEYS,
    MAX_WAIT_SECONDS,
    DesktopEngine,
)
from automation.models import Step, Workflow, new_id, now_iso
from automation.runner import RUNNER_SERVICE
from automation.settings_store import Settings
from automation.validator import validate_workflow

_DESKTOP_ACTION_LABELS = {
    "desktop_move": "Move pointer",
    "desktop_click": "Click",
    "desktop_double_click": "Double-click",
    "desktop_type": "Type text",
    "desktop_press": "Press key",
    "desktop_wait": "Wait",
    "desktop_screenshot": "Screenshot",
    "desktop_verify_window": "Verify window",
}

_COORDINATE_ACTIONS = ("desktop_move", "desktop_click", "desktop_double_click")


def render(db: Database, settings: Settings) -> None:
    """Render the Desktop Automation page."""
    st.title("🖥️ Desktop Automation")
    st.warning(
        "**This feature can move your mouse and type into the active "
        "Windows session.** Actions are only ever executed after you review "
        "the complete sequence and explicitly approve it. Opening, editing "
        "or previewing a workflow never moves the mouse. "
        "**Emergency stop:** slam the mouse pointer into the top-left "
        "corner of the screen (PyAutoGUI fail-safe) or press the Stop "
        "button in the sidebar / below."
    )
    st.caption(
        "Desktop workflows cannot be scheduled for unattended runs in this "
        "release. Coordinates depend on your screen resolution and display "
        "scaling - always validate and review before executing."
    )

    workflow = _draft_workflow()
    tab_build, tab_run = st.tabs(["🛠️ Build & review", "▶️ Execute"])
    with tab_build:
        _builder(workflow, db, settings)
    with tab_run:
        _executor(workflow, db, settings)


def _draft_workflow() -> Workflow:
    """Return the session's draft desktop workflow, creating it lazily."""
    if "desktop_draft" not in st.session_state:
        st.session_state.desktop_draft = Workflow(
            workflow_id=new_id("wf_"),
            name="My desktop automation",
            description="Desktop (mouse/keyboard) workflow",
            timeout=300,
        )
    return st.session_state.desktop_draft


def _summary_lines(workflow: Workflow) -> List[str]:
    """Human readable sequence shown before execution."""
    return [
        f"{i + 1}. [{_DESKTOP_ACTION_LABELS.get(s.action, s.action)}] "
        f"{s.description or s.target or s.value}"
        for i, s in enumerate(workflow.steps)
    ]


# ---------------------------------------------------------------------------
# Build tab
# ---------------------------------------------------------------------------
def _builder(workflow: Workflow, db: Database, settings: Settings) -> None:
    """Create, edit, validate and preview the desktop workflow."""
    workflow.name = st.text_input("Workflow name", value=workflow.name,
                                  key="dwf_name")
    workflow.description = st.text_input(
        "Description", value=workflow.description, key="dwf_desc")

    st.subheader("Add an action")
    a1, a2 = st.columns([2, 3])
    action = a1.selectbox(
        "Action", list(_DESKTOP_ACTION_LABELS),
        format_func=lambda a: _DESKTOP_ACTION_LABELS[a], key="dwf_action")
    params = _action_params(action)

    if a2.button("➕ Add action", key="dwf_add"):
        step = _build_step(action, params)
        if step is None:
            st.error(params.get("_error", "Could not build the action."))
        else:
            workflow.steps.append(step)
            st.rerun()

    st.subheader("Sequence review")
    if not workflow.steps:
        st.info("No actions yet. Add one above.")
    else:
        for i, step in enumerate(list(workflow.steps)):
            _step_row(workflow, step, i)

    c1, c2, c3 = st.columns(3)
    if c1.button("✅ Validate", key="dwf_validate"):
        errors = validate_workflow(workflow)
        if errors:
            for err in errors:
                st.error(err)
        else:
            st.success(f"Workflow is valid ({len(workflow.steps)} actions).")
    if c2.button("👁️ Preview sequence", key="dwf_preview"):
        st.session_state.dwf_preview = True
    if c3.button("💾 Save", key="dwf_save", type="primary"):
        errors = validate_workflow(workflow)
        if errors:
            for err in errors:
                st.error(err)
        else:
            workflow.updated_at = now_iso()
            db.save_workflow(workflow)
            st.success(f"Saved **{workflow.name}**.")

    if st.session_state.get("dwf_preview"):
        st.subheader("Preview (nothing is executed)")
        for line in _summary_lines(workflow):
            st.write(line)
        if st.button("Hide preview", key="dwf_hide_preview"):
            st.session_state.dwf_preview = False
            st.rerun()


def _action_params(action: str) -> dict:
    """Collect parameters for one desktop action via per-action inputs."""
    params: dict = {}
    if action in _COORDINATE_ACTIONS:
        s1, s2 = st.columns(2)
        x = s1.number_input("X", min_value=0, max_value=10000, value=100,
                            key="dwf_x")
        y = s2.number_input("Y", min_value=0, max_value=10000, value=100,
                            key="dwf_y")
        params["target"] = f"{int(x)},{int(y)}"
        if action == "desktop_click":
            params["value"] = st.selectbox("Button", ["left", "right"],
                                           key="dwf_btn")
    elif action == "desktop_type":
        params["value"] = st.text_input(
            "Text to type", key="dwf_text",
            help="Never put passwords, MFA codes or payment details here - "
                 "the validator rejects sensitive text.")
    elif action == "desktop_press":
        params["value"] = st.selectbox(
            "Key / combination", ["enter", "tab", "esc", "space", "ctrl+c",
                                  "ctrl+v", "alt+tab", "f4", "f5"],
            key="dwf_key",
            help=f"Allowlisted keys only, e.g. {', '.join(ALLOWED_KEYS[:8])}...")
    elif action == "desktop_wait":
        params["value"] = str(st.number_input(
            "Seconds", min_value=0.0, max_value=float(MAX_WAIT_SECONDS),
            value=1.0, step=0.5, key="dwf_wait"))
    elif action == "desktop_screenshot":
        params["target"] = st.text_input("Screenshot name (optional)",
                                         key="dwf_shot")
    elif action == "desktop_verify_window":
        params["target"] = st.text_input("Window title contains",
                                         key="dwf_wintitle")
    params["description"] = st.text_input(
        "Description (shown in review)", key="dwf_desc_step",
        value=_DESKTOP_ACTION_LABELS[action])
    return params


def _build_step(action: str, params: dict) -> Optional[Step]:
    """Create a validated draft step, or None with params['_error'] set."""
    step = Step(
        step_id=new_id("step_"),
        action=action,
        target=params.get("target", ""),
        value=params.get("value", ""),
        description=params.get("description", ""),
        timeout=15,
        retry_count=0,  # desktop input actions are never retried
    )
    errors = validate_workflow(
        Workflow(workflow_id="wf_check", name="check", steps=[step],
                 timeout=60))
    if errors:
        params["_error"] = errors[0]
        return None
    return step


def _step_row(workflow: Workflow, step: Step, index: int) -> None:
    """Render one step with remove control."""
    with st.container(border=True):
        r1, r2 = st.columns([5, 1])
        r1.markdown(
            f"**{index + 1}. "
            f"{_DESKTOP_ACTION_LABELS.get(step.action, step.action)}**"
            f" — {step.description}")
        r1.caption(f"target=`{step.target}` · value=`{step.value}` · "
                   f"sensitive={'yes' if step.sensitive else 'no'}")
        if r2.button("🗑️", key=f"dwf_del_{step.step_id}",
                     help="Remove this action"):
            workflow.steps.pop(index)
            st.rerun()


# ---------------------------------------------------------------------------
# Execute tab
# ---------------------------------------------------------------------------
def _executor(workflow: Workflow, db: Database, settings: Settings) -> None:
    """Review, approve and interactively execute the desktop workflow."""
    st.subheader("Reference screenshot")
    st.caption(
        "Capture your current screen to help pick coordinates. This only "
        "takes a picture - it never moves the mouse.")
    if st.button("📸 Capture screenshot", key="dwf_shot_btn"):
        path = _capture_screenshot(settings)
        if path:
            st.session_state.dwf_ref_shot = path
    ref = st.session_state.get("dwf_ref_shot")
    if ref:
        st.image(ref, caption="Reference screenshot", width="content")

    st.subheader("Complete action sequence")
    if not workflow.steps:
        st.info("Add actions in the Build tab first.")
        return
    for line in _summary_lines(workflow):
        st.write(line)

    errors = validate_workflow(workflow)
    if errors:
        for err in errors:
            st.error(err)
        st.error("Fix the errors above before executing.")
        return

    st.divider()
    running = RUNNER_SERVICE.is_running()
    snapshot = RUNNER_SERVICE.snapshot()
    my_run = (running and snapshot
              and snapshot.get("workflow_id") == workflow.workflow_id)

    if running and not my_run:
        st.warning("Another execution is running. Stop it before starting "
                   "a desktop workflow.")
        return

    if my_run:
        _live_progress(snapshot)
        if st.button("🛑 Stop execution", key="dwf_stop", type="primary"):
            RUNNER_SERVICE.stop()
            st.info("Stop requested - the current action will abort.")
        return

    approved = st.checkbox(
        "I have reviewed the complete action sequence above and explicitly "
        "approve moving my mouse and typing into the active Windows session.",
        key="dwf_approve")
    if st.button("▶️ Approve & execute", key="dwf_run", type="primary",
                 disabled=not approved):
        errors = validate_workflow(workflow)
        if errors:
            for err in errors:
                st.error(err)
            return
        db.save_workflow(workflow)
        try:
            exec_id = RUNNER_SERVICE.start(
                workflow, settings, db, desktop_approved=True)
            st.session_state.selected_execution = exec_id
            st.session_state["execution_history_selection"] = exec_id
            st.rerun()
        except ValueError as exc:
            st.error(str(exc))


def _live_progress(snapshot: dict) -> None:
    """Show live per-step progress and the log tail for the running workflow."""
    st.subheader("Progress")
    st.caption(f"Status: **{snapshot['status']}**")
    for i, step in enumerate(snapshot.get("steps", [])):
        icons = {"success": "✅", "failed": "❌", "stopped": "⏹️",
                 "running": "🔄"}
        icon = icons.get(step["status"], "⏳")
        st.write(f"{icon} {i + 1}. {step['description'] or step['action']}")
        if step.get("error"):
            st.caption(f"   ↳ {step['error']}")
    with st.expander("📜 Execution log", expanded=True):
        for line in snapshot.get("log_lines", [])[-30:]:
            st.caption(line)


def _capture_screenshot(settings: Settings) -> Optional[str]:
    """Capture a reference screenshot (helps users pick coordinates)."""
    stop = threading.Event()
    engine = DesktopEngine(settings, stop, execution_id="reference")
    try:
        engine.start()
        return engine.screenshot("reference")
    except Exception as exc:  # noqa: BLE001 - surfaced to the user
        st.error(f"Screenshot failed: {exc}")
        return None
    finally:
        engine.close()


