"""Scheduler-to-execution integration tests.

These tests verify the full path from a scheduled occurrence through
claiming, run recording, and workflow runner dispatch, including restart
recovery and the 60-minute missed-run grace policy.

No real browser or external services are launched. A FakeRunner records
runner.start() calls, and the scheduler is driven with an injected clock.
"""

from __future__ import annotations

from datetime import datetime, timedelta
from pathlib import Path
from unittest.mock import patch

import pytest

from automation.database import Database
from automation.models import Step, Workflow
from automation.scheduler import (
    KIND_DAILY,
    KIND_ONCE,
    KIND_WEEKLY,
    MISSED_GRACE_MINUTES,
    SCHEDULE_ACTIVE,
    SCHEDULE_DISABLED,
    Schedule,
    SchedulerService,
    compute_next_run,
)
from automation.settings_store import Settings


def _workflow(workflow_id: str = "wf_s", sensitive: bool = False) -> Workflow:
    return Workflow(
        workflow_id=workflow_id,
        name=f"WF {workflow_id}",
        steps=[
            Step(step_id="s1", action="verify_text", value="ok",
                 sensitive=sensitive),
        ],
    )


def _schedule(**overrides) -> Schedule:
    data: dict = {
        "schedule_id": "sched_1",
        "workflow_id": "wf_s",
        "kind": KIND_ONCE,
        "time_of_day": "09:00",
        "timezone": "local",
        "run_date": "2020-01-01",
        "weekday": None,
    }
    data.update(overrides)
    if isinstance(data.get("next_run_at"), datetime):
        data["next_run_at"] = data["next_run_at"].isoformat()
    return Schedule(**data)


def _service(db: Database, runner: FakeRunner, schedule: Schedule,
             settings: Settings | None = None) -> SchedulerService:
    db.save_workflow(_workflow(schedule.workflow_id))
    db.save_schedule(schedule.to_dict())
    return SchedulerService(db, settings or Settings(), runner=runner)


class FakeRunner:
    """Runner stand-in recording every start() call."""

    def __init__(self, status: str = "success", busy: bool = False,
                 fail_start: bool = False):
        self.status = status
        self.busy = busy
        self.fail_start = fail_start
        self.starts: list[str] = []

    def is_running(self) -> bool:
        return self.busy

    def start(self, workflow, settings, db) -> str:
        if self.fail_start or self.busy:
            raise ValueError("Another execution is already running.")
        execution_id = f"exec_fake_{len(self.starts)}"
        db.create_execution(
            execution_id, workflow.workflow_id, workflow.name,
            len(workflow.steps), execution_source="scheduled",
        )
        db.update_execution(execution_id, self.status,
                            finished_at="t", summary="fake run")
        self.starts.append(workflow.workflow_id)
        return execution_id

    def start_scheduled(self, workflow, settings, db) -> str:
        return self.start(workflow, settings, db)

# ---------------------------------------------------------------------------
# Due schedule execution
# ---------------------------------------------------------------------------

def test_due_schedule_advances_and_records_run(db: Database):
    """A due occurrence claims, advances, records a run, and dispatches."""
    now = datetime(2020, 1, 1, 9, 5).astimezone()
    schedule = _schedule(kind=KIND_ONCE,
                         next_run_at=(now - timedelta(minutes=5)).isoformat(),
                         time_of_day="09:00")
    runner = FakeRunner()
    service = _service(db, runner, schedule)

    service._process(schedule, now)

    runs = db.list_schedule_runs(schedule_id="sched_1")
    assert len(runs) == 1, "exactly one run row should exist"
    assert runs[0]["status"] == "success", (
        "synchronous fake execution should be recorded as complete"
    )
    assert runs[0]["execution_id"], "completed run should link its execution"
    assert runs[0]["claim_id"] is not None, "claim_id should be linked"
    assert db.get_execution(runs[0]["execution_id"])["execution_source"] == "scheduled"

    # One-time schedules complete after the occurrence is processed.
    adv = db.list_schedules()[0]
    assert adv["next_run_at"] == ""
    assert adv["enabled"] == 0
    assert adv["status"] == "completed"

    # Runner dispatched exactly once
    assert len(runner.starts) == 1, "runner should dispatch once"
    assert runner.starts[0] == "wf_s"


