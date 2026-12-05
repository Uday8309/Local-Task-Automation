"""SQLite storage for workflows and execution history.

One connection per operation keeps the module safe to use from both the
Streamlit UI thread and the background runner thread. Workflow YAML is
stored in the database (source of truth) and mirrored to a file for users
to inspect.
"""

from __future__ import annotations

import errno
import logging
import os
import sqlite3
from datetime import datetime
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
    summary TEXT NOT NULL DEFAULT '',
    owner_pid INTEGER,
    execution_source TEXT NOT NULL DEFAULT 'unknown'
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

CREATE TABLE IF NOT EXISTS occurrence_claims (
    claim_id INTEGER PRIMARY KEY AUTOINCREMENT,
    schedule_id TEXT NOT NULL,
    next_run_at TEXT NOT NULL,
    claimant_id TEXT NOT NULL,
    claimed_at TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'active',
    UNIQUE (schedule_id, next_run_at)
);

CREATE TABLE IF NOT EXISTS occurrence_claim_resolutions (
    resolution_id INTEGER PRIMARY KEY AUTOINCREMENT,
    claim_id INTEGER NOT NULL UNIQUE,
    resolution TEXT NOT NULL,
    reason TEXT NOT NULL,
    resolved_at TEXT NOT NULL,
    FOREIGN KEY (claim_id) REFERENCES occurrence_claims (claim_id)
);

CREATE INDEX IF NOT EXISTS idx_schedule_runs_schedule
    ON schedule_runs (schedule_id);
