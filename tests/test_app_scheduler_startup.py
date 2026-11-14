"""Application scheduler startup wiring, isolated from scheduler threads."""

from __future__ import annotations

from pathlib import Path

import pytest

pytest.importorskip("streamlit.testing.v1")

from streamlit.testing.v1 import AppTest

ROOT = Path(__file__).resolve().parent.parent


def test_scheduler_starts_on_dashboard_and_is_shared_across_reruns(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    import app
    import automation.thread_diagnostics as diagnostics

    monkeypatch.setenv("LTA_DATA_DIR", str(tmp_path / "app-startup"))
    monkeypatch.chdir(ROOT)
    monkeypatch.setattr(
        diagnostics, "start_thread_stack_diagnostics", lambda data_dir: None
    )
    app.get_database.clear()
    app._start_scheduler_once.clear()

    calls = []
    service = object()

    def fake_ensure_started(db, settings):
        calls.append((db, settings))
        return service

    monkeypatch.setattr(
        app.SCHEDULES_SERVICE, "ensure_started", fake_ensure_started
    )
    try:
        first_session = AppTest.from_file(
            str(ROOT / "app.py"), default_timeout=30
        ).run()
        assert not first_session.exception, first_session.exception
        assert first_session.radio(key="page").value == "Dashboard"
        assert len(calls) == 1

        # A navigation rerun and a second browser session share the cached
        # process resource and do not make another startup request.
        first_session.radio(key="page").set_value("Automation Library").run()
        assert not first_session.exception, first_session.exception
        second_session = AppTest.from_file(
            str(ROOT / "app.py"), default_timeout=30
        ).run()
        assert not second_session.exception, second_session.exception
        assert len(calls) == 1
    finally:
        app._start_scheduler_once.clear()
        app.get_database.clear()