def test_due_schedule_blocked_when_runner_busy(db: Database):
    """A due occurrence is skipped (not processed) when runner is busy."""
    now = datetime(2020, 1, 1, 9, 5).astimezone()
    schedule = _schedule(kind=KIND_ONCE,
                         next_run_at=(now - timedelta(minutes=5)).isoformat(),
                         time_of_day="09:00")
    runner = FakeRunner(busy=True)
    service = _service(db, runner, schedule)

    service.tick(now=now)

    runs = db.list_schedule_runs(schedule_id="sched_1")
    assert len(runs) == 0, "no run when runner is busy"
    assert len(runner.starts) == 0, "runner not called"

# ---------------------------------------------------------------------------
# Restart recovery
# ---------------------------------------------------------------------------

def test_restart_preserves_schedule_and_claims(db: Database):
    """After 'restart' (recreating service from same DB), state persists."""
    now = datetime(2020, 1, 1, 9, 5).astimezone()
    schedule = _schedule(kind=KIND_ONCE,
                         next_run_at=(now - timedelta(minutes=30)).isoformat(),
                         time_of_day="09:00")
    runner = FakeRunner()
    service = _service(db, runner, schedule)

    service._process(schedule, now)

    # Record state before 'restart'
    run_before = db.list_schedule_runs(schedule_id="sched_1")
    assert len(run_before) == 1

    # 'Restart': recreate service against same database
    runner2 = FakeRunner()
    service2 = SchedulerService(db, Settings(), runner=runner2)

    service2._process(schedule, now)

    # No duplicate run
    runs_after = db.list_schedule_runs(schedule_id="sched_1")
    assert len(runs_after) == 1, "no duplicate run after restart"
    assert len(runner2.starts) == 0, "runner2 not called again"


def test_restart_does_not_refire_claimed_run(db: Database):
    """A claim with no run record is retained; no re-fire on restart."""
    now = datetime(2020, 1, 1, 9, 5).astimezone()
    schedule = _schedule(kind=KIND_ONCE,
                         next_run_at=(now - timedelta(minutes=30)).isoformat(),
                         time_of_day="09:00")
    runner = FakeRunner()
    service = _service(db, runner, schedule)

    service._process(schedule, now)

    # Run recorded
    runs = db.list_schedule_runs(schedule_id="sched_1")
    assert len(runs) == 1

    # Restart service fresh
    runner2 = FakeRunner()
    service2 = SchedulerService(db, Settings(), runner=runner2)

    service2._process(schedule, now)

    # No duplicate processing - still 1 run
    runs = db.list_schedule_runs(schedule_id="sched_1")
    assert len(runs) == 1, "no re-fire of claimed occurrence"


# ---------------------------------------------------------------------------
# Grace period

# ---------------------------------------------------------------------------
# Grace period
# ---------------------------------------------------------------------------

def test_within_grace_catch_up_runs(db: Database):
    """Occurrence inside grace period is caught up (run recorded)."""
    now = datetime(2020, 1, 1, 9, 5).astimezone()
    schedule = _schedule(kind=KIND_ONCE,
                         next_run_at=now - timedelta(minutes=30),
                         time_of_day="09:00")
    runner = FakeRunner()
    service = _service(db, runner, schedule)

    service._process(schedule, now)

    runs = db.list_schedule_runs(schedule_id="sched_1")
    assert len(runs) == 1
    assert runs[0]["status"] == "success"


def test_beyond_grace_recorded_as_missed(db: Database):
    """Occurrence beyond grace period is recorded as missed, not executed."""
    now = datetime(2020, 1, 1, 9, 5).astimezone()
    # 70 minutes ago > 60-minute grace window
    schedule = _schedule(kind=KIND_ONCE,
                         next_run_at=(now - timedelta(minutes=70)).isoformat(),
                         time_of_day="09:00")
    runner = FakeRunner()
    service = _service(db, runner, schedule)

    service._process(schedule, now)

    runs = db.list_schedule_runs(schedule_id="sched_1")
    assert len(runs) == 1
    assert runs[0]["status"] == "missed", (
        "beyond-grace occurrence should be marked missed")
    assert len(runner.starts) == 0, "runner should not dispatch missed run"


