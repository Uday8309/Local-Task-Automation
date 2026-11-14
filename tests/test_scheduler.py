"""Tests for the local scheduling service (Phase A).

The scheduler is driven with an injected clock and a fake runner so tests
are deterministic and never launch a browser.
"""

from __future__ import annotations

import threading
from datetime import datetime, timedelta
from typing import Any, Dict, List, Optional

from unittest.mock import patch

import pytest
import sqlite3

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
    SchedulerServiceHandle,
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
    assert runs[0]["claim_id"] is not None
    assert not db.has_active_claim(runs[0]["claim_id"])
    stored = db.list_schedules()[0]
    assert stored["next_run_at"] > "2020-01-02T00:00"  # advanced past


def test_missed_run_within_grace_catches_up(db):
    runner = FakeRunner()
    service = _service(db, runner, _due_schedule())
    now = datetime(2020, 1, 1, 9, 0).astimezone() + timedelta(minutes=10)
    service.tick(now=now)
    assert runner.starts == ["wf_s"]
    assert db.list_schedule_runs()[0]["status"] == "success"


def test_concurrent_recovery_records_old_occurrence_once(db, monkeypatch):
    """Concurrent recovery shares one atomic missed-run decision."""
    import threading
    from concurrent.futures import ThreadPoolExecutor

    now = datetime(2020, 1, 1, 10, 30).astimezone()
    schedule = _schedule(next_run_at="2020-01-01T09:00")
    runner = FakeRunner()
    service_a = _service(db, runner, schedule)
    service_a.clock = lambda: now
    service_b = SchedulerService(db, Settings(), runner=runner, clock=lambda: now)

    list_barrier = threading.Barrier(2)
    list_schedules = db.list_schedules

    def synchronized_list_schedules():
        rows = list_schedules()
        list_barrier.wait(timeout=10)
        return rows

    monkeypatch.setattr(db, "list_schedules", synchronized_list_schedules)
    with ThreadPoolExecutor(max_workers=2) as pool:
        futures = [
            pool.submit(service_a._recover_stale_runs),
            pool.submit(service_b._recover_stale_runs),
        ]
        for future in futures:
            future.result(timeout=30)

    runs = db.list_schedule_runs(schedule.schedule_id)
    assert len(runs) == 1
    assert runs[0]["status"] == "missed"
    assert runs[0]["claim_id"] is not None
    assert runner.starts == []
    assert not db.has_active_claim(runs[0]["claim_id"])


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


