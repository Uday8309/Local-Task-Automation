"""SQLite storage for workflows and execution history.

One connection per operation keeps the module safe to use from both the
Streamlit UI thread and the background runner thread. Workflow YAML is
stored in the database (source of truth) and mirrored to a file for users
to inspect.
"""

from __future__ import annotations

import sqlite3
from pathlib import Path
from typing import Any, Dict, List, Optional

from .models import Workflow, new_id, now_iso

_SCHEMA = """
CREATE TABLE IF NOT EXISTS workflows (
    workflow_id TEXT PRIMARY KEY,
    name TEXT NOT NULL,
    description TEXT NOT NULL DEFAULT '',
    version INTEGER NOT NULL DEFAULT 1,
    yaml_content TEXT NOT NULL,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS executions (
    execution_id TEXT PRIMARY KEY,
    workflow_id TEXT NOT NULL,
    workflow_name TEXT NOT NULL,
    status TEXT NOT NULL,
    started_at TEXT NOT NULL,
    finished_at TEXT NOT NULL DEFAULT '',
    error TEXT NOT NULL DEFAULT '',
    total_steps INTEGER NOT NULL DEFAULT 0,
    summary TEXT NOT NULL DEFAULT ''
);

CREATE TABLE IF NOT EXISTS step_results (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    execution_id TEXT NOT NULL,
    step_id TEXT NOT NULL,
    action TEXT NOT NULL,
    description TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL,
    started_at TEXT NOT NULL DEFAULT '',
    finished_at TEXT NOT NULL DEFAULT '',
    error TEXT NOT NULL DEFAULT '',
    screenshot_path TEXT NOT NULL DEFAULT ''
);

CREATE INDEX IF NOT EXISTS idx_executions_workflow ON executions (workflow_id);
CREATE INDEX IF NOT EXISTS idx_steps_execution ON step_results (execution_id);

CREATE TABLE IF NOT EXISTS schedules (
    schedule_id TEXT PRIMARY KEY,
    workflow_id TEXT NOT NULL,
    kind TEXT NOT NULL,
    time_of_day TEXT NOT NULL,
    weekday INTEGER,
    run_date TEXT,
    timezone TEXT NOT NULL DEFAULT 'local',
    enabled INTEGER NOT NULL DEFAULT 1,
    status TEXT NOT NULL DEFAULT 'active',
    options TEXT NOT NULL DEFAULT '{}',
    next_run_at TEXT NOT NULL DEFAULT '',
    last_run_at TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS schedule_runs (
    schedule_run_id TEXT PRIMARY KEY,
    schedule_id TEXT NOT NULL,
    workflow_id TEXT NOT NULL,
    planned_time TEXT NOT NULL,
    actual_start TEXT NOT NULL DEFAULT '',
    actual_end TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL,
    execution_id TEXT NOT NULL DEFAULT '',
    message TEXT NOT NULL DEFAULT ''
);

CREATE INDEX IF NOT EXISTS idx_schedule_runs_schedule
    ON schedule_runs (schedule_id);
"""


