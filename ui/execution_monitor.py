"""Execution monitor: run summary, approval, live progress, logs, history."""

from __future__ import annotations

import time
from pathlib import Path

import streamlit as st

from automation.database import Database
from automation.runner import RUNNER_SERVICE
from automation.settings_store import Settings
from automation.validator import summarize_actions, validate_workflow

_STATUS_ICONS = {
    "pending": "⏳", "running": "🔄", "success": "✅", "failed": "❌",
    "stopped": "⏹️", "rejected": "🚫", "awaiting_approval": "⏸️",
}


def render(db: Database, settings: Settings) -> None:
    """Render the execution monitor page."""
    st.title("🖥️ Execution monitor")

    snap = RUNNER_SERVICE.snapshot()
    dismissed = st.session_state.get("dismissed_execution")
    if snap is not None and (
        RUNNER_SERVICE.is_running()
        or snap["status"] == "awaiting_approval"
        or dismissed != snap["execution_id"]
    ):
        _live_view(db, snap, settings)
        return

    # No active run: pick a workflow, review the summary, approve, start.
    workflows = db.list_workflows()
    if not workflows:
        st.info("Create an automation first - then you can run it from here.")
        return

    preselect = st.session_state.pop("run_workflow_id", None)
    names = [f"{wf.name}" for wf in workflows]
    ids = [wf.workflow_id for wf in workflows]
    index = ids.index(preselect) if preselect in ids else 0
    choice = st.selectbox("Automation to run", names, index=index)
    workflow = next(wf for wf in workflows if wf.name == choice and wf.workflow_id == ids[names.index(choice)]) if choice else None

    st.subheader("Action summary")
    for line in summarize_actions(workflow):
        st.caption(line)
    errors = validate_workflow(workflow)
    if errors:
        st.error("Workflow validation failed - fix it in the editor before running:")
        for error in errors:
            st.caption(f"• {error}")
        if st.button("✏️ Open in editor", key="open_in_editor"):
            st.session_state.editing_workflow_id = workflow.workflow_id
            st.session_state.parse_result = None
            st.session_state.nav_request = "Create Automation"
            st.rerun()
        return

    sensitive = workflow.sensitive_steps
    if sensitive:
        st.warning(
            f"This workflow contains {len(sensitive)} sensitive step(s) "
            "(payments, sending, publishing, deleting, ...). Each will pause "
            "and ask for your approval during the run."
        )
    approved = st.checkbox(
        "I have reviewed the summary and approve executing this automation",
        key="run_approval",
    )
    if st.button("▶️ Start execution", type="primary", disabled=not approved):
        if RUNNER_SERVICE.is_running():
            st.error("Another execution is already running.")
        else:
            try:
                exec_id = RUNNER_SERVICE.start(workflow, settings, db)
                st.session_state.selected_execution = exec_id
                st.success("Execution started.")
                st.rerun()
            except ValueError as exc:
                st.error(str(exc))



