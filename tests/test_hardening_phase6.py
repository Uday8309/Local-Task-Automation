"""Phase 6 hardening regressions: lifecycle + scheduler + security."""

from __future__ import annotations

import threading
import time

from datetime import datetime, timedelta
from typing import Generator

import pytest
from typing import Generator

import automation.runner as runner_mod
from automation import builder as B
from automation.database import Database
from automation.logging_service import ExecutionLogger
from automation.models import Step, Workflow
from automation.parser import parse_documentation
from automation.runner import WorkflowRunner
from automation.scheduler import (
    SCHEDULE_ACTIVE,
    SCHEDULE_DISABLED,
    SchedulerService,
    new_id,
)
from automation.settings_store import Settings
from automation.validator import validate_workflow
from tests.local_site import LocalSite


@pytest.fixture(scope="module")
def hsite() -> Generator[LocalSite, None, None]:
    instance = LocalSite.start()
    yield instance
    instance.stop()


@pytest.fixture()
def he2e(settings: Settings, allowed_dir) -> Settings:
    settings.headless = True
    settings.timeout_seconds = 10
    settings.workflow_timeout_seconds = 120
    settings.capture_screenshots = True
    settings.allowed_directories = [str(allowed_dir)]
    return settings


def _approve_sensitive(
    state, approve: bool = True, timeout: float = 10.0
) -> None:
    import time

    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        snapshot = state.snapshot()
        if snapshot["status"] == "awaiting_approval":
            assert state.give_approval(
                snapshot["execution_id"],
                snapshot["approval_request_id"],
                approve,
            )
            return
        time.sleep(0.05)

    snapshot = state.snapshot()
    if snapshot["status"] == "awaiting_approval":
        assert state.give_approval(
            snapshot["execution_id"],
            snapshot["approval_request_id"],
            approve,
        )
        return
    pytest.fail(
        "Runner did not request sensitive-step approval within "
        f"{timeout:.1f}s (status={snapshot['status']!r}, "
        f"step={snapshot['awaiting_step_id']!r})."
    )


def test_lifecycle_doc_to_builder_edit_to_execution(
    hsite: LocalSite, he2e: Settings, db: Database, allowed_dir
) -> None:
    docs = (
        "Lifecycle check\n"
        f"Open the website {hsite.url('/form')}\n"
        "Verify that the page contains Order form\n"
        'Enter "Ada Lovelace" into the Full name field\n'
        "Select blue from the Color\n"
        "Check the I agree to the terms\n"
        'Click the "Place order" button\n'
        "Verify that the page contains Order confirmed\n"
    )
    parsed = parse_documentation("Lifecycle", "e2e", docs)
    assert not parsed.has_blocking_issues
    assert validate_workflow(parsed.workflow) == []
    db.save_workflow(parsed.workflow)

    rows = B.rows_from_steps(parsed.workflow.steps)
    rows[2]["description"] = "Edited in the visual builder"
    edited = B.workflow_from_rows(
        rows, workflow_id=parsed.workflow.workflow_id,
        name=parsed.workflow.name,
        description=parsed.workflow.description,
        created_at=parsed.workflow.created_at)
    assert validate_workflow(edited) == []
    db.save_workflow(edited)
    assert len(db.list_workflows()) == 1  # no duplicate fork

    stored = db.get_workflow(parsed.workflow.workflow_id)
    assert stored.created_at == parsed.workflow.created_at
    assert stored.steps[2].description == "Edited in the visual builder"

    execution_id = new_id("exec_")
    state = runner_mod.RunState(execution_id, stored)
    logger = ExecutionLogger(execution_id, he2e.logs_dir,
                             save_to_file=False)
    logger.on_line = state.append_log
    db.create_execution(execution_id, stored.workflow_id, stored.name,
                        len(stored.steps))
    runner = WorkflowRunner(stored, he2e, db, state, logger)
    run_result: list[str] = []
    import threading

    run_thread = threading.Thread(
        target=lambda: run_result.append(runner.run()), daemon=True
    )
    run_thread.start()
    # The workflow includes several approval-gated browser actions.
    # Approve each distinct request as it is raised instead of acknowledging
    # only the first sensitive step.
    import time
    deadline = time.monotonic() + 130
    while run_thread.is_alive() and time.monotonic() < deadline:
        snapshot = state.snapshot()
        if snapshot["status"] == "awaiting_approval":
            assert state.give_approval(
                snapshot["execution_id"],
                snapshot["approval_request_id"],
                True,
            )
        run_thread.join(timeout=0.05)
    if run_thread.is_alive():
        runner.stop_event.set()
        snapshot = state.snapshot()
        if snapshot["status"] == "awaiting_approval":
            state.give_approval(
                snapshot["execution_id"],
                snapshot["approval_request_id"],
                False,
            )
        run_thread.join(timeout=10)
    assert not run_thread.is_alive(), "Workflow runner did not finish in time."
    assert run_result, "Workflow runner exited without returning a status."
    status = run_result[0]
    assert status == "success"
    record = db.get_execution(execution_id)
    assert record["status"] == "success"
    history = db.list_executions(limit=10)
    assert any(h["execution_id"] == execution_id for h in history)


