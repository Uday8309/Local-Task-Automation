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
_HISTORY_PAGE_SIZE = 50


def render(db: Database, settings: Settings) -> None:
    """Render the execution monitor page."""
    st.title("🖥️ Execution monitor")

    workflows = db.list_workflows()
    workflow_by_id = {workflow.workflow_id: workflow for workflow in workflows}

    # Navigation requests are one-shot selectors. They never start a run by
    # themselves, and consuming them here prevents a later rerun from
    # replaying stale navigation state.
    requested_workflow_id = st.session_state.pop("run_workflow_id", None)
    workflow_request = requested_workflow_id is not None
    if workflow_request:
        st.session_state.pop("selected_execution", None)
        st.session_state.pop("execution_history_selection", None)
        st.session_state.pop("view_execution_id", None)
        if isinstance(requested_workflow_id, str):
            st.session_state["execution_monitor_workflow_id"] = requested_workflow_id
        if requested_workflow_id not in workflow_by_id:
            st.session_state.pop("execution_monitor_workflow_id", None)
            st.error("The requested workflow no longer exists. Choose a saved workflow below.")

    requested_execution_id = st.session_state.pop("view_execution_id", None)
    if requested_execution_id:
        st.session_state["selected_execution"] = requested_execution_id
        st.session_state["execution_history_selection"] = requested_execution_id
    elif "execution_history_selection" in st.session_state:
        st.session_state["selected_execution"] = st.session_state.get(
            "execution_history_selection"
        )

    snap = RUNNER_SERVICE.snapshot()
    active_snapshot = snap is not None and (
        RUNNER_SERVICE.is_running() or snap.get("status") == "awaiting_approval"
    )
    selected_execution_id = st.session_state.get("selected_execution")
    if active_snapshot and not workflow_request and (
        not selected_execution_id
        or selected_execution_id == snap.get("execution_id")
    ):
        st.session_state.selected_execution = snap["execution_id"]
        _live_view(db, snap, settings)
        return

    if active_snapshot and selected_execution_id != snap.get("execution_id"):
        st.info(
            f"An execution is active: **{snap['workflow_name']}** "
            f"(`{snap['execution_id']}`). The controls below remain associated "
            "with the selected history/workflow."
        )
        if st.button("Show active execution", key="show_active_execution"):
            st.session_state.selected_execution = snap["execution_id"]
            st.session_state.pop("run_workflow_id", None)
            st.rerun()

    history_offset = max(
        0, int(st.session_state.get("execution_history_offset", 0))
    )
    page_rows = db.list_executions(
        limit=_HISTORY_PAGE_SIZE + 1, offset=history_offset
    )
    has_next_history_page = len(page_rows) > _HISTORY_PAGE_SIZE
    execution_rows = page_rows[:_HISTORY_PAGE_SIZE]
    if selected_execution_id and not any(
        row["execution_id"] == selected_execution_id for row in execution_rows
    ):
        selected_row = db.get_execution(selected_execution_id)
        if selected_row:
            execution_rows.insert(0, selected_row)
    execution_ids = [row["execution_id"] for row in execution_rows]
    execution_by_id = {row["execution_id"]: row for row in execution_rows}

    unavailable_selected_execution = False
    if selected_execution_id and selected_execution_id not in execution_by_id:
        st.warning("The selected execution is no longer available in the database.")
        unavailable_selected_execution = True
        if st.button("Clear unavailable execution selection"):
            st.session_state.pop("selected_execution", None)
            st.session_state.pop("execution_history_selection", None)
            st.rerun()
        selected_execution_id = None

    if execution_ids:
        if selected_execution_id in execution_ids:
            history_default = selected_execution_id
        elif workflow_request or unavailable_selected_execution:
            history_default = None
        else:
            history_default = execution_ids[0]
        widget_value = st.session_state.get("execution_history_selection")
        if widget_value not in [None, *execution_ids] or (
            selected_execution_id and widget_value != selected_execution_id
        ):
            st.session_state["execution_history_selection"] = history_default
        elif "execution_history_selection" not in st.session_state:
            st.session_state["execution_history_selection"] = history_default

        st.subheader("Execution history")
        previous_col, page_col, next_col = st.columns([1, 2, 1])
        if previous_col.button(
            "Previous 50", disabled=(history_offset == 0),
            key="execution_history_previous",
        ):
            st.session_state.execution_history_offset = max(
                0, history_offset - _HISTORY_PAGE_SIZE
            )
            st.rerun()
        end_number = history_offset + min(len(page_rows), _HISTORY_PAGE_SIZE)
        page_col.caption(
            f"Executions {history_offset + 1}–{end_number}"
        )
        if next_col.button(
            "Next 50", disabled=not has_next_history_page,
            key="execution_history_next",
        ):
            st.session_state.execution_history_offset = (
                history_offset + _HISTORY_PAGE_SIZE
            )
            st.rerun()
        selected_execution_id = st.selectbox(
            "Select an execution",
            options=[None, *execution_ids],
            format_func=lambda execution_id: (
                "Select an execution" if execution_id is None
                else _execution_label(execution_by_id[execution_id])
            ),
            key="execution_history_selection",
        )
        if selected_execution_id:
            st.session_state.selected_execution = selected_execution_id
        else:
            st.session_state.pop("selected_execution", None)

        if selected_execution_id and not (
            active_snapshot and selected_execution_id == snap.get("execution_id")
        ):
            _persisted_execution_view(db, execution_by_id[selected_execution_id])

    if not workflows:
        st.info("Create an automation first - then you can run it from here.")
        return

    workflow_ids = [workflow.workflow_id for workflow in workflows]
    workflow_labels = _workflow_labels(workflows)
    widget_workflow_id = st.session_state.get("execution_monitor_workflow_id")
    if widget_workflow_id not in workflow_ids:
        widget_workflow_id = workflow_ids[0]
        st.session_state["execution_monitor_workflow_id"] = widget_workflow_id
    selected_workflow_id = st.selectbox(
        "Automation to run",
        options=workflow_ids,
        format_func=lambda workflow_id: workflow_labels[workflow_id],
        key="execution_monitor_workflow_id",
    )
    workflow = workflow_by_id[selected_workflow_id]

    if active_snapshot:
        st.info("A workflow can be reviewed now, but cannot start until the active execution finishes.")

    st.subheader(f"Review workflow: {workflow.name}")
    st.caption(f"Workflow ID: `{workflow.workflow_id}`")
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
    if st.button(
        "▶️ Start execution",
        type="primary",
        disabled=(not approved or active_snapshot),
    ):
        if RUNNER_SERVICE.is_running():
            st.error("Another execution is already running.")
        else:
            try:
                exec_id = RUNNER_SERVICE.start(workflow, settings, db)
                st.session_state.selected_execution = exec_id
                st.session_state["execution_history_selection"] = exec_id
                st.session_state.pop("run_workflow_id", None)
                st.success("Execution started.")
                st.rerun()
            except ValueError as exc:
                st.error(str(exc))



