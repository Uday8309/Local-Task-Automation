"""Tests for the one-click Windows launcher (scripts/launcher.py).

All process management is mocked; no real servers are started and no
real browser is opened. Live launch behavior is verified separately in
a controlled environment.
"""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from scripts import launcher as core


@pytest.fixture()
def root(tmp_path):
    scripts = tmp_path / "scripts"
    scripts.mkdir()
    (tmp_path / "app.py").write_text("# app", encoding="utf-8")
    return tmp_path


def test_project_root_resolves_above_scripts(root):
    assert core.project_root(root / "scripts" / "launcher.py") == root


def test_venv_python_path(root):
    assert core.venv_python(root) == root / ".venv" / "Scripts" / "python.exe"


def test_check_python_missing(root):
    result = core.check_python(root)
    assert not result.ok
    assert "venv" in result.message.lower()


def test_check_python_runs(root):
    exe = root / ".venv" / "Scripts" / "python.exe"
    exe.parent.mkdir(parents=True)
    exe.write_text("fake", encoding="utf-8")
    fake = SimpleNamespace(returncode=0, stdout="Python 3.11.0\n", stderr="")
    with patch.object(core.subprocess, "run", return_value=fake):
        result = core.check_python(root)
    assert result.ok
    assert "3.11" in result.message


def test_check_dependencies_all_present(root):
    fake = SimpleNamespace(returncode=0, stdout="", stderr="")
    with patch.object(core.subprocess, "run", return_value=fake):
        result = core.check_dependencies(root / "python.exe")
    assert result.ok


def test_check_dependencies_missing_reports_fix(root):
    def fake_run(cmd, **kwargs):
        rc = 1 if "missingpkg" in cmd[-1] else 0
        return SimpleNamespace(returncode=rc, stdout="", stderr="")

    with (
        patch.object(core.subprocess, "run", side_effect=fake_run),
        patch.object(core, "REQUIRED_PACKAGES", ("okpkg", "missingpkg")),
    ):
        result = core.check_dependencies(root / "python.exe")
    assert not result.ok
    assert "missingpkg" in result.message
    assert "requirements.txt" in result.message


def test_check_playwright_browser_requires_executable(root):
    missing_exe = root / "missing-chromium.exe"
    fake = SimpleNamespace(
        returncode=0, stdout=f"{missing_exe}\n", stderr=""
    )
    with patch.object(core.subprocess, "run", return_value=fake):
        result = core.check_playwright_browser(root / "python.exe")
    assert not result.ok
    assert "playwright install chromium" in result.message


def test_check_playwright_browser_accepts_installed_executable(root):
    browser_exe = root / "chrome.exe"
    browser_exe.write_text("fake browser", encoding="utf-8")
    fake = SimpleNamespace(
        returncode=0, stdout=f"{browser_exe}\n", stderr=""
    )
    with patch.object(core.subprocess, "run", return_value=fake):
        result = core.check_playwright_browser(root / "python.exe")
    assert result.ok
    assert str(browser_exe) in result.message


def test_pid_roundtrip_and_stale_cleanup(root):
    assert core.read_server_pid(root) is None
    core.write_server_pid(root, 999999)
    assert core.read_server_pid(root) == 999999
    with (
        patch.object(core, "is_pid_alive", return_value=False),
        patch.object(core, "is_healthy", return_value=False),
    ):
        assert core.is_our_server_running(root) is None
    assert core.read_server_pid(root) is None


def test_is_our_server_requires_health(root):
    core.write_server_pid(root, 1234)
    with (
        patch.object(core, "is_pid_alive", return_value=True),
        patch.object(core, "is_healthy", return_value=False),
    ):
        assert core.is_our_server_running(root) is None
    assert core.read_server_pid(root) == 1234


def test_is_our_server_checks_requested_host_and_port(root):
    core.write_server_pid(root, 4321)
    with (
        patch.object(core, "is_pid_alive", return_value=True),
        patch.object(core, "is_healthy", return_value=True) as check,
    ):
        assert core.is_our_server_running(root, host="127.0.0.2", port=8502) == 4321
    check.assert_called_once_with("127.0.0.2", 8502)


def test_ensure_running_reuses_healthy_without_starting(root):
    opened = []
    with (
        patch.object(core, "is_our_server_running", return_value=None),
        patch.object(core, "is_healthy", return_value=True),
        patch.object(core, "launch_server") as launcher,
    ):
        report = core.ensure_running(root, browser_opener=opened.append)
    assert report.reused and not report.started
    launcher.assert_not_called()
    assert opened == [report.url]
    assert report.errors == []


def test_ensure_running_reuses_own_server(root):
    with (
        patch.object(core, "is_our_server_running", return_value=4242),
        patch.object(core, "launch_server") as launcher,
    ):
        report = core.ensure_running(root, open_browser=False)
    assert report.reused and report.pid == 4242
    launcher.assert_not_called()


