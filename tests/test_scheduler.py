"""Tests for the local scheduling service (Phase A).

The scheduler is driven with an injected clock and a fake runner so tests
are deterministic and never launch a browser.
"""

from __future__ import annotations

from datetime import datetime, timedelta
from typing import Any, Dict, List, Optional

from unittest.mock import patch

import pytest

from automation.database import Database
from automation.models import Step, Workflow
from automation.scheduler import (
    MAX_DEFERRALS,
    MISSED_GRACE_MINUTES,
    SCHEDULE_ACTIVE,
    SCHEDULE_COMPLETED,
    SCHEDULE_DISABLED,
    SCHEDULE_FAILED,
    KIND_DAILY,
    KIND_ONCE,
    KIND_WEEKLY,
    Schedule,
    SchedulerService,
    compute_next_run,
    resolve_timezone,
    timezone_label,
)
from automation.settings_store import Settings


class FakeRunner:
    """Runner stand-in recording every start() call."""

    def __init__(self, status: str = "success", busy: bool = False,
                 fail_start: bool = False):
        self.status = status
        self.busy = busy
        self.fail_start = fail_start
        self.starts: List[str] = []

    def is_running(self) -> bool:
        return self.busy

    def start(self, workflow, settings, db) -> str:
        if self.fail_start or self.busy:
            raise ValueError("Another execution is already running.")
        execution_id = f"exec_fake_{len(self.starts)}"
        db.create_execution(execution_id, workflow.workflow_id, workflow.name,
                            len(workflow.steps))
        db.update_execution(execution_id, self.status, finished_at="t",
                            summary="fake run")
        self.starts.append(workflow.workflow_id)
        return execution_id


def _workflow(workflow_id: str = "wf_s", sensitive: bool = False) -> Workflow:
    return Workflow(
        workflow_id=workflow_id, name=f"WF {workflow_id}",
        steps=[Step(step_id="s1", action="verify_text", value="ok",
                    sensitive=sensitive)],
    )


def _schedule(**overrides) -> Schedule:
    data: Dict[str, Any] = {
        "schedule_id": "sched_1", "workflow_id": "wf_s",
        "kind": KIND_DAILY, "time_of_day": "09:00", "timezone": "local",
        "run_date": None, "weekday": None,
    }
    data.update(overrides)
    return Schedule(**data)


def _service(db: Database, runner: FakeRunner, schedule: Schedule,
             settings: Optional[Settings] = None) -> SchedulerService:
    db.save_workflow(_workflow(schedule.workflow_id))
    db.save_schedule(schedule.to_dict())
    return SchedulerService(db, settings or Settings(), runner=runner)


# ---------------------------------------------------------------------------
# Recurrence calculations
# ---------------------------------------------------------------------------
def test_daily_next_run_moves_to_next_day_after_time():
    after = datetime(2026, 3, 10, 9, 30, tzinfo=resolve_timezone("local"))
    schedule = _schedule(kind=KIND_DAILY, time_of_day="09:00")
    nxt = compute_next_run(schedule, after)
    assert (nxt.day, nxt.hour, nxt.minute) == (11, 9, 0)


def test_daily_next_run_same_day_before_time():
    after = datetime(2026, 3, 10, 8, 0, tzinfo=resolve_timezone("local"))
    schedule = _schedule(kind=KIND_DAILY, time_of_day="09:00")
    nxt = compute_next_run(schedule, after)
    assert (nxt.day, nxt.hour, nxt.minute) == (10, 9, 0)


def test_weekly_next_run_same_weekday_next_week():
    # 2026-03-10 is a Tuesday; ask for Wednesdays at 10:15.
    after = datetime(2026, 3, 10, 12, 0, tzinfo=resolve_timezone("local"))
    schedule = _schedule(kind=KIND_WEEKLY, time_of_day="10:15", weekday=2)
    nxt = compute_next_run(schedule, after)
    assert nxt.weekday() == 2
    assert (nxt.hour, nxt.minute) == (10, 15)
    assert nxt.day == 11  # tomorrow


