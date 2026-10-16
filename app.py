"""Local Task Automation Studio - Streamlit application entry point.

Run with:
    streamlit run app.py

Binds to localhost only - never exposed to the public internet by default.
"""

from __future__ import annotations

import streamlit as st

from automation.database import Database
from automation.runner import RUNNER_SERVICE
from automation.settings_store import get_data_dir, load_settings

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
    return Database(get_data_dir() / "automation.db")


def main() -> None:
    """Render the sidebar navigation and the selected page."""
    db = get_database()
    settings = load_settings()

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
        st.caption("Local-first · no paid APIs · no telemetry")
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
