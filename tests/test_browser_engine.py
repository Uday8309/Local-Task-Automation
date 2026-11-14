"""Focused tests for BrowserEngine without launching a real browser."""

import os
import subprocess
import sys
from types import ModuleType
from pathlib import Path
from threading import Event
from unittest.mock import MagicMock, patch

import pytest

from automation.browser_engine import BrowserEngine, BrowserEngineError, EngineStopped
from automation.settings_store import Settings


def test_default_timeout_ms_from_settings():
    settings = Settings(timeout_seconds=45)
    engine = BrowserEngine(settings, stop_event=Event(), execution_id="exec-1")
    assert engine.default_timeout_ms == 45000
    assert engine.settings is settings
    assert engine.execution_id == "exec-1"
    assert engine._page is None
    assert engine._context is None
    assert engine._playwright is None


def test_default_timeout_ms_zero():
    settings = Settings(timeout_seconds=0)
    engine = BrowserEngine(settings, stop_event=Event(), execution_id="exec-2")
    assert engine.default_timeout_ms == 0


def test_engine_initializes_empty_state():
    settings = Settings()
    engine = BrowserEngine(settings, stop_event=Event())
    assert engine.screenshots == []
    assert engine.extracted == {}
    assert engine.settings.headless is False
    assert engine.settings.browser_engine == "chromium"


def test_verify_text_success():
    settings = Settings(timeout_seconds=5)
    engine = BrowserEngine(settings, stop_event=Event(), execution_id="exec-text")
    mock_page = MagicMock()
    mock_el = MagicMock()
    mock_el.is_visible.return_value = True
    mock_page.get_by_text.return_value.first = mock_el
    engine._page = mock_page
    engine.verify_text("hello world", timeout_ms=100)


def test_verify_url_success():
    settings = Settings(timeout_seconds=5)
    engine = BrowserEngine(settings, stop_event=Event(), execution_id="exec-url")
    mock_page = MagicMock()
    mock_page.url = "http://example.com/page?fragment=foo"
    engine._page = mock_page
    engine.verify_url("foo", timeout_ms=100)


def test_take_screenshot_stores_path(tmp_path):
    os.environ["LTA_DATA_DIR"] = str(tmp_path)
    settings = Settings()
    engine = BrowserEngine(settings, stop_event=Event(), execution_id="exec-shot")
    mock_page = MagicMock()
    engine._page = mock_page
    engine.screenshots = []
    path = engine.take_screenshot("test-shot")
    assert path is not None
    assert path.endswith(".png")
    assert len(engine.screenshots) == 1
    mock_page.screenshot.assert_called_once()


def test_verify_text_timeout():
    settings = Settings(timeout_seconds=5)
    engine = BrowserEngine(settings, stop_event=Event(), execution_id="exec-text-timeout")
    mock_page = MagicMock()
    mock_el = MagicMock()
    mock_el.is_visible.return_value = False
    mock_page.get_by_text.return_value.first = mock_el
    mock_page.inner_text.return_value = "other text"
    engine._page = mock_page

    with patch("automation.browser_engine.time.time", side_effect=[0.0, 0.2]), \
         patch("automation.browser_engine.time.sleep"):
        with pytest.raises(BrowserEngineError) as exc_info:
            engine.verify_text("never appears", timeout_ms=100)
    assert "never appears" in str(exc_info.value)


def test_verify_url_timeout():
    settings = Settings(timeout_seconds=5)
    engine = BrowserEngine(settings, stop_event=Event(), execution_id="exec-url-timeout")
    mock_page = MagicMock()
    mock_page.url = "http://example.com/other"
    engine._page = mock_page

    with patch("automation.browser_engine.time.time", side_effect=[0.0, 0.2]), \
         patch("automation.browser_engine.time.sleep"):
        with pytest.raises(BrowserEngineError) as exc_info:
            engine.verify_url("missing", timeout_ms=100)
    assert "missing" in str(exc_info.value)


