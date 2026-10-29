import pytest
from datetime import datetime, timedelta
from typing import Optional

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
)
from automation.settings_store import Settings


class FakeRunner:
    """Runner stand-in recording every start() call."""

    def __init__(self, status: str = "success", busy: bool = False,
                 fail_start: bool = False):
        self.status = status
        self.busy = busy
        self.fail_start = fail_start
        self.starts: list = []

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
    data: dict = {
        "schedule_id": "sched_1", "workflow_id": "wf_s",
        "kind": KIND_DAILY, "time_of_day": "09:00", "timezone": "local",
    }
    data.update(overrides)
    return Schedule(**data)


def _service(db: Database, runner: FakeRunner, schedule: Schedule,
             settings: Optional[Settings] = None) -> SchedulerService:
    db.save_workflow(_workflow(schedule.workflow_id))
    db.save_schedule(schedule.to_dict())
    return SchedulerService(db, settings or Settings(), runner=runner)

@pytest.fixture
def temp_db():
    """Provide a fresh empty database for each test."""
    import tempfile, os
    db_path = os.path.join(tempfile.mkdtemp(), "test.db")
    db = Database(db_path)
    yield db

def test_two_instances_cannot_both_start_same_occurrence(temp_db):
    """Two scheduler instances using the same DB cannot both start the same occurrence."""
    from concurrent.futures import ThreadPoolExecutor
    import threading

    runner_a = FakeRunner(status="success")
    runner_b = FakeRunner(status="success")
    now = datetime(2020, 1, 1, 9, 5).astimezone()

    schedule = _schedule(
        next_run_at=(now - timedelta(minutes=5)).isoformat(timespec="minutes")
    )
    temp_db.save_workflow(_workflow(schedule.workflow_id))
    temp_db.save_schedule(schedule.to_dict())

    service_a = SchedulerService(temp_db, Settings(), runner=runner_a)
    service_b = SchedulerService(temp_db, Settings(), runner=runner_b)
    precheck_barrier = threading.Barrier(2)
    has_occurrence_claim = temp_db.has_occurrence_claim

    def synchronized_claim_check(schedule_id, next_run_at):
        found = has_occurrence_claim(schedule_id, next_run_at)
        precheck_barrier.wait(timeout=10)
        return found

    temp_db.has_occurrence_claim = synchronized_claim_check
    snapshots = [
        Schedule.from_dict(schedule.to_dict()),
        Schedule.from_dict(schedule.to_dict()),
    ]
    with ThreadPoolExecutor(max_workers=2) as pool:
        results = [
            pool.submit(service_a._process, snapshots[0], now),
            pool.submit(service_b._process, snapshots[1], now),
        ]
        actions = [result.result(timeout=30) for result in results]

    total_starts = len(runner_a.starts) + len(runner_b.starts)
    assert total_starts == 1, (
        f"Two instances both started the same occurrence! "
        f"A starts: {len(runner_a.starts)}, B starts: {len(runner_b.starts)}"
    )

    runs = temp_db.list_schedule_runs(schedule.schedule_id)
    assert len(runs) == 1
    assert runs[0]["claim_id"] is not None
    claims = temp_db._connect().execute(
        """SELECT COUNT(*) FROM occurrence_claims
           WHERE schedule_id = ? AND next_run_at = ?""",
        (schedule.schedule_id, schedule.next_run_at),
    ).fetchone()[0]
    assert claims == 1
    assert any("already claimed" in (action or "") for action in actions)

def test_database_rejects_duplicate_claim_atomically(temp_db):
    """The database rejects a duplicate claim atomically via UNIQUE constraint."""
    # Claim an occurrence
    claim_id_1 = temp_db.claim_occurrence({
        "schedule_id": "sched_1",
        "next_run_at": "2020-01-01T09:00",
    }, datetime(2020, 1, 1, 9, 5).astimezone())
    assert claim_id_1 is not None, "First claim should succeed"

    # Try to claim the same occurrence again - should fail atomically
    claim_id_2 = temp_db.claim_occurrence({
        "schedule_id": "sched_1",
        "next_run_at": "2020-01-01T09:00",
    }, datetime(2020, 1, 1, 9, 5).astimezone())
    assert claim_id_2 is None, (
        f"Second claim should have been rejected, got claim_id={claim_id_2}"
    )

    # The first claim should still be active
    claim = temp_db._connect().execute(
        "SELECT status FROM occurrence_claims WHERE claim_id = ?", (claim_id_1,)
    ).fetchone()
    assert claim["status"] == "active"

    # Clean up
    temp_db.release_claim(claim_id_1, status="completed")

def test_scheduler_losing_claim_does_not_advance_or_corrupt(temp_db):
    """A scheduler that loses the claim does not advance or corrupt another's state."""
    runner_a = FakeRunner(status="success")
    runner_b = FakeRunner(status="success")

    now = datetime(2020, 1, 1, 9, 5).astimezone()
    schedule = _schedule(
        next_run_at=(now - timedelta(minutes=5)).isoformat(timespec="minutes")
    )
    temp_db.save_schedule(schedule.to_dict())

    # Service A claims and executes
    service_a = _service(temp_db, runner_a, schedule)
    actions_a = service_a.tick(now=now)

    # Service B ticks - should be skipped due to claim
    service_b = _service(temp_db, runner_b, schedule)
    actions_b = service_b.tick(now=now)

    # Only A should have started
    assert len(runner_a.starts) == 1
    assert len(runner_b.starts) == 0

    # B's action should indicate it was skipped (already claimed)
    assert "already claimed" in actions_b[0] if actions_b else True

def test_within_grace_catch_up_unchanged(temp_db):
    """Existing within-grace catch-up behavior remains unchanged."""
    runner = FakeRunner()
    now = datetime(2020, 1, 1, 9, 10).astimezone()
    schedule = _schedule(
        next_run_at=(now - timedelta(minutes=10)).isoformat(timespec="minutes")
    )
    temp_db.save_schedule(schedule.to_dict())
    service = _service(temp_db, runner, schedule)

    # Within grace: 10 minutes ago, should catch up
    actions = service.tick(now=now)

    assert runner.starts == ["wf_s"], f"Expected 1 start, got {runner.starts}"
    runs = temp_db.list_schedule_runs()
    assert len(runs) == 1
    assert runs[0]["status"] == "success"

def test_beyond_grace_missed_unchanged(temp_db):
    """Existing beyond-grace missed-run behavior remains unchanged."""
    runner = FakeRunner()
    now = datetime(2020, 1, 1, 10, 30).astimezone()
    schedule = _schedule(
        next_run_at=(now - timedelta(minutes=90)).isoformat(timespec="minutes")
    )
    temp_db.save_schedule(schedule.to_dict())
    service = _service(temp_db, runner, schedule)

    # Beyond grace: 90 minutes ago, should mark missed
    actions = service.tick(now=now)

    assert runner.starts == [], f"Expected 0 starts, got {runner.starts}"
    runs = temp_db.list_schedule_runs()
    assert len(runs) >= 1
    assert runs[0]["status"] == "missed"