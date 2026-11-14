"""Coordinated shutdown for the in-process runner and scheduler."""

from __future__ import annotations

import ctypes
import logging
import os
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Optional, Tuple


class ProcessTreeGuard:
    """Own a Windows Job Object whose children die when its handle closes."""

    def __init__(self, handle, kernel32) -> None:
        self._handle = handle
        self._kernel32 = kernel32
        self._lock = threading.Lock()

    def close(self) -> bool:
        """Close once; Windows then terminates any remaining job processes."""
        with self._lock:
            handle = self._handle
            if handle is None:
                return True
            self._handle = None
        if not self._kernel32.CloseHandle(handle):
            logging.getLogger(__name__).error(
                "Could not close the application process Job Object handle "
                "(winerror=%s).",
                ctypes.get_last_error(),
            )
            return False
        return True


def create_current_process_tree_guard() -> Optional[ProcessTreeGuard]:
    """Contain this Windows process and its descendants in a kill-on-close job.

    The supported launcher starts ``streamlit_entry`` before any browser
    process exists. The app process retains the sole Job Object handle, so a
    forced app termination closes it and Windows reaps only its job members.
    POSIX process-tree containment is provided by the launcher's session.
    """
    if os.name != "nt":
        return None

    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    from ctypes import wintypes

    class _JobBasicLimitInformation(ctypes.Structure):
        _fields_ = [
            ("PerProcessUserTimeLimit", ctypes.c_longlong),
            ("PerJobUserTimeLimit", ctypes.c_longlong),
            ("LimitFlags", wintypes.DWORD),
            ("MinimumWorkingSetSize", ctypes.c_size_t),
            ("MaximumWorkingSetSize", ctypes.c_size_t),
            ("ActiveProcessLimit", wintypes.DWORD),
            ("Affinity", ctypes.c_size_t),
            ("PriorityClass", wintypes.DWORD),
            ("SchedulingClass", wintypes.DWORD),
        ]

    class _IoCounters(ctypes.Structure):
        _fields_ = [(name, ctypes.c_ulonglong) for name in (
            "ReadOperationCount", "WriteOperationCount", "OtherOperationCount",
            "ReadTransferCount", "WriteTransferCount", "OtherTransferCount",
        )]

    class _JobExtendedLimitInformation(ctypes.Structure):
        _fields_ = [
            ("BasicLimitInformation", _JobBasicLimitInformation),
            ("IoInfo", _IoCounters),
            ("ProcessMemoryLimit", ctypes.c_size_t),
            ("JobMemoryLimit", ctypes.c_size_t),
            ("PeakProcessMemoryUsed", ctypes.c_size_t),
            ("PeakJobMemoryUsed", ctypes.c_size_t),
        ]

    kernel32.CreateJobObjectW.argtypes = (ctypes.c_void_p, wintypes.LPCWSTR)
    kernel32.CreateJobObjectW.restype = wintypes.HANDLE
    kernel32.SetInformationJobObject.argtypes = (
        wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p, wintypes.DWORD
    )
    kernel32.SetInformationJobObject.restype = wintypes.BOOL
    kernel32.AssignProcessToJobObject.argtypes = (
        wintypes.HANDLE, wintypes.HANDLE
    )
    kernel32.AssignProcessToJobObject.restype = wintypes.BOOL
    kernel32.GetCurrentProcess.restype = wintypes.HANDLE
    kernel32.CloseHandle.argtypes = (wintypes.HANDLE,)
    kernel32.CloseHandle.restype = wintypes.BOOL

    handle = kernel32.CreateJobObjectW(None, None)
    if not handle:
        raise OSError(ctypes.get_last_error(), "CreateJobObjectW failed")
    try:
        limits = _JobExtendedLimitInformation()
        limits.BasicLimitInformation.LimitFlags = 0x00002000  # KILL_ON_JOB_CLOSE
        configured = kernel32.SetInformationJobObject(
            handle, 9, ctypes.byref(limits), ctypes.sizeof(limits)
        )
        if not configured:
            raise OSError(
                ctypes.get_last_error(), "SetInformationJobObject failed"
            )
        assigned = kernel32.AssignProcessToJobObject(
            handle, kernel32.GetCurrentProcess()
        )
        if not assigned:
            raise OSError(
                ctypes.get_last_error(), "AssignProcessToJobObject failed"
            )
    except Exception:
        kernel32.CloseHandle(handle)
        raise
    return ProcessTreeGuard(handle, kernel32)


