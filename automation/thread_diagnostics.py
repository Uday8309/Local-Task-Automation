"""Opt-in local capture of Python thread stacks for diagnostics."""

from __future__ import annotations

import logging
import os
import sys
import threading
import time
import traceback
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional

_ENABLE_ENV = "LTA_THREAD_STACK_DIAGNOSTICS"
_POLL_INTERVAL_SECONDS = 0.5
_monitor_lock = threading.Lock()
_monitor_thread: Optional[threading.Thread] = None
_monitor_stop_event: Optional[threading.Event] = None


def capture_thread_stacks(output_path: Path) -> None:
    """Append one named-thread stack snapshot to a local file."""
    frames = sys._current_frames()
    output_path.parent.mkdir(parents=True, exist_ok=True)
    with output_path.open("a", encoding="utf-8") as output:
        output.write(
            f"\n=== Thread stack dump "
            f"{datetime.now(timezone.utc).isoformat()} "
            f"pid={os.getpid()} ===\n"
        )
        known_ids: set[int] = set()
        for thread in threading.enumerate():
            thread_id = thread.ident
            output.write(
                f"\n--- thread name={thread.name!r} "
                f"ident={thread_id} native_id={thread.native_id} "
                f"daemon={thread.daemon} alive={thread.is_alive()} ---\n"
            )
            frame = frames.get(thread_id) if thread_id is not None else None
            if frame is None:
                output.write("No Python frame was available for this thread.\n")
                continue
            known_ids.add(thread_id)
            traceback.print_stack(frame, file=output)

        for thread_id, frame in frames.items():
            if thread_id not in known_ids:
                output.write(f"\n--- thread ident={thread_id} (unmapped) ---\n")
                traceback.print_stack(frame, file=output)


def _watch_trigger(
    trigger_path: Path,
    output_path: Path,
    stop_event: threading.Event,
) -> None:
    while not stop_event.is_set():
        _capture_if_triggered(trigger_path, output_path)
        stop_event.wait(_POLL_INTERVAL_SECONDS)


def _capture_if_triggered(trigger_path: Path, output_path: Path) -> bool:
    try:
        trigger_path.unlink()
    except FileNotFoundError:
        return False
    except OSError:
        logging.exception("Could not consume diagnostic trigger %s", trigger_path)
        return False

    try:
        capture_thread_stacks(output_path)
    except OSError:
        logging.exception("Could not write Python thread stacks to %s", output_path)
        return False
    return True


def start_thread_stack_diagnostics(data_dir: Path) -> bool:
    """Start the local trigger watcher only when explicitly enabled."""
    global _monitor_thread, _monitor_stop_event

    flag = os.environ.get(_ENABLE_ENV)
    if flag != "1":
        print(
            f"thread diagnostics disabled: {_ENABLE_ENV}={flag!r} (want '1')",
            flush=True,
        )
        return False

    diagnostics_dir = data_dir / "diagnostics"
    trigger_path = diagnostics_dir / "thread-dump.trigger"
    output_path = diagnostics_dir / "thread-dumps.log"
    print(
        f"thread diagnostics enabled: data_dir={data_dir} diagnostics_dir={diagnostics_dir}",
        flush=True,
    )
    diagnostics_dir.mkdir(parents=True, exist_ok=True)

    with _monitor_lock:
        if _monitor_thread is not None and _monitor_thread.is_alive():
            print("thread diagnostics watcher already running", flush=True)
            return True
        _monitor_stop_event = threading.Event()
        _monitor_thread = threading.Thread(
            target=_watch_trigger,
            args=(trigger_path, output_path, _monitor_stop_event),
            name="lta-thread-diagnostics",
            daemon=True,
        )
        _monitor_thread.start()
    print(
        f"thread diagnostics watcher started={_monitor_thread is not None and _monitor_thread.is_alive()}",
        flush=True,
    )
    return True


def _stop_thread_stack_diagnostics() -> None:
    """Stop and join the local watcher; intended for controlled teardown."""
    global _monitor_thread, _monitor_stop_event

    with _monitor_lock:
        thread = _monitor_thread
        stop_event = _monitor_stop_event
        if stop_event is not None:
            stop_event.set()
    if thread is not None and thread is not threading.current_thread():
        thread.join(timeout=max(1.0, _POLL_INTERVAL_SECONDS * 2))
    with _monitor_lock:
        if _monitor_thread is thread:
            _monitor_thread = None
            _monitor_stop_event = None