def _wf(workflow_id: str = "wf_h") -> Workflow:
    return Workflow(workflow_id=workflow_id, name="hardening", steps=[
        Step(step_id="s1", action="verify_text", value="hi"),
    ])


class _FakeRunner:
    def __init__(self) -> None:
        self.starts: list = []
        self.running = False

    def is_running(self) -> bool:
        return self.running

    def start(self, workflow, settings, db) -> str:
        execution_id = "exec_%d" % len(self.starts)
        db.create_execution(execution_id, workflow.workflow_id,
                            workflow.name, len(workflow.steps))
        db.update_execution(execution_id, "success", finished_at="t",
                            summary="ok")
        self.starts.append(workflow.workflow_id)
        return execution_id


def _hservice(db, settings, runner) -> SchedulerService:
    return SchedulerService(db, settings, runner=runner)


def _hschedule(schedule_id: str, workflow_id: str,
               next_run_at: str) -> dict:
    return {
        "schedule_id": schedule_id, "workflow_id": workflow_id,
        "kind": "daily", "time_of_day": next_run_at[11:16],
        "timezone": "local", "enabled": True,
        "status": SCHEDULE_ACTIVE, "next_run_at": next_run_at,
    }


def test_scheduler_claim_before_run_prevents_duplicates(db, settings) -> None:
    wf = _wf()
    db.save_workflow(wf)
    now = datetime.now().astimezone()
    past = (now - timedelta(minutes=1)).isoformat(timespec="minutes")
    db.save_schedule(_hschedule("sch_dup", wf.workflow_id, past))
    svc = _hservice(db, settings, _FakeRunner())

    svc.tick(now=now)
    assert len(db.list_schedule_runs("sch_dup")) == 1
    svc.tick(now=now)  # same minute: must not claim a second run
    assert len(db.list_schedule_runs("sch_dup")) == 1
    assert len(svc.runner.starts) == 1


def test_scheduler_recurring_keeps_firing_after_success(db, settings) -> None:
    wf = _wf()
    db.save_workflow(wf)
    now = datetime.now().astimezone()
    past = (now - timedelta(minutes=1)).isoformat(timespec="minutes")
    db.save_schedule(_hschedule("sch_recur", wf.workflow_id, past))
    svc = _hservice(db, settings, _FakeRunner())

    svc.tick(now=now)
    refreshed = [r for r in db.list_schedules()
                 if r["schedule_id"] == "sch_recur"][0]
    assert refreshed["status"] == SCHEDULE_ACTIVE
    nxt = datetime.fromisoformat(refreshed["next_run_at"])
    assert nxt > now - timedelta(minutes=1)


