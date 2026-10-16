"""One-click Windows launcher for Local Task Automation Studio.

Responsibilities:

* Verify the project virtualenv Python exists and runs.
* Verify required packages and the Playwright Chromium browser are installed.
* Reuse an already-healthy server instead of starting a duplicate.
* Start the Streamlit server bound to localhost, record its PID.
* Open the browser only after the server reports healthy.
* Stop only the server this launcher started (never unrelated processes).

The server is always launched with the project's ``.streamlit/config.toml``
(localhost bind, telemetry off). Process management is delegated to small
helpers below, which the test suite mocks; no real server is started in tests.
"""

from __future__ import annotations

import os
import socket
import subprocess
import sys
import time
import urllib.request
from dataclasses import dataclass, field
from pathlib import Path
from types import SimpleNamespace
from typing import Callable, List, Optional

DEFAULT_HOST = "127.0.0.1"
DEFAULT_PORT = 8501
DEFAULT_TIMEOUT_SECONDS = 60.0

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
        text = pid_file(root).read_text(encoding="utf-8").strip()
    except OSError:
        return None
    try:
        return int(text)
    except ValueError:
        return None


def write_server_pid(root: Path, pid: int) -> None:
    """Persist the server PID so a later stop targets exactly this process."""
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
    """Return our recorded PID if it is alive AND healthy; else clean up.

    A stale PID (process gone) is cleared and reported as "not ours". A
    recorded PID that is alive but not serving healthy traffic keeps its
    record (so stop_server can still target it) but reports "not running".
    """
    pid = read_server_pid(root)
    if pid is None:
        return None
    if not is_pid_alive(pid):
        clear_server_pid(root)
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
    log = server_log_path(root)
    log.parent.mkdir(parents=True, exist_ok=True)
    handle = log.open("w", encoding="utf-8")
    creationflags = 0
    if os.name == "nt":
        creationflags = subprocess.CREATE_NEW_PROCESS_GROUP  # type: ignore[attr-defined]
    proc = subprocess.Popen(  # noqa: S603 - fixed argv, no shell
        [
            str(python), "-m", "streamlit", "run", "app.py",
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
    )
    return SimpleNamespace(pid=proc.pid, process=proc)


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
        _maybe_open_browser(report, open_browser, browser_opener)
        return report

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
    proc = launch_server(root, host, port)
    report.pid = proc.pid
    write_server_pid(root, proc.pid)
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
                port: int = DEFAULT_PORT) -> CheckResult:
    """Stop only the server this launcher started.

    Never touches a healthy server it did not start, and never kills
    unrelated processes.
    """
    pid = read_server_pid(root)
    if pid is None:
        if is_healthy(host, port):
            return CheckResult(
                False,
                "A server is running but this launcher did not start it, "
                "so it will not be stopped.",
            )
        return CheckResult(True, "There is nothing to stop; no server is running.")

    if not is_pid_alive(pid):
        clear_server_pid(root)
        return CheckResult(True, "Recorded server is already stopped.")

    if os.name == "nt":
        subprocess.run(  # noqa: S603 - fixed argv, no shell
            ["taskkill", "/PID", str(pid), "/T", "/F"],
            capture_output=True,
            text=True,
        )
    else:  # pragma: no cover - Windows-focused launcher
        import signal

        os.kill(pid, signal.SIGTERM)

    for _ in range(30):
        if not is_pid_alive(pid):
            break
        time.sleep(0.2)

    clear_server_pid(root)
    return CheckResult(True, f"Stopped server (PID {pid}).")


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