def test_weekly_next_run_earlier_weekday_goes_to_next_week():
    # Monday (0) after Tuesday -> next Monday.
    after = datetime(2026, 3, 10, 12, 0, tzinfo=resolve_timezone("local"))
    schedule = _schedule(kind=KIND_WEEKLY, time_of_day="08:00", weekday=0)
    nxt = compute_next_run(schedule, after)
    assert nxt.weekday() == 0
    assert nxt.day == 16


def test_once_in_past_returns_none():
    after = datetime(2026, 3, 10, 12, 0, tzinfo=resolve_timezone("local"))
    schedule = _schedule(kind=KIND_ONCE, time_of_day="08:00", run_date="2026-03-01")
    assert compute_next_run(schedule, after) is None


def test_once_in_current_minute_is_catchable():
    """A one-time run scheduled for 'now' must not be silently dropped.

    Regression: HH:MM truncation made next_run_at empty for same-minute
    one-time schedules, so they never fired.
    """
    after = datetime(2026, 3, 10, 9, 30, 45, tzinfo=resolve_timezone("local"))
    schedule = _schedule(kind=KIND_ONCE, time_of_day="09:30", run_date="2026-03-10")
    nxt = compute_next_run(schedule, after)
    assert nxt is not None
    assert (nxt.hour, nxt.minute) == (9, 30)


def test_once_recently_past_within_grace_is_catchable():
    after = datetime(2026, 3, 10, 9, 45, 0, tzinfo=resolve_timezone("local"))
    schedule = _schedule(kind=KIND_ONCE, time_of_day="09:30", run_date="2026-03-10")
    assert compute_next_run(schedule, after) is not None  # 15 min ago < grace


def test_once_in_future_returns_occurrence():
    after = datetime(2026, 3, 10, 12, 0, tzinfo=resolve_timezone("local"))
    schedule = _schedule(kind=KIND_ONCE, time_of_day="08:00", run_date="2026-03-20")
    nxt = compute_next_run(schedule, after)
    assert nxt.date().isoformat() == "2026-03-20"
    assert (nxt.hour, nxt.minute) == (8, 0)


# ---------------------------------------------------------------------------
# Timezone handling
# ---------------------------------------------------------------------------
def test_schedule_honours_configured_iana_timezone():
    after = datetime(2026, 3, 10, 20, 0, tzinfo=resolve_timezone("UTC"))
    schedule = _schedule(kind=KIND_DAILY, time_of_day="09:00",
                         timezone="Asia/Kolkata")
    nxt = compute_next_run(schedule, after)
    # 20:00 UTC on Mar 10 = 01:30 Mar 11 in Kolkata -> next 09:00 Kolkata.
    assert nxt.tzinfo.key == "Asia/Kolkata"
    assert (nxt.day, nxt.hour) == (11, 9)


def test_resolve_timezone_local_and_unknown():
    assert resolve_timezone("local") is not None
    with pytest.raises(ValueError):
        resolve_timezone("Not/AZone")


def test_timezone_label_is_human_readable():
    assert "UTC" in timezone_label("local")
    assert "invalid" in timezone_label("Not/AZone")


def test_schedule_validation_catches_bad_inputs():
    assert _schedule(time_of_day="25:99").validate()
    assert _schedule(kind=KIND_ONCE, run_date=None).validate()
    assert _schedule(kind=KIND_ONCE, run_date="not-a-date").validate()
    assert _schedule(kind=KIND_WEEKLY, weekday=None).validate()
    assert _schedule(timezone="Bad/Zone").validate()
    assert _schedule(kind="hourly").validate()
    assert _schedule().validate() == []



# ---------------------------------------------------------------------------
# Firing due schedules
# ---------------------------------------------------------------------------
def _due_schedule(**overrides) -> Schedule:
    """A schedule whose next_run_at is in the past."""
    schedule = _schedule(**overrides)
    schedule.next_run_at = "2020-01-01T09:00"
    return schedule


def test_due_schedule_fires_and_records_history(db):
    runner = FakeRunner(status="success")
    service = _service(db, runner, _due_schedule())
    actions = service.tick(now=datetime(2020, 1, 1, 9, 5).astimezone())
    assert runner.starts == ["wf_s"]
    runs = db.list_schedule_runs()
    assert len(runs) == 1
    assert runs[0]["status"] == "success"
    assert runs[0]["execution_id"].startswith("exec_fake_")
    assert any("success" in a for a in actions)
    # Occurrence was claimed: the schedule advanced beyond the planned time.
    stored = db.list_schedules()[0]
    assert stored["next_run_at"] > "2020-01-01T09:00"
    assert stored["last_run_at"]