def test_e2e_values_never_persist_in_plain_text(hsite, he2e, db) -> None:
    secret = "s3cr3t-not-a-real-password"
    wf = Workflow(workflow_id="wf_red", name="redact", timeout=60, steps=[
        Step(step_id="s1", action="open_url", url=hsite.url("/form")),
        Step(step_id="s2", action="fill",
             target='role=textbox[name="Full name"]', value=secret,
             sensitive=True),
    ])
    assert validate_workflow(wf) == []
    execution_id = new_id("exec_")
    state = runner_mod.RunState(execution_id, wf)
    logger = ExecutionLogger(execution_id, he2e.logs_dir,
                             save_to_file=False)
    logger.on_line = state.append_log
    db.create_execution(execution_id, wf.workflow_id, wf.name,
                        len(wf.steps))
    runner = WorkflowRunner(wf, he2e, db, state, logger)
    run_result: list[str] = []
    import threading
    run_thread = threading.Thread(
        target=lambda: run_result.append(runner.run()), daemon=True
    )
    run_thread.start()
    _approve_sensitive(state, True)
    run_thread.join(timeout=30)
    assert not run_thread.is_alive(), "Sensitive value workflow did not finish."
    assert run_result and run_result[0] == "success"
    status = run_result[0]
    record = db.get_execution(execution_id)
    blob = " ".join(str(v) for v in record.values())
    assert secret not in blob
    snap = state.snapshot()
    assert secret not in " ".join(snap["log_lines"])




def test_scheduler_modified_workflow_runs_new_version(db, settings) -> None:
    """Editing a workflow after scheduling fires the *edited* version."""
    wf = _wf("wf_editme")
    db.save_workflow(wf)
    now = datetime.now().astimezone()
    past = (now - timedelta(minutes=1)).isoformat(timespec="minutes")
    db.save_schedule(_hschedule("sch_edit", wf.workflow_id, past))

    edited = _wf("wf_editme")
    edited.name = "WF wf_editme v2"
    db.save_workflow(edited)
    svc = _hservice(db, settings, _FakeRunner())
    svc.tick(now=now)
    assert svc.runner.starts == [wf.workflow_id]
    # The run recorded history; the execution row carries the edited name.
    execs = [e for e in db.list_executions()
             if e["workflow_id"] == wf.workflow_id]
    assert execs and execs[0]["workflow_name"] == "WF wf_editme v2"


def test_scheduler_deleted_workflow_records_failed_run(db, settings) -> None:
    """Deleting a scheduled workflow produces a truthful failed run row."""
    wf = _wf("wf_gone")
    db.save_workflow(wf)
    now = datetime.now().astimezone()
    past = (now - timedelta(minutes=1)).isoformat(timespec="minutes")
    db.save_schedule(_hschedule("sch_gone", wf.workflow_id, past))
    db.delete_workflow(wf.workflow_id)
    svc = _hservice(db, settings, _FakeRunner())
    actions = svc.tick(now=now)
    assert svc.runner.starts == []
    runs = db.list_schedule_runs("sch_gone")
    assert len(runs) == 1
    assert runs[0]["status"] == "failed"
    assert any("sch_gone" in a for a in actions)


def test_scheduler_failed_and_blocked_runs_recorded(db, settings) -> None:
    """Failed validation and sensitive blocks leave history rows."""
    bad = _wf("wf_bad")
    # Insert a deliberately invalid legacy row directly so the scheduler can
    # verify its defensive validation path; normal saves reject this workflow.
    bad.steps[0].action = "not_a_real_action"
    with db._connect() as conn:
        conn.execute(
            "INSERT INTO workflows (workflow_id, name, description, version, "
            "yaml_content, created_at, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?)",
            (bad.workflow_id, bad.name, bad.description, bad.version,
             bad.to_yaml(), bad.created_at, bad.updated_at),
        )
    locked = _wf("wf_locked")
    locked.steps[0].sensitive = True
    db.save_workflow(locked)
    now = datetime.now().astimezone()
    past = (now - timedelta(minutes=1)).isoformat(timespec="minutes")
    db.save_schedule(_hschedule("sch_bad", bad.workflow_id, past))
    db.save_schedule(_hschedule("sch_locked", locked.workflow_id, past))
    svc = _hservice(db, settings, _FakeRunner())
    svc.tick(now=now)
    assert svc.runner.starts == []
    statuses = {r["schedule_id"]: r["status"]
                for r in db.list_schedule_runs(limit=50)}
    assert statuses.get("sch_bad") == "failed"
    assert statuses.get("sch_locked") == "blocked_sensitive"
    stored = {r["schedule_id"]: r for r in db.list_schedules()}
    assert stored["sch_locked"]["status"] == SCHEDULE_DISABLED
