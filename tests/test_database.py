"""Tests for SQLite workflow storage and execution history."""

from __future__ import annotations

import sqlite3

import pytest

from automation.database import Database
from automation.models import Step, StepResult, Workflow


def _workflow(name: str = "My flow") -> Workflow:
    return Workflow(
        workflow_id="wf_abc",
        name=name,
        description="desc",
        steps=[Step(step_id="s1", action="open_url", url="https://example.com")],
    )


def test_save_and_get_workflow(db: Database):
    wf = _workflow()
    db.save_workflow(wf)
    loaded = db.get_workflow("wf_abc")
    assert loaded is not None
    assert loaded.name == "My flow"
    assert loaded.steps[0].action == "open_url"


def test_list_workflows(db: Database):
    db.save_workflow(_workflow("A"))
    wf_b = _workflow("B")
    wf_b.workflow_id = "wf_b"
    db.save_workflow(wf_b)
    names = {w.name for w in db.list_workflows()}
    assert names == {"A", "B"}


def test_update_workflow_overwrites(db: Database):
    wf = _workflow()
    db.save_workflow(wf)
    wf.description = "updated"
    db.save_workflow(wf)
    assert db.get_workflow("wf_abc").description == "updated"
    assert len(db.list_workflows()) == 1


def test_direct_save_rejects_unflagged_risky_workflow(db: Database):
    workflow = Workflow(
        workflow_id="wf_unflagged",
        name="Unflagged action",
        steps=[Step(step_id="s1", action="click", target="role=button")],
    )

    with pytest.raises(ValueError, match="sensitive"):
        db.save_workflow(workflow)

    assert db.get_workflow(workflow.workflow_id) is None


def test_invalid_workflow_update_does_not_modify_stored_workflow(db: Database):
    workflow = _workflow("Original")
    db.save_workflow(workflow)
    original = db.get_workflow(workflow.workflow_id)
    assert original is not None
    original_updated_at = original.updated_at

    workflow.name = "Invalid replacement"
    workflow.steps[0] = Step(
        step_id="s1", action="create_folder", target="new-folder", sensitive=False
    )
    with pytest.raises(ValueError, match="sensitive"):
        db.save_workflow(workflow)

    stored = db.get_workflow(workflow.workflow_id)
    assert stored is not None
    assert stored.name == "Original"
    assert stored.steps[0].action == "open_url"
    assert stored.updated_at == original_updated_at
    assert len(db.list_workflows()) == 1


def test_record_execution_and_steps(db: Database):
    db.save_workflow(_workflow())
    db.create_execution("exec_1", "wf_abc", "My flow", total_steps=2)
    db.record_step_result(
        "exec_1",
        StepResult(step_id="s1", action="open_url", description="open",
                   status="success", started_at="t0", finished_at="t1"),
    )
    db.record_step_result(
        "exec_1",
        StepResult(step_id="s2", action="click", description="click",
                   status="failed", started_at="t1", finished_at="t2",
                   error="element not found"),
    )
    db.update_execution("exec_1", "failed", finished_at="t2",
                        error="element not found", summary="1/2 steps succeeded")
    record = db.get_execution("exec_1")
    assert record["status"] == "failed"
    assert record["summary"] == "1/2 steps succeeded"
    steps = db.get_step_results("exec_1")
    assert [s["status"] for s in steps] == ["success", "failed"]
    assert steps[1]["error"] == "element not found"


def test_last_execution_and_stats(db: Database):
    db.save_workflow(_workflow())
    db.create_execution("e1", "wf_abc", "My flow", 1)
    db.update_execution("e1", "success", finished_at="x", summary="1/1")
    last = db.last_execution_for_workflow("wf_abc")
    assert last["execution_id"] == "e1"
    stats = db.stats()
    assert stats["total_workflows"] == 1
    assert stats["successful"] == 1
    assert stats["failed"] == 0


def test_delete_workflow_removes_history(db: Database):
    db.save_workflow(_workflow())
    db.create_execution("e1", "wf_abc", "My flow", 1)
    db.record_step_result("e1", StepResult(step_id="s1", action="open_url",
                                           description="", status="success"))
    db.delete_workflow("wf_abc")
    assert db.get_workflow("wf_abc") is None
    assert db.get_execution("e1") is None
    assert db.get_step_results("e1") == []


