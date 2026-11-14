"""Tests for the one-click Windows launcher (scripts/launcher.py).

All process management is mocked; no real servers are started and no
real browser is opened. Live launch behavior is verified separately in
a controlled environment.
"""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
import json
from unittest.mock import MagicMock, patch

import pytest

from scripts import launcher as core
from scripts import streamlit_entry


@pytest.fixture()
def root(tmp_path):
    scripts = tmp_path / "scripts"
    scripts.mkdir()
    (tmp_path / "app.py").write_text("# app", encoding="utf-8")
    return tmp_path


def _process_record(pid, launch_id="launch-test"):
    return {
        "pid": pid,
        "launch_id": launch_id,
        "creation_time": "created-at",
        "executable": r"C:\Python\python.exe",
        "command_line": f'python scripts\\streamlit_entry.py --lta-launch-id {launch_id}',
    }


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
    core.write_server_record(root, _process_record(999999))
    assert core.read_server_pid(root) == 999999
    with (
        patch.object(core, "is_pid_alive", return_value=False),
        patch.object(core, "is_healthy", return_value=False),
    ):
        assert core.is_our_server_running(root) is None
    assert core.read_server_pid(root) is None


def test_is_our_server_requires_health(root):
    core.write_server_record(root, _process_record(1234))
    with (
        patch.object(core, "is_pid_alive", return_value=True),
        patch.object(core, "process_matches_record", return_value=True),
        patch.object(core, "is_healthy", return_value=False),
    ):
        assert core.is_our_server_running(root) is None
    assert core.read_server_pid(root) == 1234


