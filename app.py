"""Local Task Automation Studio - Streamlit application entry point.

Run through ``scripts/start_app.py`` so process shutdown can drain active
runner and scheduler threads before the server exits.

Binds to localhost only - never exposed to the public internet by default.
"""

from __future__ import annotations

import logging

import streamlit as st

from automation.database import Database
from automation.runner import RUNNER_SERVICE
from automation.scheduler import SCHEDULES_SERVICE
from automation.settings_store import get_data_dir, load_settings
from automation.thread_diagnostics import start_thread_stack_diagnostics

from ui import (
    automation_editor,
    automation_library,
    dashboard,
    desktop_page,
    execution_monitor,
    schedules_page,
    settings_page,
    teach_page,
    workflow_builder,
)

PAGES = [
    "Dashboard",
    "Create Automation",
    "Workflow Builder",
    "Teach a Task",
    "Desktop Automation",
    "Automation Library",
    "Execution Monitor",
    "Schedules",
    "Settings",
]

st.set_page_config(
    page_title="Local Task Automation Studio",
    page_icon="🤖",
    layout="wide",
    initial_sidebar_state="expanded",
)


@st.cache_resource
def get_database() -> Database:
    """One shared SQLite database handle for the whole session."""
    db = Database(get_data_dir() / "automation.db")
    # Reconcile only manual records whose owner process is confirmed absent.
    # Scheduled executions and legacy rows without ownership evidence remain
    # under the scheduler's existing conservative recovery policy.
    db.recover_stale_manual_executions()
    return db


@st.cache_resource
def _start_scheduler_once():
    """Start the shared scheduler once for the Streamlit server process.

    Streamlit reruns this script for page changes and multiple browser
    sessions. A process-wide cached resource keeps startup independent of the
    Schedules page and avoids restarting a scheduler that an operator stopped.
    """
    try:
        return SCHEDULES_SERVICE.ensure_started(
            get_database(), load_settings()
        )
    except Exception:
        logging.getLogger(__name__).exception(
            "Scheduler startup failed during application initialization."
        )
        raise


def main() -> None:
    """Render the sidebar navigation and the selected page."""
    data_dir = get_data_dir()
    start_thread_stack_diagnostics(data_dir)
    db = get_database()
    settings = load_settings()
    # Start scheduling as part of application startup, not as a side effect
    # of visiting a particular page. The shared cached resource is process-wide.
    _start_scheduler_once()

    if "page" not in st.session_state:
        st.session_state.page = "Dashboard"
    # Pages request navigation via nav_request because st.session_state.page
    # is widget-backed once the radio below is instantiated.
    if "nav_request" in st.session_state:
        st.session_state.page = st.session_state.pop("nav_request")

    # The editor is also the destination for library edit requests. Preserve
    # that target while the request is being routed, but discard it whenever
    # the user navigates away so a later Create Automation visit starts fresh.
    if st.session_state.page != "Create Automation":
        st.session_state.pop("editing_workflow_id", None)
        st.session_state.parse_result = None

    with st.sidebar:
        st.markdown("## 🤖 Local Task Automation")
        st.caption("Local-first · Streamlit usage statistics disabled")
        page = st.radio("Navigation", PAGES, key="page")
        st.divider()
        running = RUNNER_SERVICE.is_running()
        st.caption("🟢 Execution running" if running else "⚪ Idle")
        if running and st.button("🛑 Stop execution"):
            RUNNER_SERVICE.stop()
            st.info("Stop requested.")
        st.divider()
        st.caption(f"Data: `{get_data_dir()}`")

    if page == "Dashboard":
        dashboard.render(db, settings)
    elif page == "Create Automation":
        automation_editor.render(db, settings)
    elif page == "Workflow Builder":
        workflow_builder.render(db, settings)
    elif page == "Teach a Task":
        teach_page.render(db, settings)
    elif page == "Desktop Automation":
        desktop_page.render(db, settings)
    elif page == "Automation Library":
        automation_library.render(db, settings)
    elif page == "Execution Monitor":
        execution_monitor.render(db, settings)
    elif page == "Schedules":
        schedules_page.render(db, settings)
    elif page == "Settings":
        settings_page.render(db, settings)


if __name__ == "__main__":
    main()