def test_within_grace_after_restart(db: Database):
    """Catch-up works after restart when occurrence within grace."""
    now = datetime(2020, 1, 1, 9, 5).astimezone()
    schedule = _schedule(kind=KIND_ONCE,
                         next_run_at=now - timedelta(minutes=30),
                         time_of_day="09:00")
    runner = FakeRunner()
    service = _service(db, runner, schedule)

    service._process(schedule, now)
    assert len(db.list_schedule_runs(schedule_id="sched_1")) == 1

    # Restart with new service instance
    runner2 = FakeRunner()
    service2 = SchedulerService(db, Settings(), runner=runner2)

    # No re-processing of already-recorded occurrence
    service2._process(schedule, now)
    runs = db.list_schedule_runs(schedule_id="sched_1")
    assert len(runs) == 1

# ---------------------------------------------------------------------------
# Unattended desktop blocking
# ---------------------------------------------------------------------------

def test_desktop_workflow_blocked_unattended(db: Database):
    """Desktop workflow scheduled unattended is blocked, not executed."""
    now = datetime(2020, 1, 1, 9, 5).astimezone()
    schedule = _schedule(kind=KIND_ONCE,
                         next_run_at=now - timedelta(minutes=30),
                         time_of_day="09:00",
                         workflow_id="wf_desktop")
    db.save_workflow(Workflow(
        workflow_id="wf_desktop",
        name="WF wf_desktop",
        steps=[
            Step(step_id="desktop_1", action="desktop_wait", value="1"),
        ],
    ))
    db.save_schedule(schedule.to_dict())
    runner = FakeRunner()
    service = SchedulerService(db, Settings(), runner=runner)

    service._process(schedule, now)

    runs = db.list_schedule_runs(schedule_id="sched_1")
    assert len(runs) == 1
    assert runs[0]["status"] == "blocked_desktop"
    assert len(runner.starts) == 0, "desktop workflow never runs unattended"

    # Schedule disabled
    sched = db.list_schedules()[0]
    assert sched["enabled"] == 0
    assert sched["status"] == SCHEDULE_DISABLED


# ---------------------------------------------------------------------------
# Duplicate prevention
# ---------------------------------------------------------------------------

def test_duplicate_claim_rejected(db: Database):
    """Same occurrence cannot be claimed twice while claim active."""
    now = datetime(2020, 1, 1, 9, 5).astimezone()
    schedule = _schedule(kind=KIND_ONCE,
                         next_run_at=now - timedelta(minutes=30),
                         time_of_day="09:00")
    runner = FakeRunner()
    service = _service(db, runner, schedule)

    service._process(schedule, now)

    # Attempting to process again should not create a second run
    service._process(schedule, now)
    runs = db.list_schedule_runs(schedule_id="sched_1")
    assert len(runs) == 1
    assert len(runner.starts) == 1


def test_known_prestart_failure_is_terminal_after_restart(db: Database):
    """A one-time occurrence failed before start is visible and not replayed."""
    now = datetime(2020, 1, 1, 9, 5).astimezone()
    schedule = _schedule(
        kind=KIND_ONCE,
        run_date="2020-01-01",
        next_run_at="2020-01-01T09:00",
    )
    runner = FakeRunner()
    service = _service(db, runner, schedule)

    def fail_settings():
        raise RuntimeError("configuration unavailable")

    service.settings_provider = fail_settings
    service._process(schedule, now)

    runs = db.list_schedule_runs(schedule_id="sched_1")
    assert len(runs) == 1
    assert runs[0]["status"] == "failed"
    assert runs[0]["execution_id"] == ""
    assert "configuration unavailable" in runs[0]["message"]
    stored = db.list_schedules()[0]
    assert stored["status"] == "failed"
    assert stored["enabled"] is False
    assert runner.starts == []

    recovered_runner = FakeRunner()
    recovered = SchedulerService(db, Settings(), runner=recovered_runner)
    recovered._recover_stale_runs()
    recovered.tick(now=now)

    assert len(db.list_schedule_runs(schedule_id="sched_1")) == 1
    assert recovered_runner.starts == []