def test_future_schedule_does_not_fire(db):
    runner = FakeRunner()
    schedule = _schedule()
    schedule.compute_next(datetime(2020, 1, 1, 8, 0).astimezone())
    service = _service(db, runner, schedule)
    actions = service.tick(now=datetime(2020, 1, 1, 8, 0).astimezone())
    assert runner.starts == []
    assert actions == []
    assert db.list_schedule_runs() == []


def test_disabled_and_non_active_schedules_never_fire(db):
    runner = FakeRunner()
    disabled = _due_schedule(schedule_id="sched_off", enabled=False)
    failed = _due_schedule(schedule_id="sched_fail", status=SCHEDULE_FAILED)
    service = SchedulerService(db, Settings(), runner=runner)
    db.save_workflow(_workflow())
    db.save_schedule(disabled.to_dict())
    db.save_schedule(failed.to_dict())
    service.tick(now=datetime(2020, 1, 1, 9, 5).astimezone())
    assert runner.starts == []


def test_one_time_schedule_completes_after_run(db):
    runner = FakeRunner()
    service = _service(db, runner, _due_schedule(kind=KIND_ONCE,
                                                 run_date="2020-01-01"))
    service.tick(now=datetime(2020, 1, 1, 9, 5).astimezone())
    stored = db.list_schedules()[0]
    assert stored["status"] == SCHEDULE_COMPLETED
    assert stored["enabled"] is False


# ---------------------------------------------------------------------------
# Missed-run policy and restart recovery
# ---------------------------------------------------------------------------
def test_missed_run_beyond_grace_is_recorded_not_run(db):
    runner = FakeRunner()
    service = _service(db, runner, _due_schedule())
    now = datetime(2020, 1, 1, 9, 0).astimezone() + timedelta(
        minutes=MISSED_GRACE_MINUTES + 30)
    service.tick(now=now)
    assert runner.starts == []
    runs = db.list_schedule_runs()
    assert runs[0]["status"] == "missed"
    stored = db.list_schedules()[0]
    assert stored["next_run_at"] > "2020-01-02T00:00"  # advanced past


def test_missed_run_within_grace_catches_up(db):
    runner = FakeRunner()
    service = _service(db, runner, _due_schedule())
    now = datetime(2020, 1, 1, 9, 0).astimezone() + timedelta(minutes=10)
    service.tick(now=now)
    assert runner.starts == ["wf_s"]
    assert db.list_schedule_runs()[0]["status"] == "success"


def test_restart_recovery_marks_stale_running_rows(db):
    service = SchedulerService(db, Settings(), runner=FakeRunner())
    db.record_schedule_run({
        "schedule_id": "sched_1", "workflow_id": "wf_s",
        "planned_time": "2020-01-01T09:00", "status": "running",
    })
    service._recover_stale_runs()
    runs = db.list_schedule_runs()
    assert runs[0]["status"] == "interrupted"
    assert "Application stopped" in runs[0]["message"]


def test_restart_does_not_refire_claimed_occurrence(db):
    """After a restart, an already-claimed (advanced) schedule is inert."""
    runner = FakeRunner()
    schedule = _due_schedule()
    # Simulate a previous session that already claimed the occurrence.
    schedule.compute_next(datetime(2020, 1, 1, 9, 5).astimezone())
    service = _service(db, runner, schedule)
    service.start()  # restart path: stale-run recovery + loop
    try:
        service.tick(now=datetime(2020, 1, 1, 9, 6).astimezone())
    finally:
        service.stop()
    assert runner.starts == []  # no duplicate launch