def test_is_our_server_checks_requested_host_and_port(root):
    core.write_server_record(root, _process_record(4321))
    with (
        patch.object(core, "is_pid_alive", return_value=True),
        patch.object(core, "process_matches_record", return_value=True),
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
    launch_record = {
        "pid": 7777,
        "launch_id": "test-launch",
        "creation_time": 123.0,
        "executable": str(exe),
        "command_line": "--lta-launch-id test-launch",
    }

    def fake_launch(launch_root, *_args):
        core.write_server_record(launch_root, launch_record)
        return SimpleNamespace(
            pid=7777, launch_id="test-launch", identity=launch_record
        )

    with (
        patch.object(core, "is_our_server_running", return_value=None),
        patch.object(core, "is_healthy", return_value=False),
        patch.object(core, "is_port_open", return_value=False),
        patch.object(core, "check_python", return_value=core.CheckResult(True, "ok")),
        patch.object(core, "check_dependencies",
                     return_value=core.CheckResult(True, "ok")),
        patch.object(core, "launch_server", side_effect=fake_launch) as launcher,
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
                     return_value=SimpleNamespace(
                         pid=8888, launch_id="test-launch"
                     )),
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
    record = _process_record(4242)
    core.write_server_record(root, record)
    with (
        patch.object(core, "is_pid_alive", return_value=True),
        patch.object(core, "process_matches_record", return_value=True),
        patch.object(core.os, "kill") as send_signal,
        patch.object(core, "_wait_for_process_exit", side_effect=[False, True]),
        patch.object(core, "_force_terminate") as force_terminate,
    ):
        status_path = core.shutdown_status_path(root, record["launch_id"])
        status_path.parent.mkdir(exist_ok=True)
        status_path.write_text(json.dumps({
            "process_id": 4242,
            "launch_id": record["launch_id"],
            "completed": False,
        }), encoding="utf-8")
        result = core.stop_server(root)
    assert result.ok
    assert "forcefully terminated" in result.message
    assert "incomplete shutdown" in result.message
    send_signal.assert_called_once()
    assert send_signal.call_args[0][0] == 4242
    force_terminate.assert_called_once_with(record)
    assert core.read_server_pid(root) is None


def test_stop_server_accepts_confirmed_graceful_exit(root):
    record = _process_record(5151)
    core.write_server_record(root, record)
    with (
        patch.object(core, "is_pid_alive", return_value=True),
        patch.object(core, "process_matches_record", return_value=True),
        patch.object(core.os, "kill") as send_signal,
        patch.object(core, "_wait_for_process_exit", return_value=True),
        patch.object(core, "_force_terminate") as force_terminate,
    ):
        status_path = core.shutdown_status_path(root, record["launch_id"])
        status_path.parent.mkdir(exist_ok=True)
        status_path.write_text(json.dumps({
            "process_id": 5151,
            "launch_id": record["launch_id"],
            "completed": True,
        }), encoding="utf-8")
        result = core.stop_server(root)

    assert result.ok
    assert "Graceful shutdown completed" in result.message
    expected_signal = (
        core.signal.CTRL_BREAK_EVENT
        if core.os.name == "nt"
        else core.signal.SIGTERM
    )
    send_signal.assert_called_once_with(5151, expected_signal)
    force_terminate.assert_not_called()
    assert core.read_server_pid(root) is None


def test_process_identity_accepts_exact_launch_and_rejects_reuse(monkeypatch):
    record = _process_record(6161)
    live = {
        "creation_time": record["creation_time"],
        "executable": record["executable"],
        "command_line": record["command_line"],
    }
    monkeypatch.setattr(core, "get_process_identity", lambda _pid: live)
    assert core.process_matches_record(record)

    live["creation_time"] = "different-process-creation"
    assert not core.process_matches_record(record)


def test_launch_records_unique_id_and_process_identity(root, monkeypatch):
    captured = {}
    launch_id = "fresh-launch-id"

    def fake_popen(args, **kwargs):
        captured["args"] = args
        captured["kwargs"] = kwargs
        return SimpleNamespace(pid=7171)

    def fake_identity(_pid):
        args = captured["args"]
        command_line = " ".join(str(arg) for arg in args)
        return {
            "creation_time": "created",
            "executable": str(core.venv_python(root)),
            "command_line": command_line,
        }

    monkeypatch.setattr(core.uuid, "uuid4", lambda: SimpleNamespace(hex=launch_id))
    monkeypatch.setattr(core.subprocess, "Popen", fake_popen)
    monkeypatch.setattr(core, "get_process_identity", fake_identity)
    launched = core.launch_server(root)

    record = core.read_server_record(root)
    assert launched.launch_id == launch_id
    assert record is not None
    assert record["pid"] == 7171
    assert record["launch_id"] == launch_id
    assert "--lta-launch-id" in captured["args"]
    assert launch_id in captured["args"]
    if core.os.name == "nt":
        assert captured["kwargs"]["creationflags"] == core.subprocess.CREATE_NEW_PROCESS_GROUP
        assert "start_new_session" not in captured["kwargs"]
    else:
        assert captured["kwargs"]["start_new_session"] is True


def test_unverified_process_is_never_signaled_or_force_terminated(root):
    core.write_server_record(root, _process_record(8182))
    with (
        patch.object(core, "is_pid_alive", return_value=True),
        patch.object(core, "process_matches_record", return_value=False),
        patch.object(core.os, "kill") as send_signal,
        patch.object(core, "_force_terminate") as force_terminate,
    ):
        result = core.stop_server(root)
    assert not result.ok
    send_signal.assert_not_called()
    force_terminate.assert_not_called()


def test_posix_forced_termination_only_signals_verified_dedicated_group(monkeypatch):
    calls = []
    monkeypatch.setattr(core, "os", SimpleNamespace(
        name="posix", getpgid=lambda pid: pid,
        killpg=lambda pgid, sig: calls.append((pgid, sig)),
    ))
    monkeypatch.setattr(core, "process_matches_record", lambda _record: True)
    record = _process_record(42424)

    assert core._terminate_verified_process(record)
    assert calls == [(42424, getattr(core.signal, "SIGKILL", 9))]


def test_posix_forced_termination_protects_other_process_group(monkeypatch):
    calls = []
    monkeypatch.setattr(core, "os", SimpleNamespace(
        name="posix", getpgid=lambda _pid: 999,
        killpg=lambda *args: calls.append(args),
    ))
    monkeypatch.setattr(core, "process_matches_record", lambda _record: True)

    assert not core._terminate_verified_process(_process_record(42425))
    assert calls == []


def test_streamlit_entry_ignores_repeated_signals_until_final_marker(
    root, monkeypatch
):
    handlers = {}
    original_handlers = {sig: object() for sig in (
        streamlit_entry.signal.SIGINT,
        streamlit_entry.signal.SIGTERM,
    )}

    def fake_signal(signum, handler):
        handlers[signum] = handler

    monkeypatch.setattr(streamlit_entry.signal, "getsignal", original_handlers.get)
    monkeypatch.setattr(streamlit_entry.signal, "signal", fake_signal)
    monkeypatch.setattr(streamlit_entry, "PROJECT_ROOT", root)
    guard = SimpleNamespace(close=MagicMock())
    monkeypatch.setattr(
        streamlit_entry, "create_current_process_tree_guard", lambda: guard
    )
    shutdown_calls = []
    drain_signals = []
    launch_id = "entry-unique-id"
    status_path = core.shutdown_status_path(root, launch_id)

    def fake_shutdown(**kwargs):
        shutdown_calls.append(kwargs)
        drain_signals.append((
            handlers[streamlit_entry.signal.SIGINT],
            handlers[streamlit_entry.signal.SIGTERM],
        ))
        assert not status_path.exists()
        return streamlit_entry.ShutdownResult(False, True)

    def fake_streamlit_main(**_kwargs):
        handlers[streamlit_entry.signal.SIGTERM](None, None)

    result = streamlit_entry.run(
        streamlit_main=fake_streamlit_main,
        shutdown=fake_shutdown,
        launch_id=launch_id,
    )

    assert result == 2
    assert drain_signals == [(
        streamlit_entry.signal.SIG_IGN,
        streamlit_entry.signal.SIG_IGN,
    )]
    assert shutdown_calls == [{"timeout": streamlit_entry.SHUTDOWN_TIMEOUT_SECONDS}]
    guard.close.assert_called_once_with()
    marker = json.loads(status_path.read_text(encoding="utf-8"))
    assert marker["launch_id"] == launch_id
    assert marker["process_id"] == streamlit_entry.os.getpid()
    assert marker["completed"] is False


def test_reused_pid_is_never_signaled_or_force_terminated(root):
    record = _process_record(8181)
    core.write_server_record(root, record)
    with (
        patch.object(core, "is_pid_alive", return_value=True),
        patch.object(core, "process_matches_record", return_value=False),
        patch.object(core.os, "kill") as send_signal,
        patch.object(core, "_force_terminate") as force_terminate,
    ):
        result = core.stop_server(root)
    assert not result.ok
    assert "may have been reused" in result.message
    send_signal.assert_not_called()
    force_terminate.assert_not_called()


def test_stale_status_marker_from_other_launch_is_rejected(root):
    status_path = core.shutdown_status_path(root, "new-launch")
    status_path.parent.mkdir(exist_ok=True)
    status_path.write_text(json.dumps({
        "process_id": 9191,
        "launch_id": "old-launch",
        "completed": True,
    }), encoding="utf-8")

    assert core._consume_shutdown_status(root, "new-launch", 9191) is None


def test_status_marker_cleanup_failure_cannot_confirm_shutdown(root, monkeypatch):
    launch_id = "cleanup-failure"
    status_path = core.shutdown_status_path(root, launch_id)
    status_path.parent.mkdir(exist_ok=True)
    status_path.write_text(json.dumps({
        "process_id": 9192,
        "launch_id": launch_id,
        "completed": True,
    }), encoding="utf-8")
    unlink = Path.unlink

    def fail_marker_unlink(path, *args, **kwargs):
        if path == status_path:
            raise PermissionError("locked marker")
        return unlink(path, *args, **kwargs)

    monkeypatch.setattr(Path, "unlink", fail_marker_unlink)
    assert core._consume_shutdown_status(root, launch_id, 9192) is None


def test_marker_cleanup_failure_prevents_launch(root, monkeypatch):
    launch_id = "blocked-cleanup"
    status_path = core.shutdown_status_path(root, launch_id)
    status_path.parent.mkdir(exist_ok=True)
    status_path.write_text("stale", encoding="utf-8")
    original_unlink = Path.unlink

    def fail_status_cleanup(path, *args, **kwargs):
        if path.name.startswith("shutdown-"):
            raise PermissionError("cannot clear")
        return original_unlink(path, *args, **kwargs)

    monkeypatch.setattr(core.uuid, "uuid4", lambda: SimpleNamespace(hex=launch_id))
    monkeypatch.setattr(Path, "unlink", fail_status_cleanup)
    with patch.object(core.subprocess, "Popen") as popen:
        with pytest.raises(RuntimeError, match="Cannot clear launch status"):
            core.launch_server(root)
    popen.assert_not_called()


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
    core.write_server_record(root, _process_record(4242))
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