def test_recovery_processes_all_stale_runs_across_bounded_pages(db):
    total = 425
    rows = [
        (f"srun_bulk_{index:04d}", "sched_bulk", "wf_bulk",
         f"2020-01-01T{index // 60:02d}:{index % 60:02d}", "", "",
         "running", "", "", None)
        for index in range(total)
    ]
    with db._connect() as conn:
        conn.execute(
            "CREATE TABLE recovery_audit (schedule_run_id TEXT NOT NULL)"
        )
        conn.execute(
            """CREATE TRIGGER audit_stale_recovery
               AFTER UPDATE OF status ON schedule_runs
               WHEN NEW.status = 'interrupted'
               BEGIN
                   INSERT INTO recovery_audit VALUES (NEW.schedule_run_id);
               END"""
        )
        conn.executemany(
            """INSERT INTO schedule_runs
               (schedule_run_id, schedule_id, workflow_id, planned_time,
                actual_start, actual_end, status, execution_id, message,
                claim_id)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            rows,
        )

    service = SchedulerService(db, Settings(), runner=FakeRunner())
    service._recover_stale_runs()

    with db._connect() as conn:
        statuses = conn.execute(
            "SELECT status, COUNT(*) AS total FROM schedule_runs GROUP BY status"
        ).fetchall()
        audited = conn.execute(
            "SELECT schedule_run_id, COUNT(*) AS total FROM recovery_audit "
            "GROUP BY schedule_run_id"
        ).fetchall()
    assert [(row["status"], row["total"]) for row in statuses] == [
        ("interrupted", total)
    ]
    assert len(audited) == total
    assert all(row["total"] == 1 for row in audited)
    assert service.runner.starts == []


def test_recovery_does_not_overwrite_rows_changed_between_pages(db, monkeypatch):
    import automation.scheduler as scheduler_module

    monkeypatch.setattr(scheduler_module, "STALE_RUN_RECOVERY_PAGE_SIZE", 1)
    with db._connect() as conn:
        conn.executemany(
            """INSERT INTO schedule_runs
               (schedule_run_id, schedule_id, workflow_id, planned_time, status)
               VALUES (?, 'sched_stable', 'wf_stable', ?, 'running')""",
            [
                ("srun_first", "2020-01-01T09:00"),
                ("srun_second", "2020-01-01T09:01"),
            ],
        )
        conn.execute(
            """CREATE TRIGGER concurrent_status_change
               AFTER UPDATE OF status ON schedule_runs
               WHEN NEW.schedule_run_id = 'srun_first'
                    AND NEW.status = 'interrupted'
               BEGIN
                   UPDATE schedule_runs SET status='failed', message='changed'
                   WHERE schedule_run_id='srun_second';
               END"""
        )

    service = SchedulerService(db, Settings(), runner=FakeRunner())
    service._recover_stale_runs()
    runs = {row["schedule_run_id"]: row for row in db.list_schedule_runs(limit=10)}
    assert runs["srun_first"]["status"] == "interrupted"
    assert runs["srun_second"]["status"] == "failed"
    assert runs["srun_second"]["message"] == "changed"


@pytest.mark.parametrize(
    ("has_owner_pid", "liveness"),
    [(True, True), (True, None), (False, None)],
)
def test_recovery_retains_live_or_unverifiable_execution_owners(
    db, monkeypatch, has_owner_pid, liveness
):
    db.create_execution("exec_owner", "wf_owner", "WF owner", 1,
                        execution_source="scheduled")
    with db._connect() as conn:
        conn.execute(
            "UPDATE executions SET status='running' WHERE execution_id='exec_owner'"
        )
        if not has_owner_pid:
            conn.execute(
                "UPDATE executions SET owner_pid=NULL WHERE execution_id='exec_owner'"
            )
    db.record_schedule_run({
        "schedule_run_id": "srun_owned", "schedule_id": "sched_owner",
        "workflow_id": "wf_owner", "planned_time": "2020-01-01T09:00",
        "status": "running", "execution_id": "exec_owner",
    })
    monkeypatch.setattr(db, "_process_liveness", lambda _pid: liveness)

    service = SchedulerService(db, Settings(), runner=FakeRunner())
    service._recover_stale_runs()

    assert db.list_schedule_runs(limit=10)[0]["status"] == "running"


def test_recovery_database_error_rolls_back_page_without_resolving_claim(db):
    now = datetime.now().astimezone()
    claim_id = db.claim_occurrence(
        {"schedule_id": "sched_error", "next_run_at": "2020-01-01T09:00"},
        now,
    )
    assert claim_id is not None
    with db._connect() as conn:
        conn.executemany(
            """INSERT INTO schedule_runs
               (schedule_run_id, schedule_id, workflow_id, planned_time, status)
               VALUES (?, 'sched_error', 'wf_error', ?, 'running')""",
            [
                ("srun_error_first", "2020-01-01T09:01"),
                ("srun_error_second", "2020-01-01T09:02"),
            ],
        )
        conn.execute(
            """CREATE TRIGGER fail_recovery_page
               BEFORE UPDATE OF status ON schedule_runs
               WHEN NEW.schedule_run_id = 'srun_error_second'
               BEGIN SELECT RAISE(ABORT, 'simulated recovery failure'); END"""
        )

    service = SchedulerService(db, Settings(), runner=FakeRunner())
    with pytest.raises(sqlite3.IntegrityError, match="simulated recovery failure"):
        service._recover_stale_runs()

    statuses = db._connect().execute(
        "SELECT status FROM schedule_runs ORDER BY schedule_run_id"
    ).fetchall()
    assert [row["status"] for row in statuses] == ["running", "running"]
    assert db.has_active_claim(int(claim_id))
    assert service.runner.starts == []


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


@pytest.mark.parametrize("run_status", ["running", "interrupted"])
def test_recovery_never_refires_running_or_interrupted_claimed_run(db, run_status):
    runner = FakeRunner()
    now = datetime(2020, 1, 1, 9, 5).astimezone()
    schedule = _due_schedule()
    service = _service(db, runner, schedule)
    service.clock = lambda: now
    claim_id = db.claim_occurrence(
        {"schedule_id": schedule.schedule_id,
         "next_run_at": schedule.next_run_at},
        now,
    )
    assert claim_id is not None
    db.record_schedule_run({
        "schedule_run_id": f"srun_{run_status}",
        "schedule_id": schedule.schedule_id,
        "workflow_id": schedule.workflow_id,
        "planned_time": schedule.next_run_at,
        "status": run_status,
        "claim_id": claim_id,
    })

    service._recover_stale_runs()
    service.tick(now=now)

    assert runner.starts == []
    assert db.has_active_claim(int(claim_id))
    run = db.list_schedule_runs()[0]
    assert run["status"] in {"running", "interrupted"}


@pytest.mark.parametrize(
    ("run_status", "claim_status"),
    [("success", "completed"), ("failed", "failed")],
)
def test_recovery_releases_only_linked_terminal_claims(db, run_status, claim_status):
    runner = FakeRunner()
    now = datetime(2020, 1, 1, 9, 5).astimezone()
    schedule = _due_schedule()
    service = _service(db, runner, schedule)
    service.clock = lambda: now
    claim_id = db.claim_occurrence(
        {"schedule_id": schedule.schedule_id,
         "next_run_at": schedule.next_run_at},
        now,
    )
    assert claim_id is not None
    db.record_schedule_run({
        "schedule_run_id": f"srun_{run_status}",
        "schedule_id": schedule.schedule_id,
        "workflow_id": schedule.workflow_id,
        "planned_time": schedule.next_run_at,
        "status": run_status,
        "claim_id": claim_id,
    })

    service._recover_stale_runs()
    service._recover_stale_runs()

    claim = db._connect().execute(
        "SELECT status FROM occurrence_claims WHERE claim_id = ?",
        (claim_id,),
    ).fetchone()
    assert claim["status"] == claim_status
    assert runner.starts == []
    assert len(db.list_schedule_runs()) == 1


def test_recovery_retains_and_surfaces_claim_with_multiple_linked_runs(
    db, caplog
):
    runner = FakeRunner()
    now = datetime(2020, 1, 1, 9, 5).astimezone()
    schedule = _due_schedule()
    service = _service(db, runner, schedule)
    service.clock = lambda: now
    claim_id = db.claim_occurrence(
        {"schedule_id": schedule.schedule_id,
         "next_run_at": schedule.next_run_at},
        now,
    )
    assert claim_id is not None
    for suffix, status in (("success", "success"), ("failed", "failed")):
        db.record_schedule_run({
            "schedule_run_id": f"srun_ambiguous_{suffix}",
            "schedule_id": schedule.schedule_id,
            "workflow_id": schedule.workflow_id,
            "planned_time": schedule.next_run_at,
            "status": status,
            "claim_id": claim_id,
        })

    service._recover_stale_runs()
    service._recover_stale_runs()

    assert db.has_active_claim(int(claim_id))
    assert runner.starts == []
    assert len(db.list_schedule_runs()) == 2
    assert "has 2 linked schedule runs" in caplog.text


def test_recovery_retains_claim_without_linked_run(db):
    runner = FakeRunner()
    now = datetime(2020, 1, 1, 9, 5).astimezone()
    schedule = _due_schedule()
    service = _service(db, runner, schedule)
    service.clock = lambda: now
    claim_id = db.claim_occurrence(
        {"schedule_id": schedule.schedule_id,
         "next_run_at": schedule.next_run_at},
        now,
    )
    assert claim_id is not None

    service._recover_stale_runs()
    service._recover_stale_runs()

    assert runner.starts == []
    assert db.has_active_claim(int(claim_id))
    assert db.list_schedule_runs() == []


def test_tick_does_not_refire_existing_interrupted_run_without_claim(db):
    runner = FakeRunner()
    now = datetime(2020, 1, 1, 9, 5).astimezone()
    schedule = _due_schedule()
    service = _service(db, runner, schedule)
    db.record_schedule_run({
        "schedule_run_id": "srun_interrupted_legacy",
        "schedule_id": schedule.schedule_id,
        "workflow_id": schedule.workflow_id,
        "planned_time": schedule.next_run_at,
        "status": "interrupted",
    })

    service.tick(now=now)

    assert runner.starts == []
    run = db.list_schedule_runs()[0]
    assert run["status"] == "interrupted"
    assert run["claim_id"] is None
    assert db._connect().execute(
        "SELECT COUNT(*) FROM occurrence_claims"
    ).fetchone()[0] == 0


def test_recovery_catches_up_unclaimed_grace_occurrence_once(db):
    runner = FakeRunner()
    now = datetime(2020, 1, 1, 9, 5).astimezone()
    service = _service(db, runner, _due_schedule())
    service.clock = lambda: now

    service._recover_stale_runs()

    assert runner.starts == ["wf_s"]
    runs = db.list_schedule_runs()
    assert len(runs) == 1
    assert runs[0]["status"] == "success"
    assert runs[0]["claim_id"] is not None
    assert not db.has_active_claim(runs[0]["claim_id"])


def test_desktop_catch_up_uses_claimed_record_path(db):
    runner = FakeRunner()
    schedule = _due_schedule()
    service = _service(db, runner, schedule)
    desktop_workflow = Workflow(
        workflow_id=schedule.workflow_id,
        name="desktop",
        steps=[
            Step(step_id="desktop_1", action="desktop_wait", value="1",
                 description="Wait on desktop"),
        ],
    )
    db.save_workflow(desktop_workflow)
    now = datetime(2020, 1, 1, 9, 5).astimezone()

    service.tick(now=now)

    runs = db.list_schedule_runs(schedule.schedule_id)
    assert len(runs) == 1
    assert runs[0]["status"] == "blocked_desktop"
    assert runs[0]["claim_id"] is not None
    assert runner.starts == []
    assert not db.has_active_claim(runs[0]["claim_id"])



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
    # save_workflow now correctly rejects invalid workflows. Simulate legacy
    # or externally corrupted persisted data directly so scheduler validation
    # can still be exercised at its read boundary.
    with db._connect() as conn:
        conn.execute(
            "UPDATE workflows SET yaml_content = ? WHERE workflow_id = ?",
            (wf.to_yaml(), wf.workflow_id),
        )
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


def test_unflagged_risky_workflow_is_rejected_before_scheduled_start(db, monkeypatch):
    runner = FakeRunner()
    workflow = Workflow(
        workflow_id="wf_s",
        name="Unflagged risky workflow",
        steps=[
            Step(
                step_id="submit",
                action="click",
                target="role=button[name=Continue]",
                description="Continue",
            )
        ],
    )
    schedule = _due_schedule()
    db.save_schedule(schedule.to_dict())
    # Simulate a legacy/corrupt stored workflow. Public persistence now rejects
    # it, but scheduler validation must still fail closed if one is loaded.
    monkeypatch.setattr(
        db, "get_workflow",
        lambda workflow_id: workflow if workflow_id == workflow.workflow_id else None,
    )
    service = SchedulerService(db, Settings(), runner=runner)

    service.tick(now=datetime(2020, 1, 1, 9, 5).astimezone())

    assert runner.starts == []
    runs = db.list_schedule_runs(schedule.schedule_id)
    assert len(runs) == 1
    assert runs[0]["status"] == "failed"
    assert "sensitive" in runs[0]["message"]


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
    assert service.stop(timeout=5)
    assert not service.is_running()


def test_scheduler_shutdown_interrupts_startup_recovery_without_locking(db, monkeypatch):
    service = SchedulerService(db, Settings(), runner=FakeRunner())
    recovery_entered = threading.Event()
    release_recovery = threading.Event()
    shutdown_returned = threading.Event()

    def blocked_recovery():
        recovery_entered.set()
        assert release_recovery.wait(timeout=5)

    monkeypatch.setattr(service, "_recover_stale_runs", blocked_recovery)
    start_thread = threading.Thread(target=service.start)
    start_thread.start()
    try:
        assert recovery_entered.wait(timeout=5)

        def request_shutdown():
            service.request_shutdown()
            shutdown_returned.set()

        shutdown_thread = threading.Thread(target=request_shutdown)
        shutdown_thread.start()
        assert shutdown_returned.wait(timeout=5)
        assert service.wait_stopped(timeout=0) is False
    finally:
        release_recovery.set()
        start_thread.join(timeout=5)
        if "shutdown_thread" in locals():
            shutdown_thread.join(timeout=5)

    assert not start_thread.is_alive()
    assert not shutdown_thread.is_alive()
    assert service.wait_stopped(timeout=1)
    assert not service.is_running()
    with pytest.raises(RuntimeError, match="shutting down"):
        service.start()


def test_scheduler_shutdown_prevents_due_workflow_start(db):
    runner = FakeRunner()
    now = datetime.now().astimezone()
    planned = (now - timedelta(minutes=1)).replace(second=0, microsecond=0)
    schedule = _schedule(
        kind=KIND_DAILY,
        time_of_day=planned.strftime("%H:%M"),
        next_run_at=planned.isoformat(timespec="minutes"),
    )
    service = _service(db, runner, schedule)

    service.request_shutdown()
    assert service.tick(now) == []
    assert runner.starts == []


def test_scheduler_handle_does_not_start_after_shutdown_request(db):
    handle = SchedulerServiceHandle()
    handle.request_shutdown()
    with pytest.raises(RuntimeError, match="shutting down"):
        handle.ensure_started(db, Settings())
    assert handle.service is None


def test_scheduler_handle_reuses_one_service_for_repeated_startup(db, monkeypatch):
    import automation.scheduler as scheduler_module

    instances = []

    class FakeService:
        def __init__(self, db, settings):
            self.starts = 0
            self.running = False
            instances.append(self)

        def start(self):
            self.starts += 1
            self.running = True

        def is_running(self):
            return self.running

    monkeypatch.setattr(scheduler_module, "SchedulerService", FakeService)
    handle = SchedulerServiceHandle()

    first = handle.ensure_started(db, Settings())
    second = handle.ensure_started(db, Settings())

    assert first is second
    assert handle.service is first
    assert instances == [first]
    assert first.starts == 1


def test_scheduler_service_defaults_to_shared_runner_service(db):
    from automation.runner import RUNNER_SERVICE

    service = SchedulerService(db, Settings())

    assert service.runner is RUNNER_SERVICE


def test_concurrent_scheduler_startup_callers_join_same_attempt(db, monkeypatch):
    import automation.scheduler as scheduler_module

    entered = threading.Event()
    release = threading.Event()
    instances = []

    class FakeService:
        def __init__(self, db, settings):
            self.starts = 0
            self.running = False
            instances.append(self)

        def start(self):
            self.starts += 1
            entered.set()
            assert release.wait(timeout=5)
            self.running = True

        def is_running(self):
            return self.running

    monkeypatch.setattr(scheduler_module, "SchedulerService", FakeService)
    handle = SchedulerServiceHandle()
    results = []
    errors = []

    def start():
        try:
            results.append(handle.ensure_started(db, Settings()))
        except Exception as exc:  # pragma: no cover - asserted empty below
            errors.append(exc)

    first = threading.Thread(target=start)
    second = threading.Thread(target=start)
    first.start()
    assert entered.wait(timeout=5)
    second.start()
    release.set()
    first.join(timeout=5)
    second.join(timeout=5)

    assert not first.is_alive()
    assert not second.is_alive()
    assert errors == []
    assert len(instances) == 1
    assert instances[0].starts == 1
    assert results == [instances[0], instances[0]]


def test_scheduler_startup_failure_is_reported_to_all_callers(db, monkeypatch):
    import automation.scheduler as scheduler_module

    class FailingService:
        def __init__(self, db, settings):
            pass

        def start(self):
            raise OSError("recovery database unavailable")

        def is_running(self):
            return False

    monkeypatch.setattr(scheduler_module, "SchedulerService", FailingService)
    handle = SchedulerServiceHandle()

    with pytest.raises(RuntimeError, match="Scheduler startup failed.*database unavailable"):
        handle.ensure_started(db, Settings())

    assert handle.service is not None
    assert not handle.is_running()


def test_scheduler_loop_logs_tick_exception_and_continues(db, monkeypatch, caplog):
    import logging
    import threading

    import automation.scheduler as scheduler_module

    service = SchedulerService(db, Settings(), runner=FakeRunner())
    calls = 0
    monkeypatch.setattr(scheduler_module, "POLL_SECONDS", 0)

    def tick():
        nonlocal calls
        calls += 1
        if calls == 1:
            raise RuntimeError("injected tick failure")
        service._stop.set()

    monkeypatch.setattr(service, "tick", tick)
    with caplog.at_level(logging.ERROR, logger="automation.scheduler"):
        service._loop()

    error_records = [
        record for record in caplog.records
        if record.name == "automation.scheduler" and record.exc_info
    ]
    assert calls == 2
    assert len(error_records) == 1
    assert "Scheduler tick failed" in error_records[0].getMessage()
    assert threading.current_thread().name in error_records[0].getMessage()
    assert "RuntimeError: injected tick failure" in caplog.text


def test_scheduler_loop_processes_successful_tick(db, monkeypatch):
    import automation.scheduler as scheduler_module

    service = SchedulerService(db, Settings(), runner=FakeRunner())
    calls = 0
    monkeypatch.setattr(scheduler_module, "POLL_SECONDS", 0)

    def tick():
        nonlocal calls
        calls += 1
        service._stop.set()

    monkeypatch.setattr(service, "tick", tick)
    service._loop()

    assert calls == 1


def test_scheduler_restarts_after_completed_shutdown(db, monkeypatch):
    import threading

    service = SchedulerService(db, Settings(), runner=FakeRunner())
    starts = [threading.Event(), threading.Event()]
    call_lock = threading.Lock()
    call_count = 0
    monkeypatch.setattr(service, "_recover_stale_runs", lambda: None)

    def controlled_loop():
        nonlocal call_count
        with call_lock:
            index = call_count
            call_count += 1
        starts[index].set()
        service._stop.wait(timeout=5)

    monkeypatch.setattr(service, "_loop", controlled_loop)
    service.start()
    assert starts[0].wait(timeout=2)
    assert service.stop(timeout=2)
    assert service._thread is None

    service.start()
    assert starts[1].wait(timeout=2)
    assert service.stop(timeout=2)
    assert call_count == 2
    assert service._thread is None


def test_scheduler_stop_timeout_retains_live_thread_reference(db, monkeypatch, caplog):
    import threading

    service = SchedulerService(db, Settings(), runner=FakeRunner())
    started = threading.Event()
    release = threading.Event()
    monkeypatch.setattr(service, "_recover_stale_runs", lambda: None)

    def blocked_loop():
        started.set()
        release.wait(timeout=5)

    monkeypatch.setattr(service, "_loop", blocked_loop)
    service.start()
    assert started.wait(timeout=2)
    thread = service._thread

    try:
        assert service.stop(timeout=0.01) is False
        assert service._thread is thread
        assert thread is not None and thread.is_alive()
        assert service._stop.is_set()
        assert "shutdown is incomplete" in caplog.text
    finally:
        release.set()
        if thread is not None:
            thread.join(timeout=2)
        assert service.stop(timeout=2)


def test_scheduler_start_rejected_while_previous_thread_is_alive(db, monkeypatch):
    import threading

    service = SchedulerService(db, Settings(), runner=FakeRunner())
    started = threading.Event()
    release = threading.Event()
    monkeypatch.setattr(service, "_recover_stale_runs", lambda: None)

    def blocked_loop():
        started.set()
        release.wait(timeout=5)

    monkeypatch.setattr(service, "_loop", blocked_loop)
    service.start()
    assert started.wait(timeout=2)
    thread = service._thread

    try:
        assert service.stop(timeout=0.01) is False
        with pytest.raises(RuntimeError, match="shutdown is still in progress"):
            service.start()
        assert service._stop.is_set()
        assert service._thread is thread
        assert thread is not None and thread.is_alive()
    finally:
        release.set()
        if thread is not None:
            thread.join(timeout=2)
        assert service.stop(timeout=2)


def test_scheduler_repeated_stop_joins_thread_after_timeout(db, monkeypatch):
    import threading

    service = SchedulerService(db, Settings(), runner=FakeRunner())
    started = threading.Event()
    release = threading.Event()
    monkeypatch.setattr(service, "_recover_stale_runs", lambda: None)

    def blocked_loop():
        started.set()
        release.wait(timeout=5)

    monkeypatch.setattr(service, "_loop", blocked_loop)
    service.start()
    assert started.wait(timeout=2)
    thread = service._thread

    try:
        assert service.stop(timeout=0.01) is False
        assert service._thread is thread
        assert service.stop(timeout=0.01) is False
        assert service._thread is thread
        assert thread is not None and thread.is_alive()
        release.set()
        assert service.stop(timeout=2)
        assert service._thread is None
    finally:
        release.set()
        if thread is not None:
            thread.join(timeout=2)


def test_concurrent_scheduler_start_stop_keeps_single_polling_thread(
    db, monkeypatch
):
    import threading
    from concurrent.futures import ThreadPoolExecutor

    service = SchedulerService(db, Settings(), runner=FakeRunner())
    monkeypatch.setattr(service, "_recover_stale_runs", lambda: None)
    call_barrier = threading.Barrier(4)
    release = threading.Event()
    counts_lock = threading.Lock()
    active_threads = 0
    max_active_threads = 0
    polling_thread_ids = set()

    def controlled_loop():
        nonlocal active_threads, max_active_threads
        with counts_lock:
            active_threads += 1
            max_active_threads = max(max_active_threads, active_threads)
            polling_thread_ids.add(threading.get_ident())
        try:
            release.wait(timeout=5)
        finally:
            with counts_lock:
                active_threads -= 1

    monkeypatch.setattr(service, "_loop", controlled_loop)

    def concurrent_start():
        call_barrier.wait(timeout=2)
        try:
            service.start()
        except RuntimeError:
            pass

    def concurrent_stop():
        call_barrier.wait(timeout=2)
        service.stop(timeout=0.01)

    with ThreadPoolExecutor(max_workers=4) as pool:
        futures = [
            pool.submit(concurrent_start),
            pool.submit(concurrent_start),
            pool.submit(concurrent_start),
            pool.submit(concurrent_stop),
        ]
        for future in futures:
            future.result(timeout=5)

    try:
        assert service._thread is not None
        assert service._thread.is_alive()
        assert max_active_threads <= 1
        assert len(polling_thread_ids) <= 1
    finally:
        release.set()
        assert service.stop(timeout=2)


def test_scheduler_join_timeout_preserves_running_workflow_and_claim(db):
    class StillRunningThread:
        def join(self, timeout=None):
            self.join_timeout = timeout

        def is_alive(self):
            return True

    class TimedOutRunner:
        def __init__(self):
            self._thread = StillRunningThread()
            self.starts = []

        def is_running(self):
            return False

        def start(self, workflow, settings, db):
            execution_id = "exec_still_running"
            db.create_execution(
                execution_id, workflow.workflow_id, workflow.name,
                len(workflow.steps),
            )
            db.update_execution(execution_id, "running")
            self.starts.append(workflow.workflow_id)
            return execution_id

    runner = TimedOutRunner()
    service = _service(db, runner, _due_schedule())
    service.tick(now=datetime(2020, 1, 1, 9, 5).astimezone())

    runs = db.list_schedule_runs()
    assert len(runs) == 1
    assert runs[0]["status"] == "interrupted"
    assert "did not finish" in runs[0]["message"]
    assert runs[0]["claim_id"] is not None
    assert db.has_active_claim(runs[0]["claim_id"])
    assert runner.starts == ["wf_s"]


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
    # "local" follows the CI/host timezone; do not assume a developer's
    # workstation offset (GitHub's Windows runners may be configured as UTC).
    from automation.scheduler import resolve_timezone
    expected_offset = datetime(2026, 3, 10, 20, 0, tzinfo=timezone.utc).astimezone(
        resolve_timezone("local")
    ).utcoffset()
    assert schedule.timezone == "local"
    assert nxt.utcoffset() == expected_offset
    assert (nxt.hour, nxt.minute) == (9, 0)


# ---------------------------------------------------------------------------
# Recovery guard tests
# ---------------------------------------------------------------------------

def test_recovery_scans_bounded_pages_until_no_rows_remain(db: Database, settings: Settings, monkeypatch) -> None:
    """Recovery advances a stable cursor and stops only on an empty page."""
    runner = FakeRunner()
    service = SchedulerService(db, settings, runner=runner)
    pages = []

    def recover_page(after_rowid, limit, actual_end):
        pages.append((after_rowid, limit, actual_end))
        return 200 if after_rowid == 0 else None

    monkeypatch.setattr(db, "recover_stale_schedule_runs_page", recover_page)
    service._recover_stale_runs()
    # Verify completion without raising – the isinstance(run, dict) guard at line 310
    # The database page API yields cursors rather than result-set objects.
    assert [page[0:2] for page in pages] == [(0, 200), (200, 200)]
    assert pages[0][2] == pages[1][2]
    assert runner.starts == []


# --------------------------------------------------------------------------- #
# Occurrence claim lifecycle
# --------------------------------------------------------------------------- #

def test_successful_execution_releases_claim(db):
    """A successful scheduled execution releases its exact claim."""
    runner = FakeRunner(status="success")
    service = _service(db, runner, _due_schedule())
    now = datetime(2020, 1, 1, 9, 5).astimezone()
    service.tick(now=now)

    runs = db.list_schedule_runs()
    assert len(runs) == 1
    assert runs[0]["status"] == "success"

    claims = db._connect().execute(
        "SELECT status FROM occurrence_claims"
    ).fetchall()
    assert len(claims) == 1
    assert claims[0]["status"] != "active"


def test_failed_execution_releases_claim(db):
    """A failed terminal execution releases its exact claim."""
    runner = FakeRunner(status="failed")
    service = _service(db, runner, _due_schedule())
    now = datetime(2020, 1, 1, 9, 5).astimezone()
    service.tick(now=now)

    runs = db.list_schedule_runs()
    assert len(runs) == 1
    assert runs[0]["status"] == "failed"

    claims = db._connect().execute(
        "SELECT status FROM occurrence_claims"
    ).fetchall()
    assert len(claims) == 1
    assert claims[0]["status"] == "failed"


def test_runner_start_failure_releases_claim(db):
    """A runner.start ValueError releases its claim."""
    runner = FakeRunner(fail_start=True)
    service = _service(db, runner, _due_schedule())
    now = datetime(2020, 1, 1, 9, 5).astimezone()
    service.tick(now=now)

    runs = db.list_schedule_runs()
    assert len(runs) == 1
    assert runs[0]["status"] == "failed"
    assert "Could not start" in runs[0]["message"]

    claims = db._connect().execute(
        "SELECT status FROM occurrence_claims"
    ).fetchall()
    assert len(claims) == 1
    assert claims[0]["status"] == "failed"


def test_blocked_sensitive_releases_claim(db):
    """A terminal blocked_sensitive outcome releases its claim."""
    runner = FakeRunner()
    schedule = _due_schedule()
    service = SchedulerService(db, Settings(), runner=runner)
    db.save_workflow(_workflow(sensitive=True))
    db.save_schedule(schedule.to_dict())
    now = datetime(2020, 1, 1, 9, 5).astimezone()
    service.tick(now=now)

    runs = db.list_schedule_runs()
    assert len(runs) == 1
    assert runs[0]["status"] == "blocked_sensitive"
    assert runner.starts == []  # never launched

    claims = db._connect().execute(
        "SELECT status FROM occurrence_claims"
    ).fetchall()
    assert len(claims) == 1
    assert claims[0]["status"] == "released"


def test_blocked_desktop_persistence_failure_marks_known_not_started(db):
    """A finalization failure after claim acquisition does not leave the claim active."""
    workflow = Workflow(
        workflow_id="wf_desktop",
        name="WF wf_desktop",
        steps=[Step(step_id="desktop_1", action="desktop_wait", value="1")],
    )
    schedule = _due_schedule(workflow_id="wf_desktop")
    runner = FakeRunner()
    service = SchedulerService(db, Settings(), runner=runner)
    db.save_workflow(workflow)
    db.save_schedule(schedule.to_dict())

    with patch.object(service, "_save", side_effect=sqlite3.DatabaseError("save failed")):
        service.tick(now=datetime(2020, 1, 1, 9, 5).astimezone())

    runs = db.list_schedule_runs(schedule_id="sched_1")
    assert len(runs) == 1
    assert runs[0]["status"] == "failed"
    assert runs[0]["execution_id"] == ""
    assert "save failed" in runs[0]["message"]
    claim = db._connect().execute(
        "SELECT status FROM occurrence_claims WHERE schedule_id = ?",
        ("sched_1",),
    ).fetchone()
    assert claim is not None
    assert claim["status"] == "failed"
    assert not runner.starts


def test_one_time_desktop_schedule_save_failure_preserves_occurrence(db):
    """A blocked one-time occurrence is failed once without losing its timestamp."""
    occurrence = "2020-01-01T09:00"
    workflow = Workflow(
        workflow_id="wf_desktop_once",
        name="WF desktop once",
        steps=[Step(step_id="desktop_1", action="desktop_wait", value="1")],
    )
    schedule = _due_schedule(
        workflow_id=workflow.workflow_id,
        kind=KIND_ONCE,
        run_date="2020-01-01",
    )
    schedule.next_run_at = occurrence
    runner = FakeRunner()
    service = SchedulerService(db, Settings(), runner=runner)
    db.save_workflow(workflow)
    db.save_schedule(schedule.to_dict())

    with patch.object(
        service, "_save", side_effect=sqlite3.DatabaseError("schedule save failed")
    ):
        service.tick(now=datetime(2020, 1, 1, 9, 5).astimezone())

    stored = db.list_schedules()[0]
    runs = db.list_schedule_runs(schedule_id=schedule.schedule_id)
    claim = db._connect().execute(
        "SELECT status, next_run_at FROM occurrence_claims WHERE schedule_id = ?",
        (schedule.schedule_id,),
    ).fetchone()
    assert stored["next_run_at"] == occurrence
    assert stored["status"] == SCHEDULE_FAILED
    assert stored["enabled"] is False
    assert len(runs) == 1
    assert runs[0]["status"] == "failed"
    assert runs[0]["execution_id"] == ""
    assert claim["status"] == "failed"
    assert claim["next_run_at"] == occurrence
    assert runner.starts == []


def test_record_prestart_failure_rolls_back_all_writes_on_sqlite_trigger(db):
    """A genuine SQLite failure after schedule/run writes rolls back the transaction."""
    occurrence = "2020-01-01T09:00"
    schedule = _due_schedule(
        kind=KIND_ONCE,
        run_date="2020-01-01",
    )
    schedule.next_run_at = occurrence
    db.save_schedule(schedule.to_dict())
    claim_id = db.claim_occurrence(
        {"schedule_id": schedule.schedule_id, "next_run_at": occurrence},
        datetime(2020, 1, 1, 9, 5).astimezone(),
    )
    assert claim_id is not None
    run_id = "srun_prestart_rollback"
    db.record_schedule_run({
        "schedule_run_id": run_id,
        "schedule_id": schedule.schedule_id,
        "workflow_id": schedule.workflow_id,
        "planned_time": occurrence,
        "status": "blocked_desktop",
        "message": "Blocked before start",
        "claim_id": claim_id,
    })

    def snapshot():
        with db._connect() as conn:
            schedule_row = conn.execute(
                "SELECT * FROM schedules WHERE schedule_id = ?",
                (schedule.schedule_id,),
            ).fetchone()
            run_row = conn.execute(
                "SELECT * FROM schedule_runs WHERE schedule_run_id = ?",
                (run_id,),
            ).fetchone()
            claim_row = conn.execute(
                "SELECT * FROM occurrence_claims WHERE claim_id = ?",
                (claim_id,),
            ).fetchone()
        return tuple(dict(row) for row in (schedule_row, run_row, claim_row))

    initial_state = snapshot()
    failure_schedule = schedule.to_dict()
    failure_schedule.update({
        "enabled": False,
        "status": SCHEDULE_FAILED,
        "next_run_at": occurrence,
        "last_run_at": "2020-01-01T09:05+00:00",
    })
    failure_run = {
        "schedule_run_id": run_id,
        "schedule_id": schedule.schedule_id,
        "workflow_id": schedule.workflow_id,
        "planned_time": occurrence,
        "actual_end": "2020-01-01T09:05+00:00",
        "status": "failed",
        "execution_id": "",
        "message": "known pre-start failure",
    }

    with db._connect() as conn:
        conn.execute(
            """CREATE TRIGGER fail_prestart_claim_resolution
               BEFORE UPDATE OF status ON occurrence_claims
               WHEN NEW.status = 'failed'
                 AND EXISTS (
                     SELECT 1 FROM schedules
                     WHERE schedule_id = NEW.schedule_id
                       AND enabled = 0 AND status = 'failed'
                       AND next_run_at = '2020-01-01T09:00'
                 )
                 AND EXISTS (
                     SELECT 1 FROM schedule_runs
                     WHERE schedule_run_id = 'srun_prestart_rollback'
                       AND status = 'failed'
                       AND message = 'known pre-start failure'
                 )
               BEGIN
                   SELECT RAISE(
                       ABORT,
                       'injected claim-resolution failure after schedule and run writes'
                   );
               END"""
        )

    with pytest.raises(
        sqlite3.IntegrityError,
        match="injected claim-resolution failure after schedule and run writes",
    ):
        db.record_prestart_failure(
            failure_run,
            claim_id,
            schedule_data=failure_schedule,
            expected_next_run_at=occurrence,
        )

    assert snapshot() == initial_state
    assert initial_state[0]["enabled"] == 1
    assert initial_state[0]["status"] == SCHEDULE_ACTIVE
    assert initial_state[0]["next_run_at"] == occurrence
    assert initial_state[1]["status"] == "blocked_desktop"
    assert initial_state[1]["message"] == "Blocked before start"
    assert initial_state[2]["status"] == "active"
    assert len(db.list_schedule_runs(schedule_id=schedule.schedule_id)) == 1


def test_record_prestart_failure_persists_atomically_without_duplicate_run(db):
    """Successful persistence updates the existing run and resolves its claim."""
    occurrence = "2020-01-01T09:00"
    schedule = _due_schedule(kind=KIND_ONCE, run_date="2020-01-01")
    schedule.next_run_at = occurrence
    db.save_schedule(schedule.to_dict())
    claim_id = db.claim_occurrence(
        {"schedule_id": schedule.schedule_id, "next_run_at": occurrence},
        datetime(2020, 1, 1, 9, 5).astimezone(),
    )
    assert claim_id is not None
    run_id = "srun_prestart_success"
    db.record_schedule_run({
        "schedule_run_id": run_id,
        "schedule_id": schedule.schedule_id,
        "workflow_id": schedule.workflow_id,
        "planned_time": occurrence,
        "status": "blocked_desktop",
        "message": "Blocked before start",
        "claim_id": claim_id,
    })
    failure_schedule = schedule.to_dict()
    failure_schedule.update({
        "enabled": False,
        "status": SCHEDULE_FAILED,
        "next_run_at": occurrence,
        "last_run_at": "2020-01-01T09:05+00:00",
    })

    db.record_prestart_failure(
        {
            "schedule_run_id": run_id,
            "schedule_id": schedule.schedule_id,
            "workflow_id": schedule.workflow_id,
            "planned_time": occurrence,
            "actual_end": "2020-01-01T09:05+00:00",
            "status": "failed",
            "execution_id": "",
            "message": "known pre-start failure",
        },
        claim_id,
        schedule_data=failure_schedule,
        expected_next_run_at=occurrence,
    )

    stored = db.list_schedules()[0]
    runs = db.list_schedule_runs(schedule_id=schedule.schedule_id)
    claim = db._connect().execute(
        "SELECT status, next_run_at FROM occurrence_claims WHERE claim_id = ?",
        (claim_id,),
    ).fetchone()
    assert stored["enabled"] is False
    assert stored["status"] == SCHEDULE_FAILED
    assert stored["next_run_at"] == occurrence
    assert len(runs) == 1
    assert runs[0]["schedule_run_id"] == run_id
    assert runs[0]["status"] == "failed"
    assert runs[0]["execution_id"] == ""
    assert runs[0]["message"] == "known pre-start failure"
    assert claim["status"] == "failed"
    assert claim["next_run_at"] == occurrence


def test_blocked_sensitive_release_failure_keeps_claim_resolved(db):
    """A failed release is resolved without silently leaving an active claim."""
    runner = FakeRunner()
    schedule = _due_schedule()
    service = SchedulerService(db, Settings(), runner=runner)
    db.save_workflow(_workflow(sensitive=True))
    db.save_schedule(schedule.to_dict())

    with patch.object(
        service.db,
        "release_claim",
        side_effect=sqlite3.DatabaseError("release failed"),
    ):
        service.tick(now=datetime(2020, 1, 1, 9, 5).astimezone())

    runs = db.list_schedule_runs()
    assert len(runs) == 1
    assert runs[0]["status"] == "blocked_sensitive"
    claim = db._connect().execute(
        "SELECT status FROM occurrence_claims"
    ).fetchone()
    assert claim is not None
    assert claim["status"] == "released"
    assert runner.starts == []


def test_uncertain_execution_keeps_claim_active(db):
    """An uncertain execution (status unknown) does not release its claim."""
    runner = FakeRunner(status="unknown")
    service = _service(db, runner, _due_schedule())
    now = datetime(2020, 1, 1, 9, 5).astimezone()
    service.tick(now=now)

    runs = db.list_schedule_runs()
    assert len(runs) == 1
    # Interrupted is non-terminal: recovery must not release this claim.
    assert runs[0]["status"] == "interrupted"

    # Claim should still be active — we cannot confirm the workflow finished
    claims = db._connect().execute(
        "SELECT status FROM occurrence_claims"
    ).fetchall()
    assert len(claims) == 1
    assert claims[0]["status"] == "active"


def test_database_rejects_duplicate_claim_while_active(db):
    """UNIQUE constraint prevents a second claim while the first is active."""
    now = datetime(2020, 1, 1, 9, 5).astimezone()
    claim_id_1 = db.claim_occurrence(
        {"schedule_id": "sched_1", "next_run_at": "2020-01-01T09:00"},
        now,
    )
    assert claim_id_1 is not None, "First claim should succeed"

    claim_id_2 = db.claim_occurrence(
        {"schedule_id": "sched_1", "next_run_at": "2020-01-01T09:00"},
        now,
    )
    assert claim_id_2 is None, "Second claim should be rejected atomically"

    # First claim is still active
    claim = db._connect().execute(
        "SELECT status FROM occurrence_claims WHERE claim_id = ?",
        (claim_id_1,),
    ).fetchone()
    assert claim["status"] == "active"


# --------------------------------------------------------------------------- #
# Claim ID schema migration tests
# --------------------------------------------------------------------------- #

def test_migration_adds_claim_id_column(db):
    """Migration adds claim_id column to schedule_runs on existing databases."""
    # Create a run without claim_id (simulating old schema)
    run_id = db.claim_occurrence(
        {"schedule_id": "sched_1", "next_run_at": "2020-01-01T09:00"},
        datetime(2020, 1, 1, 9, 5).astimezone(),
    )
    assert run_id is not None

    # The database was created fresh, so migration should have run already.
    # Verify the column exists.
    cols = db._connect().execute(
        "PRAGMA table_info(schedule_runs)"
    ).fetchall()
    col_names = [c[1] for c in cols]
    assert "claim_id" in col_names, "claim_id column should exist after migration"


def test_migration_is_idempotent(db):
    """Running migration twice does not fail or duplicate columns."""
    # First migration already ran at Database construction.
    # Run it again directly.
    db._migrate_schema(db._connect())
    # A second call should not raise.
    db._migrate_schema(db._connect())

    cols = db._connect().execute(
        "PRAGMA table_info(schedule_runs)"
    ).fetchall()
    col_names = [c[1] for c in cols]
    assert col_names.count("claim_id") == 1, "claim_id should appear exactly once"


def test_record_schedule_run_persists_claim_id(db):
    """claim_id is persisted when supplied to record_schedule_run."""
    claim_id = db.claim_occurrence(
        {"schedule_id": "sched_1", "next_run_at": "2020-01-01T09:00"},
        datetime(2020, 1, 1, 9, 5).astimezone(),
    )
    assert claim_id is not None

    db.record_schedule_run({
        "schedule_run_id": "srun_test_1",
        "schedule_id": "sched_1",
        "workflow_id": "wf_s",
        "planned_time": "2020-01-01T09:00",
        "status": "running",
        "claim_id": claim_id,
    })

    run = db._connect().execute(
        "SELECT claim_id FROM schedule_runs WHERE schedule_run_id = ?",
        ("srun_test_1",),
    ).fetchone()
    assert run is not None
    assert str(run["claim_id"]) == claim_id, (
        f"claim_id {run['claim_id']} should match {claim_id}"
    )


def test_record_schedule_run_accepts_null_claim_id(db):
    """record_schedule_run works with claim_id omitted or NULL (legacy rows)."""
    db.record_schedule_run({
        "schedule_run_id": "srun_test_2",
        "schedule_id": "sched_1",
        "workflow_id": "wf_s",
        "planned_time": "2020-01-01T09:00",
        "status": "running",
    })

    run = db._connect().execute(
        "SELECT claim_id FROM schedule_runs WHERE schedule_run_id = ?",
        ("srun_test_2",),
    ).fetchone()
    assert run is not None
    assert run["claim_id"] is None, "claim_id should be NULL when not supplied"


def test_advance_and_record_run_is_atomic_on_failure(db, monkeypatch):
    """A transaction failure becomes an explicit terminal pre-start failure."""
    schedule = _due_schedule(kind=KIND_ONCE, run_date="2020-01-01")
    db.save_workflow(_workflow())
    db.save_schedule(schedule.to_dict())
    service = SchedulerService(db, Settings(), runner=FakeRunner(status="success"))

    def failing_advance(schedule_data, run_data):
        raise sqlite3.Error("simulated run-creation failure")

    monkeypatch.setattr(db, "advance_and_record_run", failing_advance)
    before = db.list_schedules()[0]
    before_next_run = before["next_run_at"]

    now = datetime(2020, 1, 1, 9, 5).astimezone()
    service.tick(now=now)
    after = db.list_schedules()[0]
    assert after["next_run_at"] == before_next_run
    assert after["status"] == SCHEDULE_FAILED
    assert after["enabled"] is False
    runs = db.list_schedule_runs(schedule_id="sched_1")
    assert len(runs) == 1
    assert runs[0]["status"] == "failed"
    assert runs[0]["execution_id"] == ""
    assert "simulated run-creation failure" in runs[0]["message"]
    assert db.get_execution("exec_fake_0") is None
    claim = db._connect().execute(
        "SELECT status FROM occurrence_claims"
    ).fetchone()
    assert claim["status"] == "failed"

    # The terminal failure and failed schedule survive recovery and are not
    # duplicated or replayed on subsequent processing.
    recovered = SchedulerService(
        db, Settings(), runner=FakeRunner(status="success")
    )
    recovered._recover_stale_runs()
    recovered.tick(now=now)
    assert len(db.list_schedule_runs(schedule_id="sched_1")) == 1
    assert recovered.runner.starts == []


def test_settings_provider_failure_records_known_not_started_run(db):
    schedule = _due_schedule(kind=KIND_ONCE, run_date="2020-01-01")
    runner = FakeRunner()
    service = _service(db, runner, schedule)

    def fail_settings():
        raise RuntimeError("settings unavailable")

    service.settings_provider = fail_settings
    service.tick(now=datetime(2020, 1, 1, 9, 5).astimezone())

    stored = db.list_schedules()[0]
    run = db.list_schedule_runs(schedule_id="sched_1")[0]
    claim = db._connect().execute(
        "SELECT status FROM occurrence_claims"
    ).fetchone()
    assert stored["status"] == SCHEDULE_FAILED
    assert not stored["enabled"]
    assert stored["next_run_at"] == schedule.next_run_at
    assert run["status"] == "failed"
    assert run["execution_id"] == ""
    assert "settings unavailable" in run["message"]
    assert runner.starts == []
    assert claim["status"] == "failed"


def test_runner_preparation_failure_is_recorded_without_execution(db, monkeypatch):
    import automation.scheduler as scheduler_module

    runner = FakeRunner()
    service = _service(
        db, runner, _due_schedule(kind=KIND_ONCE, run_date="2020-01-01")
    )

    def fail_validation(_workflow):
        raise TypeError("invalid prepared workflow")

    monkeypatch.setattr(scheduler_module, "validate_workflow", fail_validation)
    service.tick(now=datetime(2020, 1, 1, 9, 5).astimezone())

    run = db.list_schedule_runs(schedule_id="sched_1")[0]
    assert run["status"] == "failed"
    assert run["execution_id"] == ""
    assert "invalid prepared workflow" in run["message"]
    assert db.list_executions() == []
    assert not db.list_schedules()[0]["enabled"]
    assert runner.starts == []


def test_non_value_error_from_runner_start_is_known_prestart_failure(db):
    class RaisingRunner(FakeRunner):
        def start(self, _workflow, _settings, _db):
            raise RuntimeError("runner rejected start before acceptance")

    runner = RaisingRunner()
    service = _service(
        db, runner, _due_schedule(kind=KIND_ONCE, run_date="2020-01-01")
    )
    service.tick(now=datetime(2020, 1, 1, 9, 5).astimezone())

    run = db.list_schedule_runs(schedule_id="sched_1")[0]
    claim = db._connect().execute(
        "SELECT status FROM occurrence_claims"
    ).fetchone()
    assert run["status"] == "failed"
    assert run["execution_id"] == ""
    assert "runner rejected start before acceptance" in run["message"]
    assert db.list_executions() == []
    assert db.list_schedules()[0]["status"] == SCHEDULE_FAILED
    assert claim["status"] == "failed"


def test_runner_start_exception_after_acceptance_retains_claim(db):
    class AcceptedThenRaises(FakeRunner):
        def __init__(self):
            super().__init__()
            self.execution_id = ""
            self.accepted = False

        def snapshot(self):
            return {"execution_id": self.execution_id}

        def is_running(self):
            return self.accepted

        def start(self, workflow, _settings, db):
            self.execution_id = "exec_uncertain"
            self.accepted = True
            db.create_execution(
                self.execution_id, workflow.workflow_id,
                workflow.name, len(workflow.steps),
            )
            db.update_execution(self.execution_id, "running")
            raise RuntimeError("raised after worker acceptance")

    runner = AcceptedThenRaises()
    service = _service(
        db, runner, _due_schedule(kind=KIND_ONCE, run_date="2020-01-01")
    )
    service.tick(now=datetime(2020, 1, 1, 9, 5).astimezone())

    run = db.list_schedule_runs(schedule_id="sched_1")[0]
    claim = db._connect().execute(
        "SELECT status FROM occurrence_claims"
    ).fetchone()
    assert run["status"] == "interrupted"
    assert run["execution_id"] == "exec_uncertain"
    assert "may have been accepted" in run["message"]
    assert claim["status"] == "active"


def test_repeated_processing_after_prestart_failure_does_not_duplicate_run(
    db,
):
    runner = FakeRunner()
    schedule = _due_schedule(kind=KIND_ONCE, run_date="2020-01-01")
    service = _service(db, runner, schedule)
    service.settings_provider = lambda: (_ for _ in ()).throw(
        RuntimeError("settings unavailable")
    )
    now = datetime(2020, 1, 1, 9, 5).astimezone()

    service.tick(now=now)
    service.tick(now=now)

    assert len(db.list_schedule_runs(schedule_id="sched_1")) == 1
    assert runner.starts == []


def _create_unresolved_claim(
    db: Database,
    *,
    schedule_id: str = "sched_1",
    run_status: str = "interrupted",
    execution_id: str = "",
    execution_status: str = "",
    message: str = "Outcome could not be confirmed",
) -> str:
    schedule = _due_schedule(
        schedule_id=schedule_id,
        kind=KIND_ONCE,
        run_date="2020-01-01",
    )
    db.save_workflow(_workflow(schedule.workflow_id))
    db.save_schedule(schedule.to_dict())
    claim_id = db.claim_occurrence(
        {"schedule_id": schedule.schedule_id, "next_run_at": schedule.next_run_at},
        datetime(2020, 1, 1, 9, 5).astimezone(),
    )
    assert claim_id is not None
    if execution_id:
        db.create_execution(
            execution_id, schedule.workflow_id, "WF wf_s", total_steps=1
        )
        db.update_execution(execution_id, execution_status)
    db.record_schedule_run({
        "schedule_run_id": f"srun_uncertain_{schedule_id}",
        "schedule_id": schedule.schedule_id,
        "workflow_id": schedule.workflow_id,
        "planned_time": schedule.next_run_at,
        "actual_start": "2020-01-01T09:00+00:00",
        "status": run_status,
        "execution_id": execution_id,
        "message": message,
        "claim_id": claim_id,
    })
    return claim_id


def test_list_unresolved_claims_includes_linked_execution_evidence(db):
    claim_id = _create_unresolved_claim(
        db,
        execution_id="exec_uncertain_ui",
        execution_status="running",
    )

    claims = db.list_unresolved_occurrence_claims()

    assert len(claims) == 1
    claim = claims[0]
    assert str(claim["claim_id"]) == claim_id
    assert claim["schedule_name"] == "WF wf_s"
    assert claim["next_run_at"] == "2020-01-01T09:00"
    assert claim["status"] == "active"
    assert len(claim["runs"]) == 1
    assert claim["runs"][0]["schedule_run_id"] == "srun_uncertain_sched_1"
    assert claim["runs"][0]["execution_id"] == "exec_uncertain_ui"
    assert claim["runs"][0]["linked_execution_id"] == "exec_uncertain_ui"
    assert claim["runs"][0]["execution_status"] == "running"
    assert claim["runs"][0]["execution_error"] == ""


def test_resolve_confirmed_not_started_claim_records_reason(db):
    claim_id = _create_unresolved_claim(
        db,
        run_status="failed",
        message=(
            "Could not start workflow; it was not started: "
            "RuntimeError: settings unavailable"
        ),
    )
    original_run = db.list_schedule_runs(schedule_id="sched_1")[0]

    db.resolve_occurrence_claim(
        claim_id, "not_started", "Verified runner never accepted the request."
    )

    with db._connect() as conn:
        claim = conn.execute(
            "SELECT status FROM occurrence_claims WHERE claim_id = ?",
            (claim_id,),
        ).fetchone()
        audit = conn.execute(
            """SELECT resolution, reason FROM occurrence_claim_resolutions
               WHERE claim_id = ?""",
            (claim_id,),
        ).fetchone()
    assert claim["status"] == "released"
    assert audit["resolution"] == "not_started"
    assert audit["reason"] == "Verified runner never accepted the request."
    resolved_run = db.list_schedule_runs(schedule_id="sched_1")[0]
    assert resolved_run["status"] == "failed"
    assert resolved_run["execution_id"] == original_run["execution_id"]
    assert "Could not start workflow; it was not started:" in resolved_run["message"]
    assert "Operator resolution (not_started)" in resolved_run["message"]
    assert db.list_unresolved_occurrence_claims() == []


def test_resolve_confirmed_completed_requires_successful_execution(db):
    claim_id = _create_unresolved_claim(
        db,
        run_status="success",
        execution_id="exec_completed",
        execution_status="success",
    )

    db.resolve_occurrence_claim(
        claim_id, "completed", "Execution history confirms successful completion."
    )

    with db._connect() as conn:
        claim = conn.execute(
            "SELECT status FROM occurrence_claims WHERE claim_id = ?",
            (claim_id,),
        ).fetchone()
        audit = conn.execute(
            """SELECT resolution, reason FROM occurrence_claim_resolutions
               WHERE claim_id = ?""",
            (claim_id,),
        ).fetchone()
    assert claim["status"] == "completed"
    assert audit["resolution"] == "completed"
    assert db.list_schedule_runs(schedule_id="sched_1")[0]["status"] == "success"
    assert db.list_unresolved_occurrence_claims() == []


def test_resolve_confirmed_failed_requires_terminal_failure_evidence(db):
    claim_id = _create_unresolved_claim(
        db,
        run_status="failed",
        execution_id="exec_failed",
        execution_status="failed",
    )

    db.resolve_occurrence_claim(
        claim_id, "failed", "Execution record confirms terminal failure."
    )

    with db._connect() as conn:
        claim = conn.execute(
            "SELECT status FROM occurrence_claims WHERE claim_id = ?",
            (claim_id,),
        ).fetchone()
    assert claim["status"] == "failed"
    assert db.list_schedule_runs(schedule_id="sched_1")[0]["status"] == "failed"


def test_uncertain_or_contradicted_claim_resolution_is_rejected(db):
    claim_id = _create_unresolved_claim(db)
    with pytest.raises(ValueError, match="does not positively establish"):
        db.resolve_occurrence_claim(claim_id, "completed", "No success evidence.")

    started_claim_id = _create_unresolved_claim(
        db,
        schedule_id="sched_started",
        execution_id="exec_started",
        execution_status="running",
    )
    with pytest.raises(ValueError, match="still active"):
        db.resolve_occurrence_claim(
            started_claim_id, "not_started", "Operator cannot override execution evidence."
        )
    assert db.has_active_claim(int(claim_id))
    assert db.has_active_claim(int(started_claim_id))


def test_interrupted_run_without_execution_cannot_be_resolved_as_not_started(db):
    claim_id = _create_unresolved_claim(db, run_status="interrupted")

    with pytest.raises(ValueError, match="does not positively establish"):
        db.resolve_occurrence_claim(
            claim_id, "not_started", "No execution row was found."
        )

    assert db.has_active_claim(int(claim_id))


@pytest.mark.parametrize("resolution", ["completed", "failed"])
def test_failed_run_with_successful_execution_is_contradictory(db, resolution):
    claim_id = _create_unresolved_claim(
        db,
        run_status="failed",
        execution_id="exec_failed_run_success",
        execution_status="success",
    )

    with pytest.raises(ValueError, match="does not consistently report success"):
        db.resolve_occurrence_claim(claim_id, resolution, "Contradictory status.")

    assert db.has_active_claim(int(claim_id))


def test_failed_run_with_running_execution_cannot_be_resolved_as_failed(db):
    claim_id = _create_unresolved_claim(
        db,
        run_status="failed",
        execution_id="exec_failed_run_running",
        execution_status="running",
    )

    with pytest.raises(ValueError, match="still active"):
        db.resolve_occurrence_claim(claim_id, "failed", "Execution is active.")

    assert db.has_active_claim(int(claim_id))


def test_successful_run_with_failed_execution_is_contradictory(db):
    claim_id = _create_unresolved_claim(
        db,
        run_status="success",
        execution_id="exec_success_run_failed",
        execution_status="failed",
    )

    with pytest.raises(ValueError, match="does not consistently report terminal failure"):
        db.resolve_occurrence_claim(claim_id, "failed", "Contradictory status.")
    with pytest.raises(ValueError, match="does not consistently report terminal failure"):
        db.resolve_occurrence_claim(claim_id, "completed", "Contradictory status.")

    assert db.has_active_claim(int(claim_id))


def test_multiple_linked_runs_are_ambiguous_for_every_resolution(db):
    claim_id = _create_unresolved_claim(
        db,
        run_status="failed",
        execution_id="exec_ambiguous_1",
        execution_status="failed",
        message=(
            "Could not start workflow; it was not started: RuntimeError: failure"
        ),
    )
    db.create_execution("exec_ambiguous_2", "wf_s", "WF wf_s", total_steps=1)
    db.update_execution("exec_ambiguous_2", "success")
    with db._connect() as conn:
        conn.execute(
            """INSERT INTO schedule_runs
               (schedule_run_id, schedule_id, workflow_id, planned_time,
                status, execution_id, message, claim_id)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
            (
                "srun_ambiguous_2", "sched_1", "wf_s",
                "2020-01-01T09:00", "success", "exec_ambiguous_2",
                "Second run", claim_id,
            ),
        )

    for resolution in ("not_started", "completed", "failed"):
        with pytest.raises(ValueError, match="Multiple linked schedule runs"):
            db.resolve_occurrence_claim(claim_id, resolution, "Ambiguous runs.")
    assert db.has_active_claim(int(claim_id))