def test_delete_execution_history(db: Database):
    db.save_workflow(_workflow())
    db.create_execution("e1", "wf_abc", "My flow", 1)
    removed = db.delete_execution_history()
    assert removed == 1
    assert db.list_executions() == []
    assert db.get_workflow("wf_abc") is not None  # workflows survive


def test_workflow_yaml_mirror_written(db: Database, tmp_path):
    db.save_workflow(_workflow())
    files = list((tmp_path / "workflows").glob("*.yaml"))
    assert len(files) == 1
    assert "open_url" in files[0].read_text(encoding="utf-8")


def _leave_stale_execution(
    db: Database,
    execution_id: str,
    status: str,
    *,
    source: str = "manual",
    owner_pid: int = 99999999,
) -> None:
    db.create_execution(
        execution_id, "wf_crash", "Crash test", 1,
        execution_source=source,
    )
    with db._connect() as conn:
        conn.execute(
            "UPDATE executions SET status=?, owner_pid=? WHERE execution_id=?",
            (status, owner_pid, execution_id),
        )


@pytest.mark.parametrize("initial_status", ["pending", "running"])
def test_recovery_marks_stale_manual_execution_interrupted(
    db: Database, monkeypatch, initial_status: str,
):
    _leave_stale_execution(db, "exec_crashed", initial_status)
    monkeypatch.setattr(Database, "_process_liveness", staticmethod(lambda _pid: False))

    assert db.recover_stale_manual_executions() == 1

    record = db.get_execution("exec_crashed")
    assert record["status"] == "interrupted"
    assert record["finished_at"]
    assert "outcome is unknown" in record["error"]
    assert "was not replayed" in record["error"]
    assert record["execution_source"] == "manual"


@pytest.mark.parametrize("terminal_status", ["success", "failed"])
def test_recovery_preserves_existing_terminal_execution(
    db: Database, monkeypatch, terminal_status: str,
):
    db.create_execution("exec_terminal", "wf_crash", "Crash test", 1)
    with db._connect() as conn:
        conn.execute(
            """UPDATE executions SET status=?, finished_at='finished-before',
               error='existing error', summary='existing summary'
               WHERE execution_id='exec_terminal'""",
            (terminal_status,),
        )
    monkeypatch.setattr(Database, "_process_liveness", staticmethod(lambda _pid: False))

    assert db.recover_stale_manual_executions() == 0
    record = db.get_execution("exec_terminal")
    assert record["status"] == terminal_status
    assert record["finished_at"] == "finished-before"
    assert record["error"] == "existing error"
    assert record["summary"] == "existing summary"


def test_recovery_is_idempotent_and_does_not_create_or_replay_records(
    db: Database, monkeypatch,
):
    _leave_stale_execution(db, "exec_once", "running")
    monkeypatch.setattr(Database, "_process_liveness", staticmethod(lambda _pid: False))

    assert db.recover_stale_manual_executions() == 1
    first = db.get_execution("exec_once")
    first_error = first["error"]
    first_finished = first["finished_at"]
    assert db.recover_stale_manual_executions() == 0

    assert len(db.list_executions()) == 1
    assert db.get_execution("exec_once")["error"] == first_error
    assert db.get_execution("exec_once")["finished_at"] == first_finished
    assert db.list_schedule_runs() == []


def test_recovery_preserves_live_or_unverifiable_owners(db: Database, monkeypatch):
    _leave_stale_execution(db, "exec_live", "running", owner_pid=12345)
    monkeypatch.setattr(Database, "_process_liveness", staticmethod(lambda _pid: True))
    assert db.recover_stale_manual_executions() == 0
    assert db.get_execution("exec_live")["status"] == "running"

    monkeypatch.setattr(Database, "_process_liveness", staticmethod(lambda _pid: None))
    assert db.recover_stale_manual_executions() == 0
    assert db.get_execution("exec_live")["status"] == "running"


