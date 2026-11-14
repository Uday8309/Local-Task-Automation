"""One-click Windows launcher for Local Task Automation Studio.

Responsibilities:

* Verify the project virtualenv Python exists and runs.
* Verify required packages and the Playwright Chromium browser are installed.
* Reuse an already-healthy server instead of starting a duplicate.
* Start the Streamlit server bound to localhost, record its PID.
* Open the browser only after the server reports healthy.
* Stop only the server this launcher started (never unrelated processes).

The server is always launched with the project's ``.streamlit/config.toml``
(localhost bind, Streamlit usage statistics disabled). Process management is delegated to small
helpers below, which the test suite mocks; no real server is started in tests.
"""

from __future__ import annotations

import os
import json
import signal
import socket
import subprocess
import sys
import time
import uuid
import urllib.request
from dataclasses import dataclass, field
from pathlib import Path
from types import SimpleNamespace
from typing import Callable, List, Optional

DEFAULT_HOST = "127.0.0.1"
DEFAULT_PORT = 8501
DEFAULT_TIMEOUT_SECONDS = 60.0
GRACEFUL_STOP_TIMEOUT_SECONDS = 50.0
FORCED_STOP_TIMEOUT_SECONDS = 5.0

# Packages the app imports at startup; checked before launching so the user
# gets an actionable message instead of a half-started server.
REQUIRED_PACKAGES = (
    "streamlit",
    "playwright",
    "yaml",
    "pyautogui",
)

APP_URL = f"http://{DEFAULT_HOST}:{DEFAULT_PORT}"


@dataclass
class CheckResult:
    """Outcome of a single pre-flight check."""

    ok: bool
    message: str


@dataclass
class RunReport:
    """Summary of an ``ensure_running`` attempt for the console UI."""

    started: bool = False
    reused: bool = False
    pid: Optional[int] = None
    launch_id: Optional[str] = None
    url: str = APP_URL
    errors: List[str] = field(default_factory=list)


# ---------------------------------------------------------------------------
# Paths
# ---------------------------------------------------------------------------


def project_root(launcher_file: Path) -> Path:
    """Return the project root (the parent of the ``scripts`` directory)."""
    return Path(launcher_file).resolve().parent.parent


def venv_python(root: Path) -> Path:
    """Path to the project virtualenv's Python executable."""
    return Path(root) / ".venv" / "Scripts" / "python.exe"


def pid_file(root: Path) -> Path:
    """Location of the recorded server PID file (inside .app_data)."""
    return Path(root) / ".app_data" / ".streamlit_server.pid"


def server_log_path(root: Path) -> Path:
    """Location of the Streamlit server log written on launch."""
    return Path(root) / ".app_data" / "server.log"


def shutdown_status_path(root: Path, launch_id: str) -> Path:
    """Location of the app's result for a unique server launch."""
    return Path(root) / ".app_data" / f"shutdown-{launch_id}.status"


# ---------------------------------------------------------------------------
# Pre-flight checks
# ---------------------------------------------------------------------------