@dataclass(frozen=True)
class ShutdownResult:
    """Outcome of a bounded application shutdown request."""

    scheduler_stopped: bool
    runner_stopped: bool
    errors: Tuple[str, ...] = ()

    @property
    def completed(self) -> bool:
        return (
            self.scheduler_stopped
            and self.runner_stopped
            and not self.errors
        )

    @property
    def message(self) -> str:
        if self.completed and not self.errors:
            return "Application shutdown completed."
        pending = []
        if not self.scheduler_stopped:
            pending.append("scheduler")
        if not self.runner_stopped:
            pending.append("runner")
        message = (
            "Shutdown incomplete; still running: " + ", ".join(pending) + "."
            if pending
            else "Shutdown incomplete; shutdown requests did not complete."
        )
        if self.errors:
            message += " " + " ".join(self.errors)
        return message


def shutdown_status_path(root: Path, launch_id: str) -> Path:
    """Return the launch-token-bound handshake file."""
    return Path(root) / ".app_data" / f"shutdown-{launch_id}.status"


def write_shutdown_status(
    root: Path, process_id: int, launch_id: str, result: ShutdownResult
) -> None:
    """Persist the app-side outcome for the launcher to report accurately."""
    path = shutdown_status_path(root, launch_id)
    path.parent.mkdir(parents=True, exist_ok=True)
    import json

    path.write_text(json.dumps({
        "process_id": process_id,
        "launch_id": launch_id,
        "completed": result.completed and not result.errors,
        "message": result.message,
    }), encoding="utf-8")


def shutdown_application(
    timeout: float = 30.0,
    runner_service=None,
    scheduler_service=None,
    clock: Optional[Callable[[], float]] = None,
) -> ShutdownResult:
    """Request both shutdowns and wait against one shared deadline."""
    if runner_service is None:
        from .runner import RUNNER_SERVICE

        runner_service = RUNNER_SERVICE
    if scheduler_service is None:
        from .scheduler import SCHEDULES_SERVICE

        scheduler_service = SCHEDULES_SERVICE

    monotonic = clock or time.monotonic
    deadline = monotonic() + max(0.0, timeout)
    errors = []
    requests = []
    for name, service in (
        ("scheduler", scheduler_service),
        ("runner", runner_service),
    ):
        requested = False
        try:
            requested = service.request_shutdown(
                timeout=max(0.0, deadline - monotonic())
            )
        except Exception as exc:
            errors.append(f"{name} shutdown request failed: {exc}")
        within_deadline = monotonic() <= deadline
        if requested is False:
            errors.append(f"{name} shutdown request did not complete.")
        elif not within_deadline:
            errors.append(f"{name} shutdown request exceeded the deadline.")
        requests.append(requested is not False and within_deadline)

    stopped = []
    for name, service, requested in (
        ("runner", runner_service, requests[1]),
        ("scheduler", scheduler_service, requests[0]),
    ):
        try:
            joined = service.wait_stopped(
                timeout=max(0.0, deadline - monotonic())
            )
        except Exception as exc:
            joined = False
            errors.append(f"{name} shutdown wait failed: {exc}")
        within_deadline = monotonic() <= deadline
        if joined and within_deadline:
            try:
                running = service.is_running()
            except Exception as exc:
                running = True
                errors.append(f"{name} state check failed: {exc}")
        else:
            running = True
        stopped.append(bool(requested and joined and within_deadline and not running))
    return ShutdownResult(
        scheduler_stopped=stopped[1],
        runner_stopped=stopped[0],
        errors=tuple(errors),
    )