# ---------------------------------------------------------------------------
# Overlap prevention and deferral
# ---------------------------------------------------------------------------
def test_busy_runner_defers_and_retries_then_skips(db):
    runner = FakeRunner(busy=True)
    service = _service(db, runner, _due_schedule())
    now = datetime(2020, 1, 1, 9, 5).astimezone()
    for _ in range(MAX_DEFERRALS - 1):
        service.tick(now=now)
        assert runner.starts == []           # never double-starts
        assert db.list_schedule_runs() == []  # nothing recorded while deferring
    # The final allowed deferral records a skip and advances.
    service.tick(now=now)
    runs = db.list_schedule_runs()
    assert len(runs) == 1
    assert runs[0]["status"] == "skipped"
    # Once free again the next occurrence is eligible.
    runner.busy = False
    service.tick(now=now + timedelta(days=1))


def test_runner_start_failure_is_recorded_failed(db):
    runner = FakeRunner(fail_start=True)
    service = _service(db, runner, _due_schedule())
    service.tick(now=datetime(2020, 1, 1, 9, 5).astimezone())
    runs = db.list_schedule_runs()
    assert runs[0]["status"] == "failed"
    assert "Could not start" in runs[0]["message"]


# ---------------------------------------------------------------------------
# Invalid or deleted workflows
# ---------------------------------------------------------------------------
def test_deleted_workflow_marks_schedule_failed(db):
    runner = FakeRunner()
    service = _service(db, runner, _due_schedule())
    db.delete_workflow("wf_s")  # workflow disappears after schedule creation
    service.tick(now=datetime(2020, 1, 1, 9, 5).astimezone())
    assert runner.starts == []
    runs = db.list_schedule_runs()
    assert runs[0]["status"] == "failed"
    assert "no longer exists" in runs[0]["message"]
    assert db.list_schedules()[0]["status"] == SCHEDULE_FAILED


def test_invalid_workflow_marks_schedule_failed(db):
    runner = FakeRunner()
    service = _service(db, runner, _due_schedule())
    # Corrupt the saved workflow into an invalid state.
    wf = db.get_workflow("wf_s")
    wf.steps[0].action = "not_a_real_action"
    db.save_workflow(wf)
    service.tick(now=datetime(2020, 1, 1, 9, 5).astimezone())
    assert runner.starts == []
    runs = db.list_schedule_runs()
    assert runs[0]["status"] == "failed"
    assert "Validation failed" in runs[0]["message"]


def test_failed_execution_is_recorded_truthfully(db):
    runner = FakeRunner(status="failed")
    service = _service(db, runner, _due_schedule())
    service.tick(now=datetime(2020, 1, 1, 9, 5).astimezone())
    runs = db.list_schedule_runs()
    assert runs[0]["status"] == "failed"


# ---------------------------------------------------------------------------
# A3: sensitive steps are never executed unattended
# ---------------------------------------------------------------------------
def test_sensitive_workflow_is_blocked_and_schedule_disabled(db):
    runner = FakeRunner()
    schedule = _due_schedule()
    service = SchedulerService(db, Settings(), runner=runner)
    db.save_workflow(_workflow(sensitive=True))
    db.save_schedule(schedule.to_dict())
    service.tick(now=datetime(2020, 1, 1, 9, 5).astimezone())
    assert runner.starts == []                 # never launched
    runs = db.list_schedule_runs()
    assert runs[0]["status"] == "blocked_sensitive"
    assert "unattended approval" in runs[0]["message"]
    stored = db.list_schedules()[0]
    assert stored["enabled"] is False          # schedule disabled afterwards
    assert stored["status"] == SCHEDULE_DISABLED


# ---------------------------------------------------------------------------
# Persistence: CRUD, enable/disable, service lifecycle
# ---------------------------------------------------------------------------
def test_schedule_crud_roundtrip(db):
    schedule = _schedule(schedule_id="sched_crud", time_of_day="07:45")
    schedule.compute_next()
    db.save_schedule(schedule.to_dict())
    rows = db.list_schedules()
    assert len(rows) == 1
    loaded = Schedule.from_dict(rows[0])
    assert loaded.time_of_day == "07:45"
    assert loaded.next_run_at == schedule.next_run_at

    loaded.enabled = False
    loaded.status = SCHEDULE_DISABLED
    db.save_schedule(loaded.to_dict())
    rows = db.list_schedules()
    assert rows[0]["enabled"] is False
    assert rows[0]["status"] == SCHEDULE_DISABLED

    db.delete_schedule("sched_crud")
    assert db.list_schedules() == []
    assert db.list_schedule_runs() == []