def test_ensure_running_occupied_port_reports(root):
    opened = []
    with (
        patch.object(core, "is_our_server_running", return_value=None),
        patch.object(core, "is_healthy", return_value=False),
        patch.object(core, "is_port_open", return_value=True),
        patch.object(core, "launch_server") as launcher,
    ):
        report = core.ensure_running(root, browser_opener=opened.append)
    assert not report.started and not report.reused
    assert any("occupied" in e for e in report.errors)
    launcher.assert_not_called()
    assert opened == []


def test_ensure_running_starts_server_then_opens_browser(root):
    exe = root / ".venv" / "Scripts" / "python.exe"
    exe.parent.mkdir(parents=True)
    exe.write_text("fake", encoding="utf-8")
    opened = []
    with (
        patch.object(core, "is_our_server_running", return_value=None),
        patch.object(core, "is_healthy", return_value=False),
        patch.object(core, "is_port_open", return_value=False),
        patch.object(core, "check_python", return_value=core.CheckResult(True, "ok")),
        patch.object(core, "check_dependencies",
                     return_value=core.CheckResult(True, "ok")),
        patch.object(core, "launch_server",
                     return_value=SimpleNamespace(pid=7777)) as launcher,
        patch.object(core, "wait_for_health", return_value=True),
    ):
        report = core.ensure_running(root, browser_opener=opened.append)
    launcher.assert_called_once()
    assert report.started and report.pid == 7777
    assert opened == [report.url]
    assert core.read_server_pid(root) == 7777


def test_ensure_running_startup_timeout_skips_browser(root):
    exe = root / ".venv" / "Scripts" / "python.exe"
    exe.parent.mkdir(parents=True)
    exe.write_text("fake", encoding="utf-8")
    opened = []
    with (
        patch.object(core, "is_our_server_running", return_value=None),
        patch.object(core, "is_healthy", return_value=False),
        patch.object(core, "is_port_open", return_value=False),
        patch.object(core, "check_python", return_value=core.CheckResult(True, "ok")),
        patch.object(core, "check_dependencies",
                     return_value=core.CheckResult(True, "ok")),
        patch.object(core, "launch_server",
                     return_value=SimpleNamespace(pid=8888)),
        patch.object(core, "wait_for_health", return_value=False),
    ):
        report = core.ensure_running(root, browser_opener=opened.append)
    assert not report.started
    assert any("server.log" in e for e in report.errors)
    assert opened == []


def test_ensure_running_reports_missing_dependencies_without_starting(root):
    with (
        patch.object(core, "is_our_server_running", return_value=None),
        patch.object(core, "is_healthy", return_value=False),
        patch.object(core, "is_port_open", return_value=False),
        patch.object(core, "check_python", return_value=core.CheckResult(True, "ok")),
        patch.object(
            core,
            "check_dependencies",
            return_value=core.CheckResult(
                False, "Missing packages: streamlit. Install from requirements.txt."
            ),
        ) as dependency_check,
        patch.object(core, "launch_server") as launcher,
    ):
        report = core.ensure_running(root, open_browser=False)

    dependency_check.assert_called_once_with(core.venv_python(root))
    assert not report.started
    assert any("streamlit" in error for error in report.errors)
    launcher.assert_not_called()


def test_ensure_running_browser_failure_is_advisory(root):
    def boom(url):
        raise RuntimeError("no browser")

    with patch.object(core, "is_our_server_running", return_value=4242):
        report = core.ensure_running(root, browser_opener=boom)
    assert report.reused
    assert any("browser" in e for e in report.errors)

def test_stop_server_only_stops_recorded_pid(root):
    core.write_server_pid(root, 4242)
    with (
        patch.object(core, "is_pid_alive", side_effect=[True, True, False, False]),
        patch.object(core.subprocess, "run") as runner,
    ):
        result = core.stop_server(root)
    assert result.ok
    assert "4242" in result.message
    runner.assert_called_once()
    assert runner.call_args[0][0][:3] == ["taskkill", "/PID", "4242"]
    assert core.read_server_pid(root) is None


def test_stop_server_refuses_unrecorded_healthy_server(root):
    with patch.object(core, "is_healthy", return_value=True):
        result = core.stop_server(root)
    assert not result.ok
    assert "did not start it" in result.message


def test_stop_server_nothing_recorded_nothing_running(root):
    with patch.object(core, "is_healthy", return_value=False):
        result = core.stop_server(root)
    assert result.ok
    assert "nothing to stop" in result.message


def test_stop_server_clears_stale_record(root):
    core.write_server_pid(root, 4242)
    with patch.object(core, "is_pid_alive", return_value=False):
        result = core.stop_server(root)
    assert result.ok
    assert core.read_server_pid(root) is None


def test_wait_for_health_timeout_returns_none():
    """wait_for_health returns None when the bounded timeout expires."""
    calls = [0]

    def fake_healthy(host=core.DEFAULT_HOST, port=core.DEFAULT_PORT, timeout=5.0):
        calls[0] += 1
        return False

    def fake_sleep(seconds):
        calls[0] += 1

    with (
        patch.object(core, "is_healthy", side_effect=fake_healthy),
        patch.object(core.time, "sleep", side_effect=fake_sleep),
    ):
        result = core.wait_for_health(timeout_seconds=0.05, poll_interval=0.001)
    assert calls[0] >= 1, "is_healthy was never polled"
    assert result is None