"""


def classify_occurrence_evidence(
    runs: List[Dict[str, Any]],
) -> Dict[str, str]:
    """Classify linked schedule-run and execution evidence conservatively."""
    uncertain = {
        "kind": "uncertain",
        "reason": "The linked records do not establish one unambiguous outcome.",
    }
    if not runs:
        return {
            "kind": "uncertain",
            "reason": "No linked schedule run exists to establish the outcome.",
        }
    if len(runs) != 1:
        return {
            "kind": "uncertain",
            "reason": "Multiple linked schedule runs make the outcome ambiguous.",
        }

    run = runs[0]
    run_status = str(run.get("run_status") or "").lower()
    run_message = str(run.get("message") or "")
    execution_id = str(run.get("execution_id") or "")
    linked_execution_id = str(run.get("linked_execution_id") or "")
    has_execution_record = bool(
        run.get("has_execution_record", bool(linked_execution_id))
    )
    execution_status = str(run.get("execution_status") or "").lower()

    if bool(execution_id) != has_execution_record:
        return {
            "kind": "uncertain",
            "reason": "The schedule run references missing or inconsistent execution evidence.",
        }
    if has_execution_record and execution_id != linked_execution_id:
        return {
            "kind": "uncertain",
            "reason": "The linked execution identity does not match the schedule run.",
        }

    if not execution_id:
        if run_status in ("blocked_desktop", "blocked_sensitive"):
            return {
                "kind": "not_started",
                "reason": "The scheduler explicitly blocked this workflow before execution.",
            }
        if (
            run_status == "failed"
            and run_message.startswith(
                "Could not start workflow; it was not started:"
            )
        ):
            return {
                "kind": "not_started",
                "reason": "The scheduler recorded a known pre-start failure.",
            }
        if (
            run_status == "skipped"
            and run_message
            == "Scheduler shutdown was requested before workflow start."
        ):
            return {
                "kind": "not_started",
                "reason": "The scheduler recorded that shutdown happened before workflow start.",
            }
        if run_status == "failed":
            return {
                "kind": "failed",
                "reason": "The single linked schedule run records a terminal failure.",
            }
        return {
            **uncertain,
            "reason": (
                "The schedule run has no execution record and does not positively "
                "establish that execution never started."
            ),
        }

    if execution_status == "success" and run_status == "success":
        return {
            "kind": "completed",
            "reason": "One successful execution and its schedule run agree.",
        }
    if (
        execution_status in ("failed", "stopped", "rejected")
        and run_status == "failed"
    ):
        return {
            "kind": "failed",
            "reason": "The single linked execution and schedule run agree on terminal failure.",
        }
    if execution_status in ("running", "pending", "queued"):
        reason = "A linked execution is still active."
    elif execution_status == "success":
        reason = (
            "The execution succeeded but the linked schedule run does not "
            "consistently report success."
        )
    elif execution_status in ("failed", "stopped", "rejected"):
        reason = (
            "The execution failed but the linked schedule run does not "
            "consistently report terminal failure."
        )
    else:
        reason = "The linked execution status is missing or unrecognized."
    return {"kind": "uncertain", "reason": reason}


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
            self._migrate_schema(conn)

    def _migrate_schema(self, conn: sqlite3.Connection) -> None:
        """Apply idempotent schema migrations for existing databases."""
        execution_columns = [row[1] for row in conn.execute(
            "PRAGMA table_info(executions)"
        ).fetchall()]
        if "owner_pid" not in execution_columns:
            conn.execute("ALTER TABLE executions ADD COLUMN owner_pid INTEGER")
        if "execution_source" not in execution_columns:
            # Existing rows have unknown ownership/source and are deliberately
            # excluded from automatic manual-execution recovery.
            conn.execute(
                "ALTER TABLE executions ADD COLUMN execution_source TEXT "
                "NOT NULL DEFAULT 'unknown'"
            )

        columns = [row[1] for row in conn.execute(
            "PRAGMA table_info(schedule_runs)"
        ).fetchall()]
        if "claim_id" not in columns:
            conn.execute(
                "ALTER TABLE schedule_runs ADD COLUMN claim_id INTEGER"
            )
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_schedule_runs_claim_id "
                "ON schedule_runs (claim_id)"
            )

    # ------------------------------------------------------------------
    # Workflows
    # ------------------------------------------------------------------
    def save_workflow(self, workflow: Workflow) -> None:
        """Validate, persist and mirror a workflow.

        Validation happens before mutating the timestamp or writing to either
        the database or YAML mirror, so a rejected update leaves stored data
        unchanged.
        """
        from .validator import validate_workflow

        errors = validate_workflow(workflow)
        if errors:
            raise ValueError("Workflow is invalid: " + "; ".join(errors))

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

    def create_workflow(self, workflow: Workflow) -> None:
        """Insert a new workflow without replacing an existing workflow ID.

        Unlike save_workflow(), this method is create-only. The primary-key
        constraint is enforced by SQLite inside the INSERT transaction, so
        import operations cannot overwrite a workflow if another session
        creates the same ID between a preflight check and persistence.
        """
        from .validator import validate_workflow

        errors = validate_workflow(workflow)
        if errors:
            raise ValueError("Workflow is invalid: " + "; ".join(errors))

        workflow.updated_at = now_iso()
        yaml_content = workflow.to_yaml()
        with self._connect() as conn:
            conn.execute(
                """INSERT INTO workflows (workflow_id, name, description, version,
                                          yaml_content, created_at, updated_at)
                   VALUES (?, ?, ?, ?, ?, ?, ?)""",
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
                         workflow_name: str, total_steps: int,
                         execution_source: str = "manual") -> None:
        """Insert a pending execution record with process ownership metadata."""
        if execution_source not in ("manual", "scheduled"):
            raise ValueError("execution_source must be manual or scheduled")
        with self._connect() as conn:
            conn.execute(
                "INSERT INTO executions (execution_id, workflow_id, workflow_name,"
                " status, started_at, total_steps, owner_pid, execution_source)"
                " VALUES (?, ?, ?, 'pending', ?, ?, ?, ?)",
                (execution_id, workflow_id, workflow_name, now_iso(), total_steps,
                 os.getpid(), execution_source),
            )

    @staticmethod
    def _process_liveness(pid: int) -> Optional[bool]:
        """Return True/False for a PID, or None when liveness is uncertain."""
        if pid <= 0:
            return None
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return False
        except PermissionError:
            return True
        except OSError as exc:
            if exc.errno == errno.ESRCH or getattr(exc, "winerror", None) in (
                87, 1168,
            ):
                return False
            if exc.errno in (errno.EPERM, errno.EACCES):
                return True
            return None
        return True

    def recover_stale_manual_executions(self) -> int:
        """Mark confirmed stale manual executions interrupted, without replay.

        Legacy rows have unknown ownership/source and scheduled executions are
        explicitly excluded. A live or unverifiable owner is retained for
        operator review. The transaction makes competing recoveries
        idempotent and preserves the complete execution history.
        """
        recovery_note = (
            "Recovery: owning application process is no longer running; "
            "execution outcome is unknown and the workflow was not replayed."
        )
        conn = self._connect()
        changed = 0
        try:
            conn.execute("BEGIN IMMEDIATE")
            rows = conn.execute(
                """SELECT execution_id, status, owner_pid
                   FROM executions
                   WHERE status IN ('pending', 'running')
                     AND execution_source = 'manual'
                     AND owner_pid IS NOT NULL
                   ORDER BY rowid"""
            ).fetchall()
            finished_at = now_iso()
            for row in rows:
                pid = int(row["owner_pid"])
                if self._process_liveness(pid) is not False:
                    continue
                cursor = conn.execute(
                    """UPDATE executions
                       SET status='interrupted', finished_at=?,
                           error=CASE
                               WHEN error = '' THEN ?
                               ELSE error || char(10) || ?
                           END
                       WHERE execution_id=? AND status IN ('pending', 'running')
                         AND execution_source='manual' AND owner_pid=?
                         AND NOT EXISTS (
                             SELECT 1 FROM schedule_runs
                             WHERE schedule_runs.execution_id = executions.execution_id
                         )""",
                    (finished_at, recovery_note, recovery_note,
                     row["execution_id"], pid),
                )
                changed += cursor.rowcount
            conn.commit()
            return changed
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()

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


    def list_executions(self, limit: int = 50, workflow_id: str = "",
                        offset: int = 0) -> List[dict]:
        """Return a stable page of recent executions, optionally filtered."""
        query = "SELECT * FROM executions"
        params: tuple = ()
        if workflow_id:
            query += " WHERE workflow_id=?"
            params = (workflow_id,)
        query += " ORDER BY started_at DESC, rowid DESC LIMIT ? OFFSET ?"
        with self._connect() as conn:
            rows = conn.execute(
                query, params + (max(1, int(limit)), max(0, int(offset)))
            ).fetchall()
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
                " execution_id, message, claim_id) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    data.get("schedule_run_id") or new_id("srun_"),
                    data["schedule_id"], data["workflow_id"],
                    data["planned_time"], data.get("actual_start", ""),
                    data.get("actual_end", ""), data["status"],
                    data.get("execution_id", ""), data.get("message", ""),
                    data.get("claim_id"),
                ),
            )

    def advance_and_record_run(
        self, schedule_data: Dict[str, Any], run_data: Dict[str, Any]
    ) -> None:
        """Atomically advance a schedule and record its run row.

        Both operations commit in a single transaction. If the transaction
        fails, neither change is applied, leaving the schedule and run
        history in a consistent pre-claim state.
        """
        import json

        conn = self._connect()
        try:
            conn.execute("BEGIN IMMEDIATE")
            conn.execute(
                """UPDATE schedules SET kind=?, time_of_day=?, weekday=?,
                   run_date=?, timezone=?, enabled=?, status=?,
                   options=?, next_run_at=?, last_run_at=?, updated_at=?
                   WHERE schedule_id=?""",
                (
                    schedule_data["kind"], schedule_data["time_of_day"],
                    schedule_data.get("weekday"), schedule_data.get("run_date"),
                    schedule_data.get("timezone", "local"),
                    1 if schedule_data.get("enabled", True) else 0,
                    schedule_data.get("status", "active"),
                    json.dumps(schedule_data.get("options") or {}),
                    schedule_data.get("next_run_at", ""),
                    schedule_data.get("last_run_at", ""),
                    schedule_data.get("updated_at", now_iso()),
                    schedule_data["schedule_id"],
                ),
            )
            conn.execute(
                """INSERT INTO schedule_runs (schedule_run_id, schedule_id,
                   workflow_id, planned_time, actual_start, actual_end, status,
                   execution_id, message, claim_id) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (
                    run_data.get("schedule_run_id") or new_id("srun_"),
                    run_data["schedule_id"], run_data["workflow_id"],
                    run_data["planned_time"], run_data.get("actual_start", ""),
                    run_data.get("actual_end", ""), run_data["status"],
                    run_data.get("execution_id", ""), run_data.get("message", ""),
                    run_data.get("claim_id"),
                ),
            )
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()

    def record_prestart_failure(
        self,
        run_data: Dict[str, Any],
        claim_id: str,
        schedule_data: Optional[Dict[str, Any]] = None,
        expected_next_run_at: str = "",
    ) -> None:
        """Persist a known-not-started failure and resolve its claim atomically.

        When schedule advancement/run creation failed, *schedule_data* carries
        the intended advanced state and the expected timestamp guards against
        overwriting a concurrently changed schedule. If the running row was
        already committed, pass no schedule data and update that row instead.
        """
        import json

        conn = self._connect()
        try:
            conn.execute("BEGIN IMMEDIATE")
            if schedule_data is not None:
                cursor = conn.execute(
                    """UPDATE schedules SET kind=?, time_of_day=?, weekday=?,
                       run_date=?, timezone=?, enabled=?, status=?, options=?,
                       next_run_at=?, last_run_at=?, updated_at=?
                       WHERE schedule_id=? AND next_run_at=?""",
                    (
                        schedule_data["kind"], schedule_data["time_of_day"],
                        schedule_data.get("weekday"), schedule_data.get("run_date"),
                        schedule_data.get("timezone", "local"),
                        1 if schedule_data.get("enabled", True) else 0,
                        schedule_data.get("status", "failed"),
                        json.dumps(schedule_data.get("options") or {}),
                        schedule_data.get("next_run_at", ""),
                        schedule_data.get("last_run_at", ""),
                        schedule_data.get("updated_at", now_iso()),
                        schedule_data["schedule_id"],
                        expected_next_run_at,
                    ),
                )
                if cursor.rowcount != 1:
                    raise RuntimeError(
                        "Schedule changed before the pre-start failure "
                        "could be recorded."
                    )

            existing = conn.execute(
                "SELECT status FROM schedule_runs WHERE schedule_run_id = ?",
                (run_data["schedule_run_id"],),
            ).fetchone()
            if existing is None:
                conn.execute(
                    """INSERT INTO schedule_runs
                       (schedule_run_id, schedule_id, workflow_id, planned_time,
                        actual_start, actual_end, status, execution_id, message,
                        claim_id)
                       VALUES (?, ?, ?, ?, ?, ?, 'failed', '', ?, ?)""",
                    (
                        run_data["schedule_run_id"], run_data["schedule_id"],
                        run_data["workflow_id"], run_data["planned_time"],
                        run_data.get("actual_start", ""), run_data["actual_end"],
                        run_data["message"], claim_id,
                    ),
                )
            elif existing["status"] in ("running", "blocked_desktop", "blocked_sensitive", "failed"):
                conn.execute(
                    """UPDATE schedule_runs
                       SET actual_end=?, status='failed', execution_id='',
                           message=?
                       WHERE schedule_run_id=? AND status IN ('running', 'blocked_desktop', 'blocked_sensitive', 'failed')""",
                    (
                        run_data["actual_end"], run_data["message"],
                        run_data["schedule_run_id"],
                    ),
                )
            else:
                raise RuntimeError(
                    "Schedule run is no longer in the pre-start state."
                )

            claim = conn.execute(
                """UPDATE occurrence_claims SET status='failed'
                   WHERE claim_id=? AND status='active'""",
                (claim_id,),
            )
            if claim.rowcount != 1:
                raise RuntimeError(
                    "Occurrence claim is no longer active; failure state "
                    "was not changed."
                )
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()

    def record_missed_occurrence(
        self,
        schedule_data: Dict[str, Any],
        run_data: Dict[str, Any],
        expected_next_run_at: str,
        now: datetime,
    ) -> bool:
        """Atomically claim, record, and advance a missed occurrence.

        The occurrence uniqueness constraint serializes competing scheduler
        instances. The expected schedule timestamp check prevents a stale
        scheduler snapshot from recording the same occurrence twice.
        """
        import json

        conn = self._connect()
        try:
            conn.execute("BEGIN IMMEDIATE")
            current = conn.execute(
                "SELECT next_run_at FROM schedules WHERE schedule_id = ?",
                (schedule_data["schedule_id"],),
            ).fetchone()
            if current is None or current["next_run_at"] != expected_next_run_at:
                conn.rollback()
                return False

            existing_run = conn.execute(
                """SELECT 1 FROM schedule_runs
                   WHERE schedule_id = ? AND planned_time = ? LIMIT 1""",
                (schedule_data["schedule_id"], run_data["planned_time"]),
            ).fetchone()
            if existing_run is not None:
                conn.rollback()
                return False

            try:
                cursor = conn.execute(
                    """INSERT INTO occurrence_claims
                       (schedule_id, next_run_at, claimant_id, claimed_at, status)
                       VALUES (?, ?, ?, ?, 'active')""",
                    (
                        schedule_data["schedule_id"],
                        expected_next_run_at,
                        f"pid:{os.getpid()}",
                        now.isoformat(timespec="minutes"),
                    ),
                )
            except sqlite3.IntegrityError:
                conn.rollback()
                return False
            claim_id = cursor.lastrowid

            conn.execute(
                """UPDATE schedules SET kind=?, time_of_day=?, weekday=?,
                   run_date=?, timezone=?, enabled=?, status=?,
                   options=?, next_run_at=?, last_run_at=?, updated_at=?
                   WHERE schedule_id=? AND next_run_at=?""",
                (
                    schedule_data["kind"], schedule_data["time_of_day"],
                    schedule_data.get("weekday"), schedule_data.get("run_date"),
                    schedule_data.get("timezone", "local"),
                    1 if schedule_data.get("enabled", True) else 0,
                    schedule_data.get("status", "active"),
                    json.dumps(schedule_data.get("options") or {}),
                    schedule_data.get("next_run_at", ""),
                    schedule_data.get("last_run_at", ""),
                    schedule_data.get("updated_at", now_iso()),
                    schedule_data["schedule_id"],
                    expected_next_run_at,
                ),
            )
            conn.execute(
                """INSERT INTO schedule_runs (schedule_run_id, schedule_id,
                   workflow_id, planned_time, actual_start, actual_end, status,
                   execution_id, message, claim_id)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (
                    run_data.get("schedule_run_id") or new_id("srun_"),
                    run_data["schedule_id"], run_data["workflow_id"],
                    run_data["planned_time"], run_data.get("actual_start", ""),
                    run_data.get("actual_end", ""), run_data["status"],
                    run_data.get("execution_id", ""), run_data.get("message", ""),
                    claim_id,
                ),
            )
            conn.execute(
                """UPDATE occurrence_claims SET status = 'completed'
                   WHERE claim_id = ? AND status = 'active'""",
                (claim_id,),
            )
            conn.commit()
            return True
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()

    def claim_occurrence(self, data: Dict[str, Any], now: datetime) -> Optional[str]:
        """Atomically claim an occurrence.

        Claims are persisted in SQLite.  A claim remains active until it is
        explicitly released or otherwise updated by existing code.

        Uses INSERT ... ON CONFLICT DO NOTHING to ensure only one scheduler
        instance can claim a given (schedule_id, next_run_at) occurrence.

        Returns the claim_id if successful, None if another instance already
        claimed this occurrence.

        Callers must not release a claim merely because it is old, its
        claimant process ID is no longer present, or a matching run row
        cannot be found.  A crash may occur after claiming but before the
        corresponding run row is created, so absence of a run row does not
        prove the claim is safe to release.

        This mechanism does not guarantee exactly-once execution after a crash.
        """
        claimant_id = f"pid:{os.getpid()}"
        with self._connect() as conn:
            try:
                conn.execute(
                    "INSERT INTO occurrence_claims (schedule_id, next_run_at, claimant_id, claimed_at, status) "
                    "VALUES (?, ?, ?, ?, 'active')",
                    (data["schedule_id"], data["next_run_at"], claimant_id, now.isoformat(timespec="minutes")),
                )
                conn.commit()
                claim_id = conn.execute("SELECT last_insert_rowid()").fetchone()[0]
                return str(claim_id)
            except sqlite3.IntegrityError:
                # UNIQUE constraint violated - another instance already claimed this occurrence
                return None

    def list_unresolved_occurrence_claims(self) -> List[Dict[str, Any]]:
        """Return active occurrence claims with their linked schedule and run evidence."""
        with self._connect() as conn:
            claims = conn.execute(
                """SELECT c.claim_id, c.schedule_id, c.next_run_at, c.claimant_id,
                          c.claimed_at, c.status, s.workflow_id,
                          w.name AS schedule_name, w.name AS workflow_name,
                          s.updated_at AS schedule_updated_at
                   FROM occurrence_claims AS c
                   LEFT JOIN schedules AS s ON s.schedule_id = c.schedule_id
                   LEFT JOIN workflows AS w ON w.workflow_id = s.workflow_id
                   WHERE c.status = 'active'
                   ORDER BY c.claimed_at, c.claim_id"""
            ).fetchall()
            unresolved: List[Dict[str, Any]] = []
            for claim in claims:
                item = dict(claim)
                item["runs"] = [
                    dict(run)
                    for run in conn.execute(
                        """SELECT r.schedule_run_id, r.planned_time, r.actual_start,
                                  r.actual_end, r.status AS run_status,
                                  r.execution_id, r.message,
                                  e.execution_id AS linked_execution_id,
                                  CASE WHEN e.execution_id IS NULL THEN 0 ELSE 1
                                  END AS has_execution_record,
                                  e.status AS execution_status,
                                  e.started_at AS execution_started_at,
                                  e.finished_at AS execution_finished_at,
                                  e.error AS execution_error,
                                  e.summary AS execution_summary
                           FROM schedule_runs AS r
                           LEFT JOIN executions AS e
                             ON e.execution_id = r.execution_id
                           WHERE r.claim_id = ?
                           ORDER BY r.planned_time, r.schedule_run_id""",
                        (claim["claim_id"],),
                    ).fetchall()
                ]
                unresolved.append(item)
        return unresolved

    def list_occurrence_claim_resolutions(
        self, limit: int = 20
    ) -> List[Dict[str, Any]]:
        """Return recent audited operator resolutions."""
        with self._connect() as conn:
            rows = conn.execute(
                """SELECT r.resolution_id, r.claim_id, r.resolution, r.reason,
                          r.resolved_at, c.schedule_id, c.next_run_at, c.status,
                          w.name AS schedule_name
                   FROM occurrence_claim_resolutions AS r
                   JOIN occurrence_claims AS c ON c.claim_id = r.claim_id
                   LEFT JOIN schedules AS s ON s.schedule_id = c.schedule_id
                   LEFT JOIN workflows AS w ON w.workflow_id = s.workflow_id
                   ORDER BY r.resolved_at DESC, r.resolution_id DESC
                   LIMIT ?""",
                (limit,),
            ).fetchall()
        return [dict(row) for row in rows]

    def resolve_occurrence_claim(
        self, claim_id: str | int, resolution: str, reason: str
    ) -> None:
        """Resolve one active claim with an audited, evidence-checked decision."""
        allowed = {"not_started", "completed", "failed"}
        if resolution not in allowed:
            raise ValueError("Unsupported occurrence-claim resolution.")
        reason = reason.strip()
        if not reason:
            raise ValueError("A reason is required to resolve an occurrence claim.")

        conn = self._connect()
        try:
            conn.execute("BEGIN IMMEDIATE")
            claim = conn.execute(
                "SELECT claim_id, status FROM occurrence_claims WHERE claim_id = ?",
                (claim_id,),
            ).fetchone()
            if claim is None:
                raise ValueError("Occurrence claim does not exist.")
            if claim["status"] != "active":
                raise ValueError("Occurrence claim has already been resolved.")

            runs = conn.execute(
                """SELECT r.schedule_run_id, r.status AS run_status,
                          r.execution_id, r.message,
                          e.execution_id AS linked_execution_id,
                          CASE WHEN e.execution_id IS NULL THEN 0 ELSE 1
                          END AS has_execution_record,
                          e.status AS execution_status
                   FROM schedule_runs AS r
                   LEFT JOIN executions AS e ON e.execution_id = r.execution_id
                   WHERE r.claim_id = ?""",
                (claim_id,),
            ).fetchall()
            evidence = classify_occurrence_evidence(
                [dict(run) for run in runs]
            )
            if evidence["kind"] != resolution:
                raise ValueError(
                    f"Cannot resolve occurrence as {resolution}: "
                    f"{evidence['reason']}"
                )
            final_status = {
                "not_started": "released",
                "completed": "completed",
                "failed": "failed",
            }[resolution]

            run_status = {
                "not_started": "failed",
                "completed": "success",
                "failed": "failed",
            }[resolution]
            audit_note = f"Operator resolution ({resolution}): {reason}"
            for run in runs:
                updated_run = conn.execute(
                    """UPDATE schedule_runs
                       SET status = ?, message = ?
                       WHERE schedule_run_id = ? AND claim_id = ?""",
                    (
                        run_status,
                        f"{run['message']}\n{audit_note}".strip(),
                        run["schedule_run_id"],
                        claim_id,
                    ),
                )
                if updated_run.rowcount != 1:
                    raise RuntimeError(
                        "Linked schedule run changed during claim resolution."
                    )

            updated = conn.execute(
                """UPDATE occurrence_claims SET status = ?
                   WHERE claim_id = ? AND status = 'active'""",
                (final_status, claim_id),
            )
            if updated.rowcount != 1:
                raise ValueError("Occurrence claim was resolved concurrently.")
            conn.execute(
                """INSERT INTO occurrence_claim_resolutions
                   (claim_id, resolution, reason, resolved_at)
                   VALUES (?, ?, ?, ?)""",
                (claim_id, resolution, reason, now_iso()),
            )
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()

    def release_claim(self, claim_id: str, status: str = "completed") -> None:
        """Release an occurrence claim.

        Claims are persisted in SQLite.  A claim remains active until it is
        explicitly released or otherwise updated by existing code.

        Updates the claim status. Use 'completed' for normal finish,
        'failed' if the run failed, or 'released' if we want to allow retry.

        Callers must not release a claim merely because it is old, its
        claimant process ID is no longer present, or a matching run row
        cannot be found.  A crash may occur after claiming but before the
        corresponding run row is created, so absence of a run row does not
        prove the claim is safe to release.

        This mechanism does not guarantee exactly-once execution after a crash.
        """
        with self._connect() as conn:
            conn.execute(
                "UPDATE occurrence_claims SET status = ? WHERE claim_id = ?",
                (status, claim_id),
            )

    def reconcile_terminal_occurrence_claims(self) -> int:
        """Release active claims linked to one verified terminal run.

        A claim with no run, multiple linked runs, or a non-terminal run is
        left active. Multiple linked rows remain in the database and are
        logged as ambiguous rather than guessed. The immediate transaction
        serializes concurrent recovery attempts, and the active-status
        predicate makes this operation idempotent.
        """
        conn = self._connect()
        try:
            conn.execute("BEGIN IMMEDIATE")
            terminal_claims = conn.execute(
                """SELECT c.claim_id, MIN(r.status) AS run_status
                   FROM occurrence_claims AS c
                   JOIN schedule_runs AS r ON r.claim_id = c.claim_id
                   WHERE c.status = 'active'
                   GROUP BY c.claim_id
                   HAVING COUNT(*) = 1
                      AND MIN(r.status) IN ('success', 'failed')"""
            ).fetchall()
            ambiguous_claims = conn.execute(
                """SELECT c.claim_id, COUNT(*) AS linked_runs
                   FROM occurrence_claims AS c
                   JOIN schedule_runs AS r ON r.claim_id = c.claim_id
                   WHERE c.status = 'active'
                   GROUP BY c.claim_id
                   HAVING COUNT(*) > 1"""
            ).fetchall()
            for claim in terminal_claims:
                status = (
                    "completed" if claim["run_status"] == "success" else "failed"
                )
                conn.execute(
                    """UPDATE occurrence_claims SET status = ?
                       WHERE claim_id = ? AND status = 'active'""",
                    (status, claim["claim_id"]),
                )
            for claim in ambiguous_claims:
                logging.getLogger(__name__).warning(
                    "Occurrence claim %s has %s linked schedule runs; "
                    "retaining the active claim because ownership is ambiguous.",
                    claim["claim_id"],
                    claim["linked_runs"],
                )
            conn.commit()
            return len(terminal_claims)
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()

    def has_occurrence_claim(self, schedule_id: str, next_run_at: str) -> bool:
        """Return whether this occurrence has ever been claimed."""
        with self._connect() as conn:
            return conn.execute(
                """SELECT 1 FROM occurrence_claims
                   WHERE schedule_id = ? AND next_run_at = ? LIMIT 1""",
                (schedule_id, next_run_at),
            ).fetchone() is not None

    def has_active_claim(self, claim_id: int) -> bool:
        """Return whether a schedule run's linked claim remains active."""
        with self._connect() as conn:
            return conn.execute(
                """SELECT 1 FROM occurrence_claims
                   WHERE claim_id = ? AND status = 'active' LIMIT 1""",
                (claim_id,),
            ).fetchone() is not None

    def has_schedule_run(self, schedule_id: str, planned_time: str) -> bool:
        """Return whether a schedule occurrence already has a run row."""
        with self._connect() as conn:
            return conn.execute(
                """SELECT 1 FROM schedule_runs
                   WHERE schedule_id = ? AND planned_time = ? LIMIT 1""",
                (schedule_id, planned_time),
            ).fetchone() is not None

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

    def recover_stale_schedule_runs_page(
        self, after_rowid: int, limit: int, actual_end: str
    ) -> Optional[int]:
        """Interrupt one bounded page of provably stale schedule runs.

        Rows are visited by stable SQLite rowid keyset pagination. Selection,
        owner checks, and conditional updates share an immediate transaction,
        so a concurrent claim or status update cannot be overwritten. Active
        claims and executions with live or unverifiable owners are retained.
        Returns the last scanned rowid, or None when no rows remain.
        """
        if limit <= 0:
            raise ValueError("Recovery page limit must be positive.")
        conn = self._connect()
        try:
            conn.execute("BEGIN IMMEDIATE")
            rows = conn.execute(
                """SELECT r.rowid AS recovery_rowid, r.schedule_run_id,
                          r.execution_id, e.status AS execution_status,
                          e.owner_pid
                   FROM schedule_runs AS r
                   LEFT JOIN occurrence_claims AS c
                     ON c.claim_id = r.claim_id
                   LEFT JOIN executions AS e
                     ON e.execution_id = r.execution_id
                   WHERE r.rowid > ? AND r.status = 'running'
                     AND (c.claim_id IS NULL OR c.status != 'active')
                   ORDER BY r.rowid ASC
                   LIMIT ?""",
                (int(after_rowid), int(limit)),
            ).fetchall()
            if not rows:
                conn.commit()
                return None

            for row in rows:
                if row["execution_status"] in ("pending", "running"):
                    try:
                        owner_pid = int(row["owner_pid"])
                    except (TypeError, ValueError):
                        # Missing or malformed ownership is uncertainty.
                        continue
                    if self._process_liveness(owner_pid) is not False:
                        continue
                conn.execute(
                    """UPDATE schedule_runs
                       SET status='interrupted', actual_end=?,
                           message='Application stopped'
                       WHERE schedule_run_id=? AND status='running'
                         AND NOT EXISTS (
                             SELECT 1 FROM occurrence_claims AS c
                             WHERE c.claim_id = schedule_runs.claim_id
                               AND c.status = 'active'
                         )""",
                    (actual_end, row["schedule_run_id"]),
                )
            conn.commit()
            return int(rows[-1]["recovery_rowid"])
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()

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