def test_take_screenshot_error():
    settings = Settings(timeout_seconds=5)
    engine = BrowserEngine(settings, stop_event=Event(), execution_id="exec-shot-err")
    mock_page = MagicMock()
    mock_page.screenshot.side_effect = OSError("screen capture failed")
    engine._page = mock_page
    engine.screenshots = []

    with pytest.raises(BrowserEngineError) as exc_info:
        engine.take_screenshot("err-shot")
    assert "Screenshot failed" in str(exc_info.value)
    assert len(engine.screenshots) == 0  # claim: screenshot not added on failure


def test_stop_event_cancellation():
    settings = Settings(timeout_seconds=5)
    stop_event = Event()
    stop_event.set()  # Already set
    engine = BrowserEngine(settings, stop_event=stop_event, execution_id="exec-stop")
    mock_page = MagicMock()
    engine._page = mock_page

    with pytest.raises(EngineStopped):
        engine.verify_text("anything", timeout_ms=1000)


def test_close_attempts_driver_after_context_error_once(caplog):
    engine = BrowserEngine(Settings(), stop_event=Event(), execution_id="close-once")
    context = MagicMock()
    driver = MagicMock()
    context.close.side_effect = RuntimeError("context close failed")
    engine._context = context
    engine._playwright = driver

    engine.close()
    engine.close()

    context.close.assert_called_once_with()
    driver.stop.assert_called_once_with()
    assert "browser context cleanup failed" in caplog.text


def test_start_failure_cleans_up_started_playwright_driver(tmp_path, monkeypatch):
    monkeypatch.setenv("LTA_DATA_DIR", str(tmp_path))
    driver = MagicMock()
    driver.chromium.launch_persistent_context.side_effect = RuntimeError(
        "simulated browser launch failure"
    )
    playwright_module = ModuleType("playwright")
    sync_api_module = ModuleType("playwright.sync_api")
    sync_api_module.sync_playwright = MagicMock(return_value=MagicMock(
        start=MagicMock(return_value=driver)
    ))

    engine = BrowserEngine(Settings(), stop_event=Event(), execution_id="partial-start")
    with patch.dict(sys.modules, {
        "playwright": playwright_module,
        "playwright.sync_api": sync_api_module,
    }):
        with pytest.raises(RuntimeError, match="simulated browser launch failure"):
            engine.start()

    driver.stop.assert_called_once_with()
    assert engine._playwright is None
    assert engine._context is None


class _FakeDownload:
    suggested_filename = "report.csv"

    def __init__(self, fail_after_write=False, suggested_filename=None):
        self.fail_after_write = fail_after_write
        if suggested_filename is not None:
            self.suggested_filename = suggested_filename
        self.saved_to = None

    def failure(self):
        return None

    def save_as(self, path):
        self.saved_to = Path(path)
        self.saved_to.write_bytes(b"synthetic download")
        if self.fail_after_write:
            raise OSError("simulated interrupted download")


def _download_engine(tmp_path, monkeypatch, download):
    data_dir = tmp_path / "data"
    download_dir = tmp_path / "downloads"
    extra_root = tmp_path / "extra-allowed"
    monkeypatch.setenv("LTA_DATA_DIR", str(data_dir))
    settings = Settings(
        download_dir=str(download_dir),
        allowed_directories=[str(extra_root)],
    )
    settings.ensure_dirs()
    extra_root.mkdir(parents=True, exist_ok=True)
    engine = BrowserEngine(settings, stop_event=Event(), execution_id="download-test")
    engine._pending_download = {"download": download, "at": 0}
    return engine, download_dir, extra_root


def test_download_is_saved_inside_configured_additional_root(tmp_path, monkeypatch):
    download = _FakeDownload()
    engine, _, allowed = _download_engine(tmp_path, monkeypatch, download)

    saved = Path(engine.wait_for_download(str(allowed / "reports" / "report.csv"), 100))

    assert saved == (allowed / "reports" / "report.csv").resolve()
    assert saved.read_bytes() == b"synthetic download"
    assert download.saved_to is not None
    assert not list(saved.parent.glob(".lta-download-*"))


