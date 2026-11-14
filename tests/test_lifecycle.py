from __future__ import annotations

import pytest

from automation.runner import RunnerService
from automation.scheduler import SchedulerService
from automation.settings_store import Settings
from automation import lifecycle


def test_coordinated_shutdown_uses_one_deadline_for_both_services():
    calls = []

    class Clock:
        now = 100.0

        def __call__(self):
            return self.now

    clock = Clock()

    class Component:
        def __init__(self, name, stopped, request_delay=0.0, wait_delay=0.0):
            self.name = name
            self.stopped = stopped
            self.request_delay = request_delay
            self.wait_delay = wait_delay

        def request_shutdown(self, timeout=None):
            calls.append((self.name, "request", timeout))
            clock.now += self.request_delay
            return True

        def wait_stopped(self, timeout=None):
            calls.append((self.name, "wait", timeout))
            clock.now += self.wait_delay
            return self.stopped

        def is_running(self):
            return not self.stopped

    scheduler = Component("scheduler", True, request_delay=0.2, wait_delay=0.1)
    runner = Component("runner", True, request_delay=0.3, wait_delay=0.2)
    result = lifecycle.shutdown_application(
        timeout=1.0,
        runner_service=runner,
        scheduler_service=scheduler,
        clock=clock,
    )

    assert [(name, kind) for name, kind, _ in calls] == [
        ("scheduler", "request"),
        ("runner", "request"),
        ("runner", "wait"),
        ("scheduler", "wait"),
    ]
    assert [budget for _, _, budget in calls] == pytest.approx(
        [1.0, 0.8, 0.5, 0.3]
    )
    assert result.runner_stopped
    assert result.scheduler_stopped
    assert result.completed


def test_shutdown_lock_timeout_is_incomplete_even_if_thread_is_idle():
    class Component:
        def __init__(self, accepted):
            self.accepted = accepted

        def request_shutdown(self, timeout=None):
            return self.accepted

        def wait_stopped(self, timeout=None):
            return True

        def is_running(self):
            return False

    result = lifecycle.shutdown_application(
        timeout=1,
        scheduler_service=Component(False),
        runner_service=Component(True),
    )
    assert not result.completed
    assert not result.scheduler_stopped
    assert result.runner_stopped
    assert "scheduler shutdown request did not complete" in result.message


def test_shutdown_never_reports_success_while_a_managed_thread_is_alive():
    class Component:
        def request_shutdown(self, timeout=None):
            return True

        def wait_stopped(self, timeout=None):
            return True

        def is_running(self):
            return True

    component = Component()
    result = lifecycle.shutdown_application(
        timeout=1,
        runner_service=component,
        scheduler_service=component,
    )
    assert not result.completed
    assert not result.runner_stopped
    assert not result.scheduler_stopped


def test_shutdown_expiration_during_request_reports_incomplete():
    class Clock:
        now = 0.0

        def __call__(self):
            return self.now

    clock = Clock()

    class Component:
        def __init__(self, delay):
            self.delay = delay

        def request_shutdown(self, timeout=None):
            clock.now += self.delay
            return True

        def wait_stopped(self, timeout=None):
            assert timeout == 0
            return True

        def is_running(self):
            return False

    result = lifecycle.shutdown_application(
        timeout=1,
        scheduler_service=Component(0.7),
        runner_service=Component(0.7),
        clock=clock,
    )
    assert not result.completed
    assert not result.scheduler_stopped
    assert not result.runner_stopped
    assert "exceeded the deadline" in result.message


def test_process_tree_guard_closes_once_and_only_releases_owned_job_members():
    class FakeKernel:
        def __init__(self):
            self.calls = []
            self.owned_members = {"streamlit", "chromium"}
            self.unrelated_members = {"other-user-process"}

        def CloseHandle(self, handle):
            self.calls.append(handle)
            self.owned_members.clear()
            return 1

    kernel = FakeKernel()
    guard = lifecycle.ProcessTreeGuard("owned-job", kernel)

    assert guard.close()
    assert guard.close()
    assert kernel.calls == ["owned-job"]
    assert kernel.owned_members == set()
    assert kernel.unrelated_members == {"other-user-process"}


def test_real_service_lock_waits_consume_zero_budget(db):
    runner = RunnerService()
    scheduler = SchedulerService(db, Settings(), runner=object())
    runner._start_lock.acquire()
    scheduler._lifecycle_lock.acquire()
    try:
        result = lifecycle.shutdown_application(
            timeout=0,
            runner_service=runner,
            scheduler_service=scheduler,
        )
    finally:
        runner._start_lock.release()
        scheduler._lifecycle_lock.release()

    assert not result.completed
    assert not result.runner_stopped
    assert not result.scheduler_stopped
    assert "shutdown request did not complete" in result.message