class Database:
    """Thin data-access layer over the local SQLite database."""

    def __init__(self, db_path: Path | str) -> None:
        """Open (and initialize) the database at *db_path*."""
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._init_schema()

    def _connect(self) -> sqlite3.Connection:
        """Create a short-lived connection with foreign keys enabled."""
        conn = sqlite3.connect(str(self.db_path), timeout=30)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys = ON")
        return conn

    def _init_schema(self) -> None:
        """Create tables if they do not exist yet."""
        with self._connect() as conn:
            conn.executescript(_SCHEMA)

    # ------------------------------------------------------------------
    # Workflows
    # ------------------------------------------------------------------
    def save_workflow(self, workflow: Workflow) -> None:
        """Insert or update a workflow and mirror its YAML to disk."""
        workflow.updated_at = now_iso()
        yaml_content = workflow.to_yaml()
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO workflows (workflow_id, name, description, version,
                                       yaml_content, created_at, updated_at)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(workflow_id) DO UPDATE SET
                    name=excluded.name,
                    description=excluded.description,
                    version=excluded.version,
                    yaml_content=excluded.yaml_content,
                    updated_at=excluded.updated_at
                """,
                (
                    workflow.workflow_id,
                    workflow.name,
                    workflow.description,
                    workflow.version,
                    yaml_content,
                    workflow.created_at,
                    workflow.updated_at,
                ),
            )
        self._mirror_yaml(workflow)

    def _mirror_yaml(self, workflow: Workflow) -> None:
        """Write the workflow YAML next to the other application data."""
        try:
            folder = Path(self.db_path).parent / "workflows"
            folder.mkdir(parents=True, exist_ok=True)
            safe_name = "".join(c for c in workflow.name if c.isalnum() or c in "-_ ")[:60].strip()
            (folder / f"{safe_name or 'workflow'}__{workflow.workflow_id}.yaml").write_text(
                workflow.to_yaml(), encoding="utf-8"
            )
        except OSError:
            pass  # The database copy is authoritative; mirroring is best effort.

    def get_workflow(self, workflow_id: str) -> Optional[Workflow]:
        """Load a workflow by id, or None when it does not exist."""
        with self._connect() as conn:
            row = conn.execute(
                "SELECT yaml_content FROM workflows WHERE workflow_id = ?", (workflow_id,)
            ).fetchone()
        if not row:
            return None
        return Workflow.from_yaml(row["yaml_content"])

    def list_workflows(self) -> List[Workflow]:
        """Return all workflows ordered by most recently updated."""
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT yaml_content FROM workflows ORDER BY updated_at DESC"
            ).fetchall()
        return [Workflow.from_yaml(r["yaml_content"]) for r in rows]

    # ------------------------------------------------------------------
    # Executions
    # ------------------------------------------------------------------
    def create_execution(self, execution_id: str, workflow_id: str,
                         workflow_name: str, total_steps: int) -> None:
        """Insert a pending execution record."""
        with self._connect() as conn:
            conn.execute(
                "INSERT INTO executions (execution_id, workflow_id, workflow_name,"
                " status, started_at, total_steps) VALUES (?, ?, ?, 'pending', ?, ?)",
                (execution_id, workflow_id, workflow_name, now_iso(), total_steps),
            )

    def update_execution(self, execution_id: str, status: str,
                         finished_at: str = "", error: str = "",
                         summary: str = "") -> None:
        """Update an execution's terminal status and metadata."""
        with self._connect() as conn:
            conn.execute(
                "UPDATE executions SET status=?, finished_at=?, error=?, summary=?"
                " WHERE execution_id=?",
                (status, finished_at, error, summary, execution_id),
            )

    def record_step_result(self, execution_id: str, step_result) -> None:
        """Insert a step result row for an execution."""
        with self._connect() as conn:
            conn.execute(
                "INSERT INTO step_results (execution_id, step_id, action, description,"
                " status, started_at, finished_at, error, screenshot_path)"
                " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    execution_id,
                    step_result.step_id,
                    step_result.action,
                    step_result.description,
                    step_result.status,
                    step_result.started_at,
                    step_result.finished_at,
                    step_result.error,
                    step_result.screenshot_path,
                ),
            )

    def get_execution(self, execution_id: str):
        """Return an execution record dict, or None."""
        with self._connect() as conn:
            row = conn.execute(
                "SELECT * FROM executions WHERE execution_id=?", (execution_id,)
            ).fetchone()
        return dict(row) if row else None

    def get_step_results(self, execution_id: str) -> List[dict]:
        """Return all step results for an execution, in order."""
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT * FROM step_results WHERE execution_id=? ORDER BY id",
                (execution_id,),
            ).fetchall()
        return [dict(r) for r in rows]


    def list_executions(self, limit: int = 50, workflow_id: str = "") -> List[dict]:
        """Return recent executions, optionally filtered by workflow."""
        query = "SELECT * FROM executions"
        params: tuple = ()
        if workflow_id:
            query += " WHERE workflow_id=?"
            params = (workflow_id,)
        query += " ORDER BY started_at DESC LIMIT ?"
        with self._connect() as conn:
            rows = conn.execute(query, params + (limit,)).fetchall()
        return [dict(r) for r in rows]

    def last_execution_for_workflow(self, workflow_id: str) -> Optional[dict]:
        """Return the most recent execution dict for a workflow, or None."""
        with self._connect() as conn:
            row = conn.execute(
                "SELECT * FROM executions WHERE workflow_id=? ORDER BY started_at DESC LIMIT 1",
                (workflow_id,),
            ).fetchone()
        return dict(row) if row else None

    def stats(self) -> dict:
        """Return dashboard counters."""
        with self._connect() as conn:
            total_wf = conn.execute("SELECT COUNT(*) c FROM workflows").fetchone()["c"]
            total_exec = conn.execute("SELECT COUNT(*) c FROM executions").fetchone()["c"]
            ok = conn.execute(
                "SELECT COUNT(*) c FROM executions WHERE status='success'"
            ).fetchone()["c"]
            failed = conn.execute(
                "SELECT COUNT(*) c FROM executions WHERE status IN ('failed','rejected')"
            ).fetchone()["c"]
        return {
            "total_workflows": total_wf,
            "total_executions": total_exec,
            "successful": ok,
            "failed": failed,
        }

    def recent_activity(self, limit: int = 10) -> List[dict]:
        """Return the most recent executions for the dashboard feed."""
        return self.list_executions(limit=limit)

    # ------------------------------------------------------------------
    # Deletion
    # ------------------------------------------------------------------
    def delete_workflow(self, workflow_id: str) -> None:
        """Delete a workflow and its execution history."""
        with self._connect() as conn:
            conn.execute(
                "DELETE FROM step_results WHERE execution_id IN"
                " (SELECT execution_id FROM executions WHERE workflow_id=?)",
                (workflow_id,),
            )
            conn.execute("DELETE FROM executions WHERE workflow_id=?", (workflow_id,))
            conn.execute("DELETE FROM workflows WHERE workflow_id=?", (workflow_id,))

    def delete_execution_history(self) -> int:
        """Delete all execution history and screenshots. Returns rows removed."""
        with self._connect() as conn:
            count = conn.execute("SELECT COUNT(*) c FROM executions").fetchone()["c"]
            conn.execute("DELETE FROM step_results")
            conn.execute("DELETE FROM executions")
        return int(count)

    # ------------------------------------------------------------------
    # Schedules
    # ------------------------------------------------------------------
    def save_schedule(self, data: Dict[str, Any]) -> None:
        """Insert or update a schedule (data = Schedule.to_dict())."""
        import json

        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO schedules (schedule_id, workflow_id, kind, time_of_day,
                                       weekday, run_date, timezone, enabled, status,
                                       options, next_run_at, last_run_at,
                                       created_at, updated_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(schedule_id) DO UPDATE SET
                    workflow_id=excluded.workflow_id, kind=excluded.kind,
                    time_of_day=excluded.time_of_day, weekday=excluded.weekday,
                    run_date=excluded.run_date, timezone=excluded.timezone,
                    enabled=excluded.enabled, status=excluded.status,
                    options=excluded.options, next_run_at=excluded.next_run_at,
                    last_run_at=excluded.last_run_at, updated_at=excluded.updated_at
                """,
                (
                    data["schedule_id"], data["workflow_id"], data["kind"],
                    data["time_of_day"], data.get("weekday"), data.get("run_date"),
                    data.get("timezone", "local"), 1 if data.get("enabled", True) else 0,
                    data.get("status", "active"),
                    json.dumps(data.get("options") or {}),
                    data.get("next_run_at", ""), data.get("last_run_at", ""),
                    data.get("created_at", now_iso()), data.get("updated_at", now_iso()),
                ),
            )

    def list_schedules(self) -> List[Dict[str, Any]]:
        """Return all schedules with JSON options decoded."""
        import json

        with self._connect() as conn:
            rows = conn.execute(
                "SELECT * FROM schedules ORDER BY created_at"
            ).fetchall()
        result = []
        for row in rows:
            data = dict(row)
            try:
                data["options"] = json.loads(data.get("options") or "{}")
            except ValueError:
                data["options"] = {}
            data["enabled"] = bool(data["enabled"])
            result.append(data)
        return result

    def delete_schedule(self, schedule_id: str) -> None:
        """Delete a schedule and its run history."""
        with self._connect() as conn:
            conn.execute("DELETE FROM schedule_runs WHERE schedule_id=?",
                         (schedule_id,))
            conn.execute("DELETE FROM schedules WHERE schedule_id=?", (schedule_id,))

    def record_schedule_run(self, data: Dict[str, Any]) -> None:
        """Insert one schedule-run history row."""
        with self._connect() as conn:
            conn.execute(
                "INSERT INTO schedule_runs (schedule_run_id, schedule_id,"
                " workflow_id, planned_time, actual_start, actual_end, status,"
                " execution_id, message) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    data.get("schedule_run_id") or new_id("srun_"),
                    data["schedule_id"], data["workflow_id"],
                    data["planned_time"], data.get("actual_start", ""),
                    data.get("actual_end", ""), data["status"],
                    data.get("execution_id", ""), data.get("message", ""),
                ),
            )

    def update_schedule_run(self, schedule_run_id: str, **fields: Any) -> None:
        """Update mutable columns of one schedule-run row."""
        allowed = {"actual_start", "actual_end", "status", "execution_id", "message"}
        updates = {k: v for k, v in fields.items() if k in allowed}
        if not updates:
            return
        assignments = ", ".join(f"{k}=?" for k in updates)
        with self._connect() as conn:
            conn.execute(
                f"UPDATE schedule_runs SET {assignments} WHERE schedule_run_id=?",
                (*updates.values(), schedule_run_id),
            )

    def list_schedule_runs(self, schedule_id: str = "",
                           limit: int = 50) -> List[Dict[str, Any]]:
        """Return schedule-run history rows (optionally for one schedule)."""
        query = "SELECT * FROM schedule_runs"
        params: tuple = ()
        if schedule_id:
            query += " WHERE schedule_id=?"
            params = (schedule_id,)
        query += " ORDER BY planned_time DESC LIMIT ?"
        with self._connect() as conn:
            rows = conn.execute(query, params + (limit,)).fetchall()
        return [dict(r) for r in rows]