def test_download_rejects_absolute_path_outside_allowed_roots(tmp_path, monkeypatch):
    download = _FakeDownload()
    engine, _, _ = _download_engine(tmp_path, monkeypatch, download)
    outside = tmp_path / "outside" / "report.csv"

    with pytest.raises(BrowserEngineError, match="outside permitted"):
        engine.wait_for_download(str(outside), 100)

    assert download.saved_to is None
    assert not outside.exists()


def test_download_rejects_parent_directory_traversal(tmp_path, monkeypatch):
    download = _FakeDownload()
    engine, _, _ = _download_engine(tmp_path, monkeypatch, download)
    outside = tmp_path / "outside" / "report.csv"

    with pytest.raises(BrowserEngineError, match="outside permitted"):
        engine.wait_for_download("../outside/report.csv", 100)

    assert download.saved_to is None
    assert not outside.exists()


def test_download_rejects_existing_symlink_to_outside_root(tmp_path, monkeypatch):
    download = _FakeDownload()
    engine, _, allowed = _download_engine(tmp_path, monkeypatch, download)
    outside = tmp_path / "outside"
    outside.mkdir()
    link = allowed / "escape"
    try:
        link.symlink_to(outside, target_is_directory=True)
    except (OSError, NotImplementedError) as exc:
        if os.name != "nt":
            pytest.skip(f"directory symlink creation is unavailable: {exc}")
        junction = subprocess.run(
            ["cmd.exe", "/d", "/c", "mklink", "/J", str(link), str(outside)],
            capture_output=True,
            text=True,
            check=False,
        )
        if junction.returncode != 0:
            pytest.skip(
                "neither a directory symlink nor an NTFS junction could be "
                f"created: {exc}; {junction.stderr or junction.stdout}"
            )

    try:
        with pytest.raises(BrowserEngineError, match="outside permitted"):
            engine.wait_for_download(str(link / "report.csv"), 100)

        assert download.saved_to is None
        assert not (outside / "report.csv").exists()
    finally:
        link.rmdir()


def test_download_creates_nonexistent_destination_inside_allowed_root(
    tmp_path, monkeypatch
):
    download = _FakeDownload()
    engine, download_dir, _ = _download_engine(tmp_path, monkeypatch, download)

    saved = Path(engine.wait_for_download("new/reports.2026", 100))

    assert saved == (download_dir / "new" / "reports.2026" / "report.csv").resolve()
    assert saved.read_bytes() == b"synthetic download"


def test_download_rejects_malformed_destination_before_writing(tmp_path, monkeypatch):
    download = _FakeDownload()
    engine, _, _ = _download_engine(tmp_path, monkeypatch, download)

    with pytest.raises(BrowserEngineError, match="Invalid or unpermitted"):
        engine.wait_for_download("bad\x00name.csv", 100)

    assert download.saved_to is None


def test_failed_download_does_not_leave_partial_final_or_staging_file(
    tmp_path, monkeypatch
):
    download = _FakeDownload(fail_after_write=True)
    engine, _, allowed = _download_engine(tmp_path, monkeypatch, download)
    destination = allowed / "reports" / "partial.csv"

    with pytest.raises(BrowserEngineError, match="Could not save download"):
        engine.wait_for_download(str(destination), 100)

    assert download.saved_to is not None and download.saved_to.exists() is False
    assert not destination.exists()
    assert not list(destination.parent.glob(".lta-download-*"))


def test_download_rejects_path_components_in_suggested_filename(tmp_path, monkeypatch):
    download = _FakeDownload(suggested_filename="../outside.csv")
    engine, _, _ = _download_engine(tmp_path, monkeypatch, download)

    with pytest.raises(BrowserEngineError, match="invalid suggested filename"):
        engine.wait_for_download("reports", 100)

    assert download.saved_to is None
