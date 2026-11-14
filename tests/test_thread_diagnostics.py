"""Tests for the opt-in local thread-stack diagnostic."""

from __future__ import annotations

import threading
import time
from pathlib import Path

import automation.thread_diagnostics as diagnostics
from automation.thread_diagnostics import (
    _capture_if_triggered,
    _stop_thread_stack_diagnostics,
    capture_thread_stacks,
    start_thread_stack_diagnostics,
)


def _wait_for_dump_count(output_path: Path, expected: int) -> None:
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline:
        count = (
            output_path.read_text(encoding="utf-8").count("=== Thread stack dump")
            if output_path.exists()
            else 0
        )
        if count >= expected:
            return
        time.sleep(0.02)
    raise AssertionError(f"expected {expected} stack dump(s) at {output_path}")


def _watcher_count() -> int:
    return sum(
        thread.name == "lta-thread-diagnostics" and thread.is_alive()
        for thread in threading.enumerate()
    )


def test_thread_stack_capture_includes_named_worker_and_stack(tmp_path: Path):
    entered_wait = threading.Event()
    release_wait = threading.Event()

    def blocked_worker():
        entered_wait.set()
        release_wait.wait()

    worker = threading.Thread(target=blocked_worker, name="lta-runner")
    worker.start()
    try:
        assert entered_wait.wait(timeout=5)
        output_path = tmp_path / "thread-dumps.log"
        capture_thread_stacks(output_path)

        output = output_path.read_text(encoding="utf-8")
        assert "thread name='lta-runner'" in output
        assert "blocked_worker" in output
        assert "release_wait.wait()" in output
    finally:
        release_wait.set()
        worker.join(timeout=5)
    assert not worker.is_alive()


def test_local_trigger_is_consumed_and_captures_stacks(tmp_path: Path):
    trigger_path = tmp_path / "thread-dump.trigger"
    output_path = tmp_path / "thread-dumps.log"
    trigger_path.touch()

    assert _capture_if_triggered(trigger_path, output_path)
    assert not trigger_path.exists()
    assert "Thread stack dump" in output_path.read_text(encoding="utf-8")
    assert not _capture_if_triggered(trigger_path, output_path)


def test_thread_stack_diagnostics_are_disabled_by_default(tmp_path: Path, monkeypatch):
    monkeypatch.delenv("LTA_THREAD_STACK_DIAGNOSTICS", raising=False)

    assert not start_thread_stack_diagnostics(tmp_path)
    assert not (tmp_path / "diagnostics").exists()
    assert _watcher_count() == 0


def test_enabled_startup_is_idempotent_and_trigger_dumps_once(
    tmp_path: Path, monkeypatch
):
    monkeypatch.setenv("LTA_THREAD_STACK_DIAGNOSTICS", "1")
    monkeypatch.setattr(diagnostics, "_monitor_thread", None)
    monkeypatch.setattr(diagnostics, "_monitor_stop_event", None)
    diagnostics_dir = tmp_path / "diagnostics"
    trigger_path = diagnostics_dir / "thread-dump.trigger"
    output_path = diagnostics_dir / "thread-dumps.log"

    try:
        assert start_thread_stack_diagnostics(tmp_path)
        first_watcher = diagnostics._monitor_thread
        assert first_watcher is not None
        for _ in range(4):
            assert start_thread_stack_diagnostics(tmp_path)
        assert diagnostics._monitor_thread is first_watcher
        assert _watcher_count() == 1

        trigger_path.touch()
        _wait_for_dump_count(output_path, 1)
        assert not trigger_path.exists()
        assert "thread name='lta-thread-diagnostics'" in output_path.read_text(
            encoding="utf-8"
        )

        for _ in range(4):
            assert start_thread_stack_diagnostics(tmp_path)
        time.sleep(diagnostics._POLL_INTERVAL_SECONDS * 3)
        assert output_path.read_text(encoding="utf-8").count(
            "=== Thread stack dump"
        ) == 1
        assert not trigger_path.exists()
        assert _watcher_count() == 1
    finally:
        _stop_thread_stack_diagnostics()

    assert _watcher_count() == 0