def _live_view(db: Database, snap: dict, settings: Settings) -> None:
    """Live progress view for the active execution."""
    status = snap["status"]
    icon = _STATUS_ICONS.get(status, "•")
    st.subheader(f"{icon} {snap['workflow_name']} — `{status}`")

    steps = snap["steps"]
    done = sum(1 for s in steps if s["status"] in ("success", "failed", "stopped"))
    total = len(steps)
    st.progress(min(1.0, done / total) if total else 0.0,
                text=f"{done}/{total} steps completed")

    c1, c2, c3 = st.columns(3)
    c1.metric("Started", snap["started_at"].replace("T", " ")[:19])
    c2.metric("Finished", (snap["finished_at"] or "—").replace("T", " ")[:19])
    current = snap["current_step_index"]
    c3.metric("Current step", f"{current + 1}/{total}" if current >= 0 else "—")

    if snap["error"]:
        st.error(f"Error: {snap['error']}")

    # Step-by-step progress
    st.markdown("**Step-by-step progress**")
    for index, step in enumerate(steps):
        s_icon = _STATUS_ICONS.get(step["status"], "⏳")
        line = f"{s_icon} {index+1}. `[{step['action'] or 'manual'}]` {step['description'][:80]}"
        if index == current and status == "running":
            line += "  ← running"
        st.markdown(line)
        if step["error"]:
            st.caption(f"     ⚠️ {step['error']}")

    # Sensitive-step approval prompt
    if status == "awaiting_approval":
        st.warning(
            f"⏸️ Approval required for a sensitive step: "
            f"**{snap['awaiting_step_description']}**"
        )
        a1, a2 = st.columns(2)
        if a1.button("✅ Approve and continue", type="primary",
                     key="approve_sensitive"):
            RUNNER_SERVICE.approve_sensitive(True)
            st.rerun()
        if a2.button("🛑 Reject and stop", key="reject_sensitive"):
            RUNNER_SERVICE.approve_sensitive(False)
            st.rerun()

    # Controls
    if RUNNER_SERVICE.is_running() and status != "awaiting_approval":
        if st.button("🛑 Stop execution safely", type="secondary"):
            RUNNER_SERVICE.stop()
            st.info("Stop requested - the current step will abort and the browser will close.")
            time.sleep(1)
            st.rerun()

    # Logs
    with st.expander("📜 Execution logs", expanded=(status in ("failed", "stopped", "rejected"))):
        lines = snap["log_lines"]
        if lines:
            st.code("\n".join(lines[-150:]), language="log")
        else:
            st.caption("No log lines yet.")

    # Screenshots from completed steps
    shots = [s["screenshot_path"] for s in steps if s["screenshot_path"]]
    if shots:
        with st.expander("📸 Screenshots"):
            for path in shots:
                if Path(path).exists():
                    st.image(path, caption=Path(path).name, width=480)

    # History of this run once finished
    if status in ("success", "failed", "stopped", "rejected"):
        _execution_detail(db, snap["execution_id"])
        if st.button("➕ Run another automation"):
            st.session_state.dismissed_execution = snap["execution_id"]
            st.session_state.pop("run_workflow_id", None)
            st.rerun()
        return

    # Auto-refresh while active
    time.sleep(1.2)
    st.rerun()


def _execution_detail(db: Database, execution_id: str) -> None:
    """Show the persisted step results of one execution."""
    st.markdown("**Persisted execution report**")
    rows = db.get_step_results(execution_id)
    if not rows:
        st.caption("No step results recorded yet.")
        return
    st.dataframe(
        [
            {
                "step": r["step_id"],
                "action": r["action"],
                "description": r["description"][:70],
                "status": r["status"],
                "started": r["started_at"].replace("T", " ")[11:19],
                "ended": r["finished_at"].replace("T", " ")[11:19],
                "error": r["error"][:80],
            }
            for r in rows
        ],
        use_container_width=True,
        hide_index=True,
    )



def _history(db: Database, workflow) -> None:
    """Show execution history for a workflow (or a selected execution)."""
    st.divider()
    st.subheader("📜 Execution history")
    selected = st.session_state.get("selected_execution")
    executions = db.list_executions(limit=20, workflow_id=workflow.workflow_id)
    if selected:
        executions = [e for e in db.list_executions(limit=200) if e["execution_id"] == selected] + executions
    if not executions:
        st.caption("No executions recorded for this automation yet.")
        return
    seen = set()
    for exec_row in executions:
        if exec_row["execution_id"] in seen:
            continue
        seen.add(exec_row["execution_id"])
        icon = _STATUS_ICONS.get(exec_row["status"], "•")
        started = exec_row["started_at"].replace("T", " ")[:19]
        with st.expander(
            f"{icon} {exec_row['status']} · {started} · {exec_row['summary'] or ''}"
        ):
            if exec_row["error"]:
                st.caption(f"⚠️ {exec_row['error']}")
            _execution_detail(db, exec_row["execution_id"])

    _history(db, workflow)