def _live_view(db: Database, snap: dict, settings: Settings) -> None:
    """Live progress view for the active execution."""
    status = snap["status"]
    approval_notice = st.session_state.pop("approval_notice", None)
    if approval_notice:
        st.warning(approval_notice)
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
    execution_id = snap.get("execution_id")
    approval_request_id = snap.get("approval_request_id")
    if (
        status == "awaiting_approval"
        and isinstance(execution_id, str)
        and execution_id
        and isinstance(approval_request_id, str)
        and approval_request_id
    ):
        st.warning(
            f"⏸️ Approval required for a sensitive step: "
            f"**{snap['awaiting_step_description']}**"
        )
        a1, a2 = st.columns(2)
        if a1.button("✅ Approve and continue", type="primary",
                     key="approve_sensitive"):
            accepted = RUNNER_SERVICE.approve_sensitive(
                execution_id, approval_request_id, True
            )
            if not accepted:
                st.session_state.approval_notice = (
                    "This approval request is no longer pending. "
                    "The execution view has been refreshed."
                )
            st.rerun()
        if a2.button("🛑 Reject and stop", key="reject_sensitive"):
            accepted = RUNNER_SERVICE.approve_sensitive(
                execution_id, approval_request_id, False
            )
            if not accepted:
                st.session_state.approval_notice = (
                    "This approval request is no longer pending. "
                    "The execution view has been refreshed."
                )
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




def _workflow_labels(workflows) -> dict[str, str]:
    """Return friendly labels, adding the ID when workflow names collide."""
    name_counts: dict[str, int] = {}
    for workflow in workflows:
        name_counts[workflow.name] = name_counts.get(workflow.name, 0) + 1
    return {
        workflow.workflow_id: (
            f"{workflow.name} ({workflow.workflow_id})"
            if name_counts[workflow.name] > 1
            else workflow.name
        )
        for workflow in workflows
    }


def _execution_label(execution: dict) -> str:
    """Describe a persisted execution without relying on workflow names."""
    started = str(execution.get("started_at") or "")[:19].replace("T", " ")
    return (
        f"{execution.get('workflow_name') or execution.get('workflow_id')} ? "
        f"{execution.get('status')} ? {started} ? {execution['execution_id']}"
    )


def _persisted_execution_view(db: Database, execution: dict) -> None:
    """Render history from the exact selected database record."""
    execution_id = execution["execution_id"]
    icon = _STATUS_ICONS.get(execution["status"], "?")
    st.subheader(
        f"{icon} {execution['workflow_name']} ? `{execution['status']}`"
    )
    st.caption(f"Execution ID: `{execution_id}`")
    st.caption(f"Workflow ID: `{execution['workflow_id']}`")
    if execution.get("started_at"):
        st.caption(f"Started: {execution['started_at'].replace('T', ' ')[:19]}")
    if execution.get("finished_at"):
        st.caption(f"Finished: {execution['finished_at'].replace('T', ' ')[:19]}")
    if execution.get("summary"):
        st.caption(execution["summary"])
    if execution.get("error"):
        st.error(execution["error"])
    _execution_detail(db, execution_id)