def check_python(root: Path) -> CheckResult:
    """Verify the virtualenv Python exists and reports its version."""
    exe = venv_python(root)
    if not exe.exists():
        return CheckResult(
            False,
            "Project virtualenv not found. Create it with: "
            "python -m venv .venv  (then install requirements.txt)",
        )
    try:
        proc = subprocess.run(  # noqa: S603 - fixed argv, no shell
            [str(exe), "--version"],
            capture_output=True,
            text=True,
            timeout=30,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        return CheckResult(False, f"Could not run the virtualenv Python: {exc}")
    version = (proc.stdout or proc.stderr).strip()
    if proc.returncode != 0:
        return CheckResult(False, f"Virtualenv Python failed to run: {version}")
    return CheckResult(True, f"Python OK ({version})")


def check_dependencies(python_exe: Path) -> CheckResult:
    """Verify each required package is importable by the virtualenv."""
    missing: List[str] = []
    for pkg in REQUIRED_PACKAGES:
        proc = subprocess.run(  # noqa: S603 - fixed argv, no shell
            [str(python_exe), "-c", f"import {pkg}"],
            capture_output=True,
            text=True,
            timeout=60,
        )
        if proc.returncode != 0:
            missing.append(pkg)
    if missing:
        return CheckResult(
            False,
            f"Missing packages: {', '.join(missing)}. "
            "Install from requirements.txt.",
        )
    return CheckResult(True, "All required packages are installed.")


def check_playwright_browser(python_exe: Path) -> CheckResult:
    """Verify the Playwright Chromium executable is present."""
    code = (
        "from playwright.sync_api import sync_playwright; "
        "p = sync_playwright().start(); "
        "print(p.chromium.executable_path); p.stop()"
    )
    try:
        proc = subprocess.run(  # noqa: S603 - fixed argv, no shell
            [str(python_exe), "-c", code],
            capture_output=True,
            text=True,
            timeout=60,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        return CheckResult(False, f"Could not check Playwright: {exc}")
    lines = [ln.strip() for ln in (proc.stdout or "").splitlines() if ln.strip()]
    exe_path = lines[-1] if lines else ""
    if proc.returncode != 0 or not exe_path or not Path(exe_path).exists():
        return CheckResult(
            False,
            "Playwright Chromium is not installed. Run: "
            "playwright install chromium",
        )
    return CheckResult(True, f"Chromium ready ({exe_path})")



# ---------------------------------------------------------------------------
# PID + health helpers
# ---------------------------------------------------------------------------


def read_server_pid(root: Path) -> Optional[int]:
    """Return the recorded server PID, or None if absent/unreadable."""
    try:
        data = json.loads(pid_file(root).read_text(encoding="utf-8"))
        return int(data["pid"])
    except OSError:
        return None
    except (ValueError, KeyError, TypeError):
        try:
            return int(pid_file(root).read_text(encoding="utf-8").strip())
        except (OSError, ValueError):
            return None


def read_server_record(root: Path) -> Optional[dict]:
    """Read the launch identity record; legacy PID-only records are invalid."""
    try:
        record = json.loads(pid_file(root).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    required = ("pid", "launch_id", "creation_time", "executable", "command_line")
    if not isinstance(record, dict) or any(key not in record for key in required):
        return None
    return record


def write_server_record(root: Path, record: dict) -> None:
    """Persist PID and immutable identity for the launched server."""
    pf = pid_file(root)
    pf.parent.mkdir(parents=True, exist_ok=True)
    pf.write_text(json.dumps(record), encoding="utf-8")


def write_server_pid(root: Path, pid: int) -> None:
    """Compatibility helper for PID-only records; these are never stoppable."""
    pf = pid_file(root)
    pf.parent.mkdir(parents=True, exist_ok=True)
    pf.write_text(str(pid), encoding="utf-8")


def clear_server_pid(root: Path) -> None:
    """Remove the recorded PID file if present."""
    try:
        pid_file(root).unlink()
    except OSError:
        pass


def is_pid_alive(pid: int) -> bool:
    """True if a process with this PID exists (Windows-safe)."""
    if pid <= 0:
        return False
    if os.name == "nt":
        proc = subprocess.run(  # noqa: S603 - fixed argv, no shell
            ["tasklist", "/FI", f"PID eq {pid}", "/NH"],
            capture_output=True,
            text=True,
        )
        return str(pid) in (proc.stdout or "")
    try:
        os.kill(pid, 0)
    except OSError:
        return False
    return True


def _windows_creation_time(pid: int) -> Optional[int]:
    """Return a process object's creation FILETIME using a process handle."""
    if os.name != "nt":
        return None
    import ctypes
    from ctypes import wintypes

    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.OpenProcess.argtypes = (wintypes.DWORD, wintypes.BOOL, wintypes.DWORD)
    kernel32.OpenProcess.restype = wintypes.HANDLE
    kernel32.CloseHandle.argtypes = (wintypes.HANDLE,)
    kernel32.CloseHandle.restype = wintypes.BOOL
    kernel32.GetProcessTimes.argtypes = (
        wintypes.HANDLE,
        ctypes.POINTER(wintypes.FILETIME),
        ctypes.POINTER(wintypes.FILETIME),
        ctypes.POINTER(wintypes.FILETIME),
        ctypes.POINTER(wintypes.FILETIME),
    )
    kernel32.GetProcessTimes.restype = wintypes.BOOL
    handle = kernel32.OpenProcess(0x1000, False, pid)  # QUERY_LIMITED_INFORMATION
    if not handle:
        return None
    try:
        creation = wintypes.FILETIME()
        exit_time = wintypes.FILETIME()
        kernel_time = wintypes.FILETIME()
        user_time = wintypes.FILETIME()
        if not kernel32.GetProcessTimes(
            handle,
            ctypes.byref(creation),
            ctypes.byref(exit_time),
            ctypes.byref(kernel_time),
            ctypes.byref(user_time),
        ):
            return None
        return (creation.dwHighDateTime << 32) | creation.dwLowDateTime
    finally:
        kernel32.CloseHandle(handle)


def get_process_identity(pid: int) -> Optional[dict]:
    """Read executable, command line, and creation identity without dependencies."""
    if pid <= 0:
        return None
    if os.name == "nt":
        script = (
            f"$p = Get-CimInstance Win32_Process -Filter 'ProcessId = {pid}'; "
            "if ($null -eq $p) { exit 2 }; "
            "$p | Select-Object ProcessId,ExecutablePath,CommandLine "
            "| ConvertTo-Json -Compress"
        )
        try:
            result = subprocess.run(
                ["powershell.exe", "-NoProfile", "-NonInteractive", "-Command", script],
                capture_output=True,
                text=True,
                timeout=5,
            )
            data = json.loads(result.stdout) if result.returncode == 0 else None
            creation_time = _windows_creation_time(pid)
        except (OSError, subprocess.SubprocessError, ValueError):
            return None
        if not isinstance(data, dict) or creation_time is None:
            return None
        return {
            "creation_time": creation_time,
            "executable": os.path.normcase(
                os.path.abspath(data.get("ExecutablePath") or "")
            ),
            "command_line": data.get("CommandLine") or "",
        }

    proc = Path("/proc") / str(pid)
    try:
        stat = (proc / "stat").read_text(encoding="utf-8")
        # The command name may contain spaces and parentheses; parse after its
        # final close paren, where field 22 is the 20th remaining value.
        fields = stat[stat.rfind(")") + 2:].split()
        creation_time = fields[19]
        executable = os.path.realpath(proc / "exe")
        command_line = (proc / "cmdline").read_bytes().replace(b"\0", b" ").decode()
    except (OSError, IndexError, UnicodeError):
        return None
    return {
        "creation_time": creation_time,
        "executable": executable,
        "command_line": command_line.strip(),
    }


def process_matches_record(record: dict) -> bool:
    """Fail closed unless the live process still matches its launch record."""
    live = get_process_identity(int(record["pid"]))
    if live is None:
        return False
    expected_executable = os.path.normcase(os.path.abspath(record["executable"]))
    live_executable = os.path.normcase(os.path.abspath(live["executable"]))
    return (
        live["creation_time"] == record["creation_time"]
        and live_executable == expected_executable
        and live["command_line"] == record["command_line"]
        and f"--lta-launch-id {record['launch_id']}" in live["command_line"]
    )


def _terminate_verified_process(record: dict) -> bool:
    """Terminate only the verified process object, never a reused PID."""
    pid = int(record["pid"])
    if os.name == "nt":
        import ctypes

        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        from ctypes import wintypes

        kernel32.OpenProcess.argtypes = (
            wintypes.DWORD, wintypes.BOOL, wintypes.DWORD
        )
        kernel32.OpenProcess.restype = wintypes.HANDLE
        kernel32.CloseHandle.argtypes = (wintypes.HANDLE,)
        kernel32.CloseHandle.restype = wintypes.BOOL
        kernel32.TerminateProcess.argtypes = (wintypes.HANDLE, wintypes.UINT)
        kernel32.TerminateProcess.restype = wintypes.BOOL
        kernel32.GetProcessTimes.argtypes = (
            wintypes.HANDLE,
            ctypes.POINTER(wintypes.FILETIME),
            ctypes.POINTER(wintypes.FILETIME),
            ctypes.POINTER(wintypes.FILETIME),
            ctypes.POINTER(wintypes.FILETIME),
        )
        kernel32.GetProcessTimes.restype = wintypes.BOOL
        handle = kernel32.OpenProcess(
            0x0001 | 0x1000, False, pid
        )  # TERMINATE | QUERY_LIMITED_INFORMATION
        if not handle:
            return False
        try:
            if _windows_creation_time_from_handle(kernel32, handle) != record["creation_time"]:
                return False
            return bool(kernel32.TerminateProcess(handle, 1))
        finally:
            kernel32.CloseHandle(handle)
    if not process_matches_record(record):
        return False
    try:
        # Only signal the dedicated group created by launch_server. A moved
        # process or a reused PID must not widen the termination target.
        if os.getpgid(pid) != pid:
            return False
        os.killpg(pid, getattr(signal, "SIGKILL", 9))
    except OSError:
        return False
    return True


def _windows_creation_time_from_handle(kernel32, handle) -> Optional[int]:
    import ctypes
    from ctypes import wintypes

    creation = wintypes.FILETIME()
    exit_time = wintypes.FILETIME()
    kernel_time = wintypes.FILETIME()
    user_time = wintypes.FILETIME()
    if not kernel32.GetProcessTimes(
        handle,
        ctypes.byref(creation),
        ctypes.byref(exit_time),
        ctypes.byref(kernel_time),
        ctypes.byref(user_time),
    ):
        return None
    return (creation.dwHighDateTime << 32) | creation.dwLowDateTime


def is_healthy(host: str = DEFAULT_HOST, port: int = DEFAULT_PORT,
               timeout: float = 2.0) -> bool:
    """True if the Streamlit health endpoint responds on host:port."""
    url = f"http://{host}:{port}/_stcore/health"
    try:
        with urllib.request.urlopen(url, timeout=timeout) as resp:  # noqa: S310
            return resp.status == 200
    except Exception:  # noqa: BLE001 - any failure just means "not healthy"
        return False


def is_port_open(host: str = DEFAULT_HOST, port: int = DEFAULT_PORT,
                 timeout: float = 1.0) -> bool:
    """True if something is already listening on host:port."""
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.settimeout(timeout)
        return sock.connect_ex((host, port)) == 0


def is_our_server_running(root: Path, host: str = DEFAULT_HOST,
                          port: int = DEFAULT_PORT) -> Optional[int]:
    """Return a verified server PID if alive and healthy.

    A dead process is cleared. A live but unverified process remains recorded
    and is never treated as launcher-owned.
    """
    record = read_server_record(root)
    if record is None:
        return None
    pid = int(record["pid"])
    if not is_pid_alive(pid):
        clear_server_pid(root)
        return None
    if not process_matches_record(record):
        return None
    if not is_healthy(host, port):
        return None
    return pid



# ---------------------------------------------------------------------------
# Launch / stop
# ---------------------------------------------------------------------------


def launch_server(root: Path, host: str = DEFAULT_HOST, port: int = DEFAULT_PORT):
    """Start the Streamlit server as a detached background process.

    The server log is redirected to ``.app_data/server.log`` so startup errors
    are captured for troubleshooting. Returns an object exposing ``pid``.
    """
    python = venv_python(root)
    launch_id = uuid.uuid4().hex
    status_path = shutdown_status_path(root, launch_id)
    try:
        status_path.unlink()
    except FileNotFoundError:
        pass
    except OSError as exc:
        raise RuntimeError(
            f"Cannot clear launch status marker {status_path}: {exc}"
        ) from exc
    log = server_log_path(root)
    log.parent.mkdir(parents=True, exist_ok=True)
    handle = log.open("w", encoding="utf-8")
    creationflags = 0
    launch_options = {}
    if os.name == "nt":
        creationflags = subprocess.CREATE_NEW_PROCESS_GROUP  # type: ignore[attr-defined]
    else:
        # Isolate this server in a group that can be identity-checked before
        # the forced-shutdown fallback signals its descendants.
        launch_options["start_new_session"] = True
    try:
        proc = subprocess.Popen(  # noqa: S603 - fixed argv, no shell
            [
                str(python), str(root / "scripts" / "streamlit_entry.py"),
                "--lta-launch-id", launch_id,
                "run", "app.py",
                "--server.address", host,
                "--server.port", str(port),
                "--server.headless", "true",
                "--browser.gatherUsageStats", "false",
            ],
            cwd=str(root),
            stdout=handle,
            stderr=subprocess.STDOUT,
            stdin=subprocess.DEVNULL,
            creationflags=creationflags,
            **launch_options,
        )
    finally:
        handle.close()
    identity = get_process_identity(proc.pid)
    if identity is None:
        raise RuntimeError(
            f"Server process {proc.pid} started, but its identity could not be "
            "verified; it was left running and will not be managed."
        )
    record = {
        "pid": proc.pid,
        "launch_id": launch_id,
        **identity,
    }
    if (
        os.path.normcase(os.path.abspath(identity["executable"]))
        != os.path.normcase(os.path.abspath(python))
        or f"--lta-launch-id {launch_id}" not in identity["command_line"]
    ):
        raise RuntimeError(
            f"Server process {proc.pid} started, but its command identity did "
            "not match this launch; it was left running unmanaged."
        )
    write_server_record(root, record)
    return SimpleNamespace(pid=proc.pid, process=proc, launch_id=launch_id,
                           identity=record)


def wait_for_health(host: str = DEFAULT_HOST, port: int = DEFAULT_PORT,
                    timeout_seconds: float = DEFAULT_TIMEOUT_SECONDS,
                    poll_interval: float = 1.0):
    """Poll until the server is healthy or the bounded timeout expires.

    Returns True on success. Returns None when the timeout expires (the
    documented contract: callers treat a falsy result as "did not start").
    """
    deadline = time.monotonic() + timeout_seconds
    while time.monotonic() < deadline:
        if is_healthy(host, port):
            return True
        time.sleep(poll_interval)


def ensure_running(root: Path, host: str = DEFAULT_HOST, port: int = DEFAULT_PORT,
                   open_browser: bool = True,
                   browser_opener: Optional[Callable[[str], None]] = None
                   ) -> RunReport:
    """Ensure the app is running, reusing a healthy server when possible."""
    report = RunReport(url=f"http://{host}:{port}")

    # 1. Reuse an already-healthy server (ours or someone else's).
    our_pid = is_our_server_running(root, host, port)
    if our_pid is not None:
        report.reused = True
        report.pid = our_pid
        record = read_server_record(root)
        report.launch_id = record["launch_id"] if record else None
        _maybe_open_browser(report, open_browser, browser_opener)
        return report

    if pid_file(root).exists():
        record = read_server_record(root)
        if record is None:
            report.errors.append(
                "A server PID record exists but has no verifiable launch "
                "identity. It will not be signaled or replaced."
            )
            return report
        recorded_pid = int(record["pid"])
        if is_pid_alive(recorded_pid):
            if not process_matches_record(record):
                report.errors.append(
                    f"PID {recorded_pid} no longer matches the recorded "
                    "launch identity. It will not be signaled or replaced."
                )
            else:
                report.errors.append(
                    f"Recorded server {recorded_pid} is alive but unhealthy; "
                    "it will not be replaced automatically."
                )
            return report
        clear_server_pid(root)

    if is_healthy(host, port):
        report.reused = True
        _maybe_open_browser(report, open_browser, browser_opener)
        return report

    # 2. Refuse to start if the port is occupied by something unhealthy.
    if is_port_open(host, port):
        report.errors.append(
            f"Port {port} is occupied but the server is not healthy. "
            "Stop whatever is using it, then try again."
        )
        return report

    # 3. Pre-flight checks before launching.
    py = check_python(root)
    if not py.ok:
        report.errors.append(py.message)
        return report
    deps = check_dependencies(venv_python(root))
    if not deps.ok:
        report.errors.append(deps.message)
        return report

    # 4. Launch and wait for health.
    try:
        proc = launch_server(root, host, port)
    except (OSError, RuntimeError) as exc:
        report.errors.append(str(exc))
        return report
    report.pid = proc.pid
    report.launch_id = proc.launch_id
    if not wait_for_health(host, port):
        report.errors.append(
            "The server did not become healthy in time. "
            f"See {server_log_path(root)} for details."
        )
        return report

    report.started = True
    _maybe_open_browser(report, open_browser, browser_opener)
    return report


def stop_server(root: Path, host: str = DEFAULT_HOST,
                port: int = DEFAULT_PORT,
                graceful_timeout: float = GRACEFUL_STOP_TIMEOUT_SECONDS
                ) -> CheckResult:
    """Stop only the server this launcher started.

    Never touches a healthy server it did not start, and never kills
    unrelated processes.
    """
    if not pid_file(root).exists():
        if is_healthy(host, port):
            return CheckResult(
                False,
                "A server is running but this launcher did not start it, "
                "so it will not be stopped.",
            )
        return CheckResult(True, "There is nothing to stop; no server is running.")

    record = read_server_record(root)
    if record is None:
        return CheckResult(
            False,
            "The recorded server has no verifiable launch identity. "
            "No process was signaled or terminated.",
        )
    pid = int(record["pid"])
    if not is_pid_alive(pid):
        clear_server_pid(root)
        status = _consume_shutdown_status(
            root, record["launch_id"], pid
        )
        if status == "completed":
            return CheckResult(True, f"Server {pid} completed graceful shutdown.")
        if status == "incomplete":
            return CheckResult(
                False,
                f"Server {pid} exited after reporting incomplete shutdown.",
            )
        return CheckResult(True, "Recorded server is already stopped.")

    if not process_matches_record(record):
        return CheckResult(
            False,
            f"PID {pid} does not match the recorded launch identity; it may "
            "have been reused. No process was signaled or terminated.",
        )

    graceful_signal = (
        signal.CTRL_BREAK_EVENT if os.name == "nt" else signal.SIGTERM
    )
    try:
        os.kill(pid, graceful_signal)
    except OSError as exc:
        return CheckResult(
            False,
            f"Could not request graceful shutdown for server {pid}: {exc}. "
            "The server was not forcefully terminated.",
        )

    if _wait_for_process_exit(record, graceful_timeout):
        clear_server_pid(root)
        status = _consume_shutdown_status(
            root, record["launch_id"], pid
        )
        if status == "completed":
            return CheckResult(True, f"Graceful shutdown completed for server {pid}.")
        if status == "incomplete":
            return CheckResult(
                False,
                f"Server {pid} exited, but the application reported incomplete "
                "shutdown.",
            )
        return CheckResult(
            False,
            f"Server {pid} exited after the graceful request, but shutdown "
            "completion could not be confirmed.",
        )

    if not process_matches_record(record):
        return CheckResult(
            False,
            f"PID {pid} changed identity during graceful shutdown; refusing "
            "force termination.",
        )
    if not _force_terminate(record):
        return CheckResult(
            False,
            f"Could not safely force-terminate verified server {pid}. "
            "The process was not targeted.",
        )
    if not _wait_for_process_exit(record, FORCED_STOP_TIMEOUT_SECONDS):
        return CheckResult(
            False,
            f"Graceful shutdown timed out and force termination did not stop "
            f"server {pid}.",
        )

    clear_server_pid(root)
    status = _consume_shutdown_status(root, record["launch_id"], pid)
    detail = (
        "The application had reported incomplete shutdown. "
        if status == "incomplete"
        else ""
    )
    return CheckResult(
        True,
        f"Graceful shutdown deadline expired; forcefully terminated server "
        f"{pid}. {detail}Forced termination may interrupt unfinished work.",
    )


def _wait_for_process_exit(record: dict, timeout: float,
                           poll_interval: float = 0.1) -> bool:
    deadline = time.monotonic() + max(0.0, timeout)
    pid = int(record["pid"])
    while is_pid_alive(pid):
        identity = get_process_identity(pid)
        if identity is not None and not process_matches_record(record):
            return True
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return False
        time.sleep(min(poll_interval, remaining))
    return True


def _force_terminate(record: dict) -> bool:
    """Force-stop only the verified process object after the grace period."""
    return _terminate_verified_process(record)


def _consume_shutdown_status(
    root: Path, launch_id: str, pid: int
) -> Optional[str]:
    path = shutdown_status_path(root, launch_id)
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    try:
        path.unlink()
    except OSError:
        return None
    if (
        not isinstance(data, dict)
        or data.get("launch_id") != launch_id
        or data.get("process_id") != pid
    ):
        return None
    if data.get("completed") is True:
        return "completed"
    if data.get("completed") is False:
        return "incomplete"
    return None


# ---------------------------------------------------------------------------
# Console entry points
# ---------------------------------------------------------------------------


def main_start() -> int:
    root = project_root(Path(__file__))
    report = ensure_running(root, open_browser=True)
    print(report.url)
    for err in report.errors:
        print(f"  ! {err}", file=sys.stderr)
    return 0 if (report.started or report.reused) else 1


def main_stop() -> int:
    root = project_root(Path(__file__))
    result = stop_server(root)
    print(result.message)
    return 0 if result.ok else 1


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main_start())



def _maybe_open_browser(report: RunReport, open_browser: bool,
                        browser_opener: Optional[Callable[[str], None]]) -> None:
    """Open the browser only after the server is confirmed healthy."""
    if not open_browser:
        return
    opener = browser_opener or _default_browser_opener
    try:
        opener(report.url)
    except Exception as exc:  # noqa: BLE001 - browser failure is advisory
        report.errors.append(f"Could not open the browser automatically: {exc}")


def _default_browser_opener(url: str) -> None:
    import webbrowser

    webbrowser.open(url)
