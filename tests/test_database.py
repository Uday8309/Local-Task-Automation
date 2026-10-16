"""Tests for SQLite workflow storage and execution history."""

from __future__ import annotations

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
