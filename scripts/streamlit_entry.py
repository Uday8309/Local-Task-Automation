"""Run Streamlit with coordinated in-process shutdown on process signals."""

from __future__ import annotations

import os
import signal
import sys
from pathlib import Path
from typing import Callable, Optional

PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from automation.lifecycle import (  # noqa: E402
    ShutdownResult,
    create_current_process_tree_guard,
    shutdown_application,
    write_shutdown_status,
)

SHUTDOWN_TIMEOUT_SECONDS = 40.0


class ShutdownRequested(Exception):
    """Raised by the main-thread signal handler to unwind Streamlit."""


def _write_status(result: ShutdownResult, launch_id: Optional[str]) -> None:
    if not launch_id:
        return
    try:
        write_shutdown_status(
            PROJECT_ROOT, os.getpid(), launch_id, result
        )
    except OSError as exc:
        print(f"Could not persist shutdown result: {exc}", file=sys.stderr)


def _extract_launch_id(argv: list[str]) -> Optional[str]:
    remaining = [argv[0]]
    launch_id = None
    index = 1
    while index < len(argv):
        if argv[index] == "--lta-launch-id" and index + 1 < len(argv):
            launch_id = argv[index + 1]
            index += 2
        else:
            remaining.append(argv[index])
            index += 1
    sys.argv[:] = remaining
    return launch_id


def run(
    streamlit_main: Optional[Callable[..., object]] = None,
    shutdown: Callable[..., ShutdownResult] = shutdown_application,
    launch_id: Optional[str] = None,
) -> int:
    """Run Streamlit and drain app threads before returning from its process."""
    # Establish descendant containment before Streamlit can start app work.
    # The Job Object is Windows-only; setup failures are intentionally fatal
    # rather than allowing an uncontained browser process tree.
    process_tree_guard = create_current_process_tree_guard()
    if os.name == "nt" and process_tree_guard is None:
        raise RuntimeError("Windows process-tree containment is unavailable.")
    if streamlit_main is None:
        from streamlit.web.cli import main as streamlit_main

    if launch_id is None:
        launch_id = _extract_launch_id(sys.argv)
    signals = (
        signal.SIGINT,
        signal.SIGTERM,
        getattr(signal, "SIGBREAK", None),
    )
    previous_handlers = {}
    active_signals = tuple(signum for signum in signals if signum is not None)
    previous_handlers = {
        signum: signal.getsignal(signum) for signum in active_signals
    }
    shutdown_started = False

    def handle_shutdown_signal(_signum, _frame) -> None:
        nonlocal shutdown_started
        if shutdown_started:
            return
        shutdown_started = True
        for active_signal in active_signals:
            signal.signal(active_signal, signal.SIG_IGN)
        raise ShutdownRequested()

    for signum in active_signals:
        signal.signal(signum, handle_shutdown_signal)

    exit_code = 0
    result = ShutdownResult(scheduler_stopped=False, runner_stopped=False)
    try:
        streamlit_main(prog_name="streamlit")
    except ShutdownRequested:
        pass
    except KeyboardInterrupt:
        pass
    except SystemExit as exc:
        exit_code = exc.code if isinstance(exc.code, int) else (
            0 if exc.code is None else 1
        )
    except Exception as exc:
        print(f"Streamlit exited with an error: {exc}", file=sys.stderr)
        exit_code = 1
    shutdown_started = True
    for signum in active_signals:
        signal.signal(signum, signal.SIG_IGN)
    try:
        result = shutdown(timeout=SHUTDOWN_TIMEOUT_SECONDS)
    except Exception as exc:
        result = ShutdownResult(
            scheduler_stopped=False,
            runner_stopped=False,
            errors=(f"Shutdown coordination failed: {exc}",),
        )
    _write_status(result, launch_id)
    if not result.completed:
        print(result.message, file=sys.stderr, flush=True)
        exit_code = exit_code or 2
    for signum, handler in previous_handlers.items():
        signal.signal(signum, handler)
    print(result.message, flush=True)
    if process_tree_guard is not None:
        process_tree_guard.close()
    return exit_code


if __name__ == "__main__":  # pragma: no cover - process entry point
    raise SystemExit(run())