def test_invalid_schedule_marked_failed_by_tick(db):
    runner = FakeRunner()
    schedule = _due_schedule(time_of_day="nonsense")
    service = _service(db, runner, schedule)
    service.tick(now=datetime(2020, 1, 1, 9, 5).astimezone())
    assert runner.starts == []
    assert db.list_schedules()[0]["status"] == SCHEDULE_FAILED


def test_service_start_and_stop_gracefully(db):
    runner = FakeRunner()
    service = _service(db, runner, _schedule())
    assert not service.is_running()
    service.start()
    assert service.is_running()
    service.start()  # idempotent
    assert service.is_running()
    service.stop(timeout=5)
    assert not service.is_running()


# ---------------------------------------------------------------------------
# Expiration, timezone and lifecycle guards
# ---------------------------------------------------------------------------


def test_disabled_schedule_never_fires(db):
    runner = FakeRunner()
    schedule = _due_schedule(schedule_id="sched_off", enabled=False)
    service = _service(db, runner, schedule)
    service.tick(now=datetime(2020, 1, 1, 9, 5).astimezone())
    assert runner.starts == []
    assert db.list_schedule_runs() == []


def test_disabled_schedule_can_be_enabled_and_run(db):
    runner = FakeRunner(status="success")
    schedule = _due_schedule(schedule_id="sched_en")
    schedule.enabled = False
    schedule.status = SCHEDULE_DISABLED
    service = _service(db, runner, schedule)
    service.tick(now=datetime(2020, 1, 1, 9, 5).astimezone())
    assert runner.starts == []                     # disabled: never fires
    assert db.list_schedule_runs() == []
    schedule.enabled = True
    schedule.status = SCHEDULE_ACTIVE
    db.save_schedule(schedule.to_dict())
    service.tick(now=datetime(2020, 1, 1, 9, 5).astimezone())
    assert runner.starts == ["wf_s"]
    assert db.list_schedule_runs()[0]["status"] == "success"


def test_schedule_honours_iana_timezone_at_creation(db):
    from datetime import datetime, timezone
    # 20:00 UTC on Mar 10 = 01:30 Mar 11 in Kolkata -> next 09:00 Kolkata.
    schedule = _schedule(kind=KIND_DAILY, time_of_day="09:00",
                         timezone="Asia/Kolkata")
    after = datetime(2026, 3, 10, 20, 0, tzinfo=timezone.utc)
    schedule.compute_next(after)
    nxt = datetime.fromisoformat(schedule.next_run_at)
    # Kolkata is UTC+5:30, and the stored value must reflect that offset.
    assert schedule.timezone == "Asia/Kolkata"
    assert nxt.utcoffset().total_seconds() == 5.5 * 3600
    assert (nxt.hour, nxt.minute) == (9, 0)


def test_local_timezone_falls_back_to_host_zone(db):
    from datetime import datetime, timezone
    schedule = _schedule(kind=KIND_DAILY, time_of_day="09:00", timezone="local")
    after = datetime(2026, 3, 10, 20, 0, tzinfo=timezone.utc)
    schedule.compute_next(after)
    nxt = datetime.fromisoformat(schedule.next_run_at)
    # local = this computer's timezone; on this host it is UTC+5:30.
    assert schedule.timezone == "local"
    assert nxt.utcoffset().total_seconds() == 5.5 * 3600
    assert (nxt.hour, nxt.minute) == (9, 0)


# ---------------------------------------------------------------------------
# Recovery guard tests
# ---------------------------------------------------------------------------

def test_recovery_guard_handles_non_dict_inputs(db: Database, settings: Settings) -> None:
    """Verify the isinstance guard in _recover_stale_runs prevents crashes when
    non-dict values are returned from list_schedule_runs().
    """
    runner = FakeRunner()
    schedule = _schedule()
    service = _service(db, runner, schedule)
    # Patch list_schedule_runs to return non-dict values that would crash without the guard.
    with patch.object(service.db, 'list_schedule_runs', return_value=["not_a_dict", 42, None]):
        service._recover_stale_runs()
    # Verify completion without raising – the isinstance(run, dict) guard at line 310
    # in _recover_stale_runs() naturally handles non-dict rows by skipping them.
    assert True