def test_recovery_preserves_legacy_execution_with_unknown_owner(db: Database, monkeypatch):
    db.create_execution("exec_legacy", "wf_crash", "Crash test", 1)
    with db._connect() as conn:
        conn.execute(
            """UPDATE executions SET status='running', owner_pid=NULL,
               execution_source='unknown' WHERE execution_id='exec_legacy'"""
        )
    monkeypatch.setattr(Database, "_process_liveness", staticmethod(lambda _pid: False))

    assert db.recover_stale_manual_executions() == 0
    assert db.get_execution("exec_legacy")["status"] == "running"


def test_execution_metadata_migration_keeps_legacy_rows_unowned(tmp_path, monkeypatch):
    database_path = tmp_path / "legacy.db"
    with sqlite3.connect(database_path) as conn:
        conn.execute(
            """CREATE TABLE executions (
               execution_id TEXT PRIMARY KEY,
               workflow_id TEXT NOT NULL,
               workflow_name TEXT NOT NULL,
               status TEXT NOT NULL,
               started_at TEXT NOT NULL,
               finished_at TEXT NOT NULL DEFAULT '',
               error TEXT NOT NULL DEFAULT '',
               total_steps INTEGER NOT NULL DEFAULT 0,
               summary TEXT NOT NULL DEFAULT '')"""
        )
        conn.execute(
            """INSERT INTO executions
               (execution_id, workflow_id, workflow_name, status, started_at)
               VALUES ('exec_legacy_migration', 'wf_crash', 'Crash test',
                       'running', 'old-start')"""
        )

    migrated = Database(database_path)
    monkeypatch.setattr(Database, "_process_liveness", staticmethod(lambda _pid: False))
    assert migrated.get_execution("exec_legacy_migration")["execution_source"] == "unknown"
    assert migrated.get_execution("exec_legacy_migration")["owner_pid"] is None
    assert migrated.recover_stale_manual_executions() == 0
    assert migrated.get_execution("exec_legacy_migration")["status"] == "running"


def test_recovery_does_not_modify_scheduled_execution_or_claim(db: Database, monkeypatch):
    _leave_stale_execution(
        db, "exec_scheduled", "running", source="scheduled"
    )
    with db._connect() as conn:
        cursor = conn.execute(
            """INSERT INTO occurrence_claims
               (schedule_id, next_run_at, claimant_id, claimed_at, status)
               VALUES ('sched_crash', '2030-01-01T09:00', 'pid:99999999',
                       '2030-01-01T09:00', 'active')"""
        )
        claim_id = cursor.lastrowid
        conn.execute(
            """INSERT INTO schedule_runs
               (schedule_run_id, schedule_id, workflow_id, planned_time,
                actual_start, status, execution_id, claim_id)
               VALUES ('srun_crash', 'sched_crash', 'wf_crash',
                       '2030-01-01T09:00', '2030-01-01T09:00', 'running',
                       'exec_scheduled', ?)""",
            (claim_id,),
        )
    monkeypatch.setattr(Database, "_process_liveness", staticmethod(lambda _pid: False))

    assert db.recover_stale_manual_executions() == 0
    assert db.get_execution("exec_scheduled")["status"] == "running"
    assert db.list_schedule_runs()[0]["status"] == "running"
    assert db.has_active_claim(claim_id)


def test_recovery_rolls_back_all_changes_on_database_failure(
    db: Database, monkeypatch,
):
    _leave_stale_execution(db, "exec_before_failure", "running")
    _leave_stale_execution(db, "exec_failure", "pending")
    monkeypatch.setattr(Database, "_process_liveness", staticmethod(lambda _pid: False))
    with db._connect() as conn:
        conn.execute(
            """CREATE TRIGGER abort_execution_recovery
               BEFORE UPDATE OF status ON executions
               WHEN OLD.execution_id = 'exec_failure'
               BEGIN SELECT RAISE(ABORT, 'simulated recovery write failure'); END"""
        )

    with pytest.raises(Exception, match="simulated recovery write failure"):
        db.recover_stale_manual_executions()

    assert db.get_execution("exec_before_failure")["status"] == "running"
    assert db.get_execution("exec_failure")["status"] == "pending"