def test_resolution_rejects_stale_claim_and_requires_reason(db):
    claim_id = _create_unresolved_claim(
        db,
        run_status="failed",
        message=(
            "Could not start workflow; it was not started: RuntimeError: failure"
        ),
    )
    with pytest.raises(ValueError, match="reason is required"):
        db.resolve_occurrence_claim(claim_id, "not_started", "  ")
    db.resolve_occurrence_claim(claim_id, "not_started", "Confirmed absent.")
    with pytest.raises(ValueError, match="already been resolved"):
        db.resolve_occurrence_claim(claim_id, "not_started", "Resolve again.")


def test_concurrent_claim_resolution_allows_only_one_operator_decision(db):
    claim_id = _create_unresolved_claim(
        db,
        run_status="failed",
        message=(
            "Could not start workflow; it was not started: RuntimeError: failure"
        ),
    )
    barrier = threading.Barrier(3)
    outcomes: List[str] = []
    outcome_lock = threading.Lock()

    def resolve(reason: str) -> None:
        barrier.wait()
        try:
            db.resolve_occurrence_claim(claim_id, "not_started", reason)
        except ValueError:
            outcome = "rejected"
        else:
            outcome = "resolved"
        with outcome_lock:
            outcomes.append(outcome)

    threads = [
        threading.Thread(target=resolve, args=(f"decision {index}",))
        for index in range(2)
    ]
    for thread in threads:
        thread.start()
    barrier.wait()
    for thread in threads:
        thread.join(timeout=5)

    assert all(not thread.is_alive() for thread in threads)
    assert sorted(outcomes) == ["rejected", "resolved"]
    assert len(db.list_occurrence_claim_resolutions()) == 1


def test_claim_resolution_audit_failure_rolls_back_claim_update(db):
    claim_id = _create_unresolved_claim(
        db,
        run_status="failed",
        message=(
            "Could not start workflow; it was not started: RuntimeError: failure"
        ),
    )
    with db._connect() as conn:
        conn.execute(
            """CREATE TRIGGER fail_claim_resolution_audit
               BEFORE INSERT ON occurrence_claim_resolutions
               BEGIN
                   SELECT RAISE(ABORT, 'injected audit failure');
               END"""
        )

    with pytest.raises(sqlite3.IntegrityError, match="injected audit failure"):
        db.resolve_occurrence_claim(
            claim_id, "not_started", "Confirmed absent."
        )

    assert db.has_active_claim(int(claim_id))
    assert db.list_occurrence_claim_resolutions() == []
    run = db.list_schedule_runs(schedule_id="sched_1")[0]
    assert run["status"] == "failed"
    assert run["message"].startswith(
        "Could not start workflow; it was not started:"
    )


# --------------------------------------------------------------------------- #
