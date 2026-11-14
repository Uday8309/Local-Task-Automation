"""Settings page: browser, execution, logging, storage and Ollama options."""

from __future__ import annotations

from pathlib import Path

import streamlit as st

from automation.database import Database
from automation.settings_store import Settings, load_settings, save_settings


def render(db: Database, settings: Settings) -> None:
    """Render the settings page."""
    st.title("⚙️ Settings")
    st.caption(f"Data directory: `{settings.data_dir}`")

    with st.form("settings_form"):
        st.subheader("🌐 Browser")
        b1, b2 = st.columns(2)
        engine = b1.selectbox(
            "Browser engine",
            ["chromium", "firefox", "webkit"],
            index=["chromium", "firefox", "webkit"].index(settings.browser_engine)
            if settings.browser_engine in ("chromium", "firefox", "webkit") else 0,
        )
        headless = b2.checkbox("Headless (no visible window)", value=settings.headless)
        st.caption("Visible browser mode is the default; headless is for advanced use.")

        st.subheader("⏱️ Execution")
        e1, e2, e3 = st.columns(3)
        step_timeout = e1.number_input(
            "Default step timeout (s)", 5, 600, int(settings.timeout_seconds)
        )
        wf_timeout = e2.number_input(
            "Workflow timeout (s)", 30, 7200, int(settings.workflow_timeout_seconds)
        )
        retry = e3.number_input("Default retries", 0, 5, int(settings.retry_count))
        download_dir = st.text_input(
            "Default download directory",
            value=str(settings.download_path),
        )

        st.subheader("📸 Logging & screenshots")
        l1, l2 = st.columns(2)
        save_logs = l1.checkbox("Save execution logs to disk", value=settings.save_logs)
        shots = l2.checkbox("Capture screenshots on failure", value=settings.capture_screenshots)
        log_level = st.selectbox(
            "Log level", ["DEBUG", "INFO", "WARNING", "ERROR"],
            index=["DEBUG", "INFO", "WARNING", "ERROR"].index(settings.log_level)
            if settings.log_level in ("DEBUG", "INFO", "WARNING", "ERROR") else 1,
        )

        st.subheader("📁 Permitted directories (file actions)")
        st.caption("File operations are blocked outside these folders. "
                   "Separate multiple paths with semicolons.")
        allowed = st.text_input(
            "Allowed directories",
            value="; ".join(settings.allowed_directories),
        )

        st.subheader("🤖 Optional Ollama model endpoint")
        st.caption("Optional. Core features work without Ollama. When enabled, "
                   "Plain English task text and URL/folder context are sent "
                   "to the configured endpoint, which may be remote.")
        o1, o2, o3 = st.columns([1, 2, 1])
        ollama_enabled = o1.checkbox("Enable Ollama assist", value=settings.ollama_enabled)
        ollama_endpoint = o2.text_input("Endpoint", value=settings.ollama_endpoint)
        ollama_model = o3.text_input("Model", value=settings.ollama_model)

        submitted = st.form_submit_button("💾 Save settings", type="primary")
        if submitted:
            settings.browser_engine = engine
            settings.headless = headless
            settings.timeout_seconds = int(step_timeout)
            settings.workflow_timeout_seconds = int(wf_timeout)
            settings.retry_count = int(retry)
            settings.download_dir = str(download_dir)
            settings.save_logs = save_logs
            settings.capture_screenshots = shots
            settings.log_level = log_level
            settings.allowed_directories = [
                p.strip() for p in allowed.split(";") if p.strip()
            ]
            settings.ollama_enabled = ollama_enabled
            settings.ollama_endpoint = ollama_endpoint.strip()
            settings.ollama_model = ollama_model.strip()
            save_settings(settings)
            st.success("Settings saved to the local data directory.")

    _ollama_status(settings)
    _danger_zone(db, settings)


def _ollama_status(settings: Settings) -> None:
    """Show whether the optional Ollama endpoint is reachable."""
    st.subheader("Ollama status")
    if st.button("🔌 Check Ollama connection"):
        from automation.ollama_client import check_connection
        ok, message = check_connection(settings.ollama_endpoint, settings.ollama_model)
        if ok:
            st.success(message)
        else:
            st.warning(message + " The application works fully without it.")


def _danger_zone(db: Database, settings: Settings) -> None:
    """Delete stored history, screenshots and logs."""
    st.divider()
    st.subheader("🗑️ Data management")
    confirm = st.checkbox(
        "I understand this permanently deletes execution history, "
        "screenshots and logs."
    )
    if st.button("Delete execution history and screenshots", disabled=not confirm):
        removed = db.delete_execution_history()
        for folder in (settings.screenshots_dir, settings.logs_dir):
            if Path(folder).exists():
                for item in Path(folder).glob("*"):
                    try:
                        if item.is_file():
                            item.unlink()
                    except OSError:
                        pass
        st.success(f"Deleted {removed} execution record(s) and local artifacts.")
        st.rerun()
