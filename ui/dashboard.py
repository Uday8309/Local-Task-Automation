"""Dashboard page: counters, recent activity and quick actions."""

from __future__ import annotations

import streamlit as st

from automation.database import Database
from automation.runner import RUNNER_SERVICE
from automation.settings_store import Settings

_STATUS_ICONS = {
    "success": "✅",
    "failed": "❌",
    "stopped": "⏹️",
    "rejected": "🚫",
    "running": "🔄",
    "pending": "⏳",
    "awaiting_approval": "⏸️",
}


def render(db: Database, settings: Settings) -> None:
    """Render the dashboard section."""
    st.title("📊 Dashboard")

    stats = db.stats()
    col1, col2, col3, col4 = st.columns(4)
    col1.metric("Total automations", stats["total_workflows"])
    col2.metric("Successful executions", stats["successful"])
    col3.metric("Failed executions", stats["failed"])
    running = "Yes" if RUNNER_SERVICE.is_running() else "No"
    col4.metric("Execution running", running)

    st.divider()
    quick1, quick2, quick3 = st.columns(3)
    if quick1.button("➕ Create an automation", use_container_width=True):
        st.session_state.nav_request = "Create Automation"
        st.rerun()
    if quick2.button("▶️ Run a saved automation", use_container_width=True):
        st.session_state.pop("selected_execution", None)
        st.session_state.pop("execution_history_selection", None)
        st.session_state.pop("run_workflow_id", None)
        st.session_state.nav_request = "Execution Monitor"
        st.rerun()
    if quick3.button("🗂️ Open automation library", use_container_width=True):
        st.session_state.nav_request = "Automation Library"
        st.rerun()

    st.divider()
    st.subheader("Recent activity")
    activity = db.recent_activity(limit=10)
    if not activity:
        st.info("No executions yet. Create an automation and run it to see activity here.")
        return

    for exec_row in activity:
        icon = _STATUS_ICONS.get(exec_row["status"], "•")
        status = exec_row["status"]
        if status == "running" and RUNNER_SERVICE.is_running():
            icon = _STATUS_ICONS["running"]
        started = exec_row["started_at"].replace("T", " ")[:19]
        finished = (exec_row["finished_at"] or "").replace("T", " ")[:19]
        time_text = f"{started} → {finished}" if finished else started
        with st.container(border=True):
            left, right = st.columns([4, 1])
            left.markdown(
                f"{icon} **{exec_row['workflow_name']}** — `{status}`  \n"
                f"<small>🕐 {time_text} · {exec_row['summary'] or 'no summary'}</small>",
                unsafe_allow_html=True,
            )
            if exec_row["error"]:
                left.caption(f"⚠️ {exec_row['error']}")
            if right.button("View", key=f"view_{exec_row['execution_id']}"):
                st.session_state.pop("run_workflow_id", None)
                st.session_state.view_execution_id = exec_row["execution_id"]
                st.session_state["execution_monitor_workflow_id"] = exec_row["workflow_id"]
                st.session_state.nav_request = "Execution Monitor"
                st.rerun()
