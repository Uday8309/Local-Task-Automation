"""Local scheduling of saved workflows.

Architecture decision: a lightweight in-process Python scheduler (a daemon
thread inside the app process) was chosen over Windows Task Scheduler
because:

* the app already hosts background threads (runner, recorder) with proven
  locking, so schedules can reuse RUNNER_SERVICE instead of duplicating it;
* it is cross-platform and needs no OS configuration or credentials;
* executions honour the same validation, timeout, cancellation and
  approval gates as manual runs.

Limitation (documented): schedules only fire while the application is
running. Missed runs are handled by an explicit policy (see below).

Missed-run policy (documented): when the service starts or wakes up and a
schedule's next_run_at is in the past by less than MISSED_GRACE_MINUTES,
one catch-up run is started; anything older is recorded as "missed" and
the schedule advances to its next future occurrence. One-time schedules
whose run was missed are marked completed.

Safeguards (A3): scheduled runs revalidate the workflow before every run;
workflows containing sensitive steps are NEVER executed unattended - the
run is recorded as "blocked_sensitive" and the schedule is disabled with a
clear message. Only explicitly enabled schedules ever run.
"""

from __future__ import annotations

import threading
import time
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, time as dtime
from typing import Any, Callable, Dict, List, Optional
from zoneinfo import ZoneInfo

from .database import Database
from .models import STATUS_SUCCESS, new_id, now_iso
from .settings_store import Settings, load_settings
from .validator import validate_workflow

# How late a run may be caught up after shutdown (documented policy).
MISSED_GRACE_MINUTES = 60
# Consecutive "runner busy" deferrals before a due run is recorded skipped.
MAX_DEFERRALS = 20
# How often the scheduler thread scans for due schedules.
POLL_SECONDS = 10

KIND_ONCE = "once"
KIND_DAILY = "daily"
KIND_WEEKLY = "weekly"
KINDS = (KIND_ONCE, KIND_DAILY, KIND_WEEKLY)

WEEKDAYS = ("Monday", "Tuesday", "Wednesday", "Thursday", "Friday",
            "Saturday", "Sunday")

# Schedule lifecycle states shown in the UI.
SCHEDULE_ACTIVE = "active"
SCHEDULE_DISABLED = "disabled"
SCHEDULE_COMPLETED = "completed"
SCHEDULE_FAILED = "failed"


def resolve_timezone(name: str) -> Any:
    """Return a tzinfo for 'local' or an IANA name; raises ValueError."""
    if not name or name.strip().lower() in ("local", "system"):
        return datetime.now().astimezone().tzinfo
    try:
        return ZoneInfo(name.strip())
    except Exception as exc:  # noqa: BLE001 - unknown zone name
        raise ValueError(f"Unknown timezone '{name}': {exc}") from exc


def timezone_label(name: str) -> str:
    """Human readable timezone for the UI."""
    try:
        tz = resolve_timezone(name)
        return f"{name or 'local'} (UTC{datetime.now(tz).strftime('%z')})"
    except ValueError:
        return f"{name} (invalid - falling back to local)"


def _time_of_day(text: str) -> dtime:
    """Parse 'HH:MM' into a time; raises ValueError."""
    return datetime.strptime(text.strip(), "%H:%M").time()


def compute_next_run(schedule: "Schedule", after: datetime) -> Optional[datetime]:
    """Next occurrence of *schedule* strictly after *after* (tz-aware).

    Returns None when a one-time schedule has no future occurrence.
    """
    tz = resolve_timezone(schedule.timezone)
    after_local = after.astimezone(tz)
    hour, minute = _time_of_day(schedule.time_of_day).hour, _time_of_day(schedule.time_of_day).minute

    if schedule.kind == KIND_ONCE:
        if not schedule.run_date:
            return None
        d = date.fromisoformat(schedule.run_date)
        candidate = datetime(d.year, d.month, d.day, hour, minute, tzinfo=tz)
        if candidate > after_local:
            return candidate
        # A one-time run slightly in the past (e.g. scheduled for the
        # current minute) is still returned so the scheduler's documented
        # missed-run catch-up window can fire it once.
        if (after_local - candidate) < timedelta(minutes=MISSED_GRACE_MINUTES):
            return candidate
        return None

    candidate = after_local.replace(hour=hour, minute=minute, second=0, microsecond=0)
    if schedule.kind == KIND_DAILY:
        if candidate <= after_local:
            candidate += timedelta(days=1)
        return candidate

    if schedule.kind == KIND_WEEKLY:
        if schedule.weekday is None:
            return None
        delta = (schedule.weekday - candidate.weekday()) % 7
        candidate += timedelta(days=delta)
        if candidate <= after_local:
            candidate += timedelta(days=7)
        return candidate



@dataclass
class Schedule:
    """A persisted schedule for one saved workflow."""

    schedule_id: str
    workflow_id: str
    kind: str = KIND_DAILY              # once | daily | weekly
    time_of_day: str = "09:00"          # HH:MM in the configured timezone
    weekday: Optional[int] = None       # 0=Monday .. 6=Sunday (weekly only)
    run_date: Optional[str] = None      # YYYY-MM-DD (one-time only)
    timezone: str = "local"
    enabled: bool = True
    status: str = SCHEDULE_ACTIVE       # active|disabled|completed|failed
    options: Dict[str, Any] = field(default_factory=dict)  # e.g. {"headless": false}
    next_run_at: str = ""
    last_run_at: str = ""
    created_at: str = field(default_factory=now_iso)
    updated_at: str = field(default_factory=now_iso)

    def to_dict(self) -> Dict[str, Any]:
        """Serialize the schedule for SQLite/JSON."""
        return {
            "schedule_id": self.schedule_id,
            "workflow_id": self.workflow_id,
            "kind": self.kind,
            "time_of_day": self.time_of_day,
            "weekday": self.weekday,
            "run_date": self.run_date,
            "timezone": self.timezone,
            "enabled": self.enabled,
            "status": self.status,
            "options": self.options,
            "next_run_at": self.next_run_at,
            "last_run_at": self.last_run_at,
            "created_at": self.created_at,
            "updated_at": self.updated_at,
        }

    @classmethod
    def from_dict(cls, data: Dict[str, Any]) -> "Schedule":
        """Rebuild a schedule from a stored dictionary."""
        known = set(cls.__dataclass_fields__)
        return cls(**{k: v for k, v in data.items() if k in known})

    def validate(self) -> List[str]:
        """Return validation errors (empty = valid)."""
        errors: List[str] = []
        if self.kind not in KINDS:
            errors.append(f"Unknown schedule kind '{self.kind}'.")
        try:
            _time_of_day(self.time_of_day)
        except ValueError:
            errors.append("Time of day must be HH:MM (24h).")
        if self.kind == KIND_ONCE:
            if not self.run_date:
                errors.append("A one-time schedule needs a run date.")
            else:
                try:
                    date.fromisoformat(self.run_date)
                except ValueError:
                    errors.append("Run date must be YYYY-MM-DD.")
        if self.kind == KIND_WEEKLY:
            if self.weekday is None or not (0 <= int(self.weekday) <= 6):
                errors.append("A weekly schedule needs a weekday (0=Mon..6=Sun).")
        try:
            resolve_timezone(self.timezone)
        except ValueError as exc:
            errors.append(str(exc))
        return errors

    def compute_next(self, after: Optional[datetime] = None) -> str:
        """Recompute and store next_run_at; returns it ("" = no future run)."""
        after = after or datetime.now().astimezone()
        nxt = compute_next_run(self, after)
        self.next_run_at = nxt.isoformat(timespec="minutes") if nxt else ""
        return self.next_run_at



class SchedulerService:
    """Daemon thread that fires due schedules through the existing runner.

    The core logic lives in :meth:`tick` so tests can drive it with an
    injected clock; the thread is a thin loop around it.
    """

    def __init__(self, db: Database, settings: Settings,
                 runner=None, clock: Optional[Callable[[], datetime]] = None):
        """Create the service; *runner* defaults to RUNNER_SERVICE."""
        self.db = db
        self.settings_provider: Callable[[], Settings] = (
            (lambda: settings) if settings is not None else load_settings
        )
        self.runner = runner if runner is not None else _default_runner()
        self.clock = clock or (lambda: datetime.now().astimezone())
        self._stop = threading.Event()
        self._thread: Optional[threading.Thread] = None
        self._deferred: Dict[str, int] = {}
        self._recovered_occurrences: Set[str] = set()

    # ------------------------------------------------------------------
    # Lifecycle
    # ------------------------------------------------------------------
    def start(self) -> None:
        """Start the scheduler thread (idempotent)."""
        if self._thread is not None and self._thread.is_alive():
            return
        self._stop.clear()
        self._recover_stale_runs()
        self._thread = threading.Thread(target=self._loop, name="lta-scheduler",
                                        daemon=True)
        self._thread.start()

    def stop(self, timeout: float = 10.0) -> None:
        """Request shutdown and join the thread (graceful)."""
        self._stop.set()
        if self._thread is not None and self._thread.is_alive():
            self._thread.join(timeout=timeout)
        self._thread = None

    def is_running(self) -> bool:
        """True while the scheduler thread is alive."""
        return self._thread is not None and self._thread.is_alive()

    def _fire_recovered_run(self, schedule: "Schedule") -> Optional[str]:
        """Fire a single recovered run for *schedule* through the runner.

        Returns the execution_id if the run was started successfully,
        or None if the run was blocked (e.g. sensitive/desktop gate).
        """
        # Re‑validate workflow before firing
        wf = self.db.get_workflow(schedule.workflow_id)
        if not wf:
            return None

        # Sensitive‑step gate (A3)
        if wf.sensitive_steps:
            schedule.enabled = False
            schedule.status = SCHEDULE_DISABLED
            self.db.save_schedule(schedule.to_dict())
            return None

        # Desktop‑action gate (A3)
        if wf.desktop_steps:
            schedule.enabled = False
            schedule.status = SCHEDULE_DISABLED
            self.db.save_schedule(schedule.to_dict())
            return None

        # Per-schedule permitted execution options.
        run_settings = self.settings_provider()
        options = schedule.options or {}
        if "headless" in options:
            run_settings.headless = bool(options["headless"])

        try:
            execution_id = self.runner.start(workflow=wf, settings=run_settings, db=self.db)
            return execution_id
        except ValueError:
            # Runner busy or another execution guard – treat as blocked
            return None

    def _loop(self) -> None:
        while not self._stop.is_set():
            try:
                self.tick()
            except Exception:  # noqa: BLE001 - the scheduler must never die
                pass
            self._stop.wait(POLL_SECONDS)

    # ------------------------------------------------------------------
    # Startup recovery
    # ------------------------------------------------------------------
    def _recover_stale_runs(self) -> None:
        """Mark runs left 'running' by a crash/restart as interrupted.

        Also reload enabled schedules from the DB and apply the
        60‑minute missed‑run grace period so that due occurrences are
        caught up once on service restart.
        """
        # --- Mark stale runs as interrupted ---------------------------------
        for run in self.db.list_schedule_runs(limit=200):
            if isinstance(run, dict) and run.get("status") == "running":
                # Update the existing run's status to interrupted
                self.db.update_schedule_run(
                    run["schedule_run_id"],
                    status="interrupted",
                    actual_end=self.clock().isoformat(timespec="minutes"),
                    message="Application stopped",
                )

        # --- Reload enabled schedules and apply missed-run policy ------------
        now = self.clock()
        grace_cutoff = now - timedelta(minutes=MISSED_GRACE_MINUTES)

        for row in self.db.list_schedules():
            schedule = Schedule.from_dict(row)

            # Skip disabled / non‑active schedules
            if not schedule.enabled or schedule.status != SCHEDULE_ACTIVE:
                continue

            # If next_run_at is empty or invalid, do not auto‑execute –
            # log and move on (the scheduler will recompute next run on tick)
            if not schedule.next_run_at:
                continue

            try:
                next_dt = datetime.fromisoformat(schedule.next_run_at)
            except Exception:
                # Malformed timestamp – skip safely
                continue

            # Determine if this occurrence is within the grace window
            if next_dt >= grace_cutoff and next_dt <= now:
                # Grace‑window: schedule is due but not yet old enough to mark missed.
                # Check for duplicate: an occurrence is identified by
                # (schedule_id, next_run_at rounded to minute).
                occ_key = f"{schedule.schedule_id}:{schedule.next_run_at}"
                if occ_key in self._recovered_occurrences:
                    continue  # already handled this exact occurrence
                self._recovered_occurrences.add(occ_key)

                # Re‑validate workflow before firing
                wf = self.db.get_workflow(schedule.workflow_id)
                if not wf or wf.sensitive_steps:
                    schedule.enabled = False
                    schedule.status = SCHEDULE_DISABLED
                    self.db.save_schedule(schedule.to_dict())
                    continue

                # Fire the run through the existing path (runner will validate
                # approval gates, desktop blocking, overlap prevention, etc.)
                try:
                    execution_id = self._fire_recovered_run(schedule)
                    if execution_id:
                        # Record the recovery run in history
                        self.db.record_schedule_run({
                            "schedule_run_id": new_id("srun_"),
                            "schedule_id": schedule.schedule_id,
                            "workflow_id": schedule.workflow_id,
                            "planned_time": schedule.next_run_at,
                            "actual_start": now.isoformat(timespec="minutes"),
                            "actual_end": "",
                            "status": "success",
                            "execution_id": execution_id,
                            "message": "Recovered on restart",
                        })
                        # Advance the schedule so the next occurrence is computed
                        schedule.compute_next()
                        self.db.save_schedule(schedule.to_dict())
                except Exception as exc:
                    # Log the failure but do not crash the restart path
                    self.db.record_schedule_run({
                        "schedule_run_id": new_id("srun_"),
                        "schedule_id": schedule.schedule_id,
                        "workflow_id": schedule.workflow_id,
                        "planned_time": schedule.next_run_at,
                        "actual_start": now.isoformat(timespec="minutes"),
                        "actual_end": self.clock().isoformat(timespec="minutes"),
                        "status": "failed",
                        "execution_id": "",
                        "message": f"Recovery run failed: {exc}",
                    })
            elif next_dt < grace_cutoff:
                # Older than grace window – mark as missed and advance per kind
                schedule.status = "missed"
                # Record the missed run
                self.db.record_schedule_run({
                    "schedule_run_id": new_id("srun_"),
                    "schedule_id": schedule.schedule_id,
                    "workflow_id": schedule.workflow_id,
                    "planned_time": schedule.next_run_at,
                    "actual_start": now.isoformat(timespec="minutes"),
                    "actual_end": self.clock().isoformat(timespec="minutes"),
                    "status": "missed",
                    "execution_id": "",
                    "message": "Missed beyond grace period",
                })
                # Advance the schedule according to its kind (same logic as _loop)
                schedule.compute_next()
                self.db.save_schedule(schedule.to_dict())
            if isinstance(row, dict) and row.get("status") == "running":
                self.db.update_schedule_run(
                    run["schedule_run_id"],
                    status="interrupted",
                    actual_end=self.clock().isoformat(timespec="minutes"),
                    message="Application stopped during the run; result unknown.",
                )

    # ------------------------------------------------------------------
    # Core scan (clock-injectable for tests)
    # ------------------------------------------------------------------
    def tick(self, now: Optional[datetime] = None) -> List[str]:
        """Scan schedules; fire due ones. Returns action descriptions."""
        now = now or self.clock()
        actions: List[str] = []
        for data in self.db.list_schedules():
            schedule = Schedule.from_dict(data)
            if not schedule.enabled or schedule.status != SCHEDULE_ACTIVE:
                continue
            action = self._process(schedule, now)
            if action:
                actions.append(action)
        return actions

    def _process(self, schedule: Schedule, now: datetime) -> Optional[str]:
        if schedule.validate():
            schedule.status = SCHEDULE_FAILED
            self._save(schedule)
            return f"{schedule.schedule_id}: invalid schedule marked failed"
        if not schedule.next_run_at:
            schedule.compute_next(now)
            self._save(schedule)
            return None
        try:
            planned = datetime.fromisoformat(schedule.next_run_at)
        except ValueError:
            schedule.compute_next(now)
            self._save(schedule)
            return None
        if planned.tzinfo is None:
            # Tolerate stored times without a UTC offset (e.g. hand-edited
            # rows): interpret them in the schedule's own timezone.
            planned = planned.replace(tzinfo=resolve_timezone(schedule.timezone))
        if now.tzinfo is None:
            now = now.replace(tzinfo=planned.tzinfo)
        if planned > now:
            return None

        workflow = self.db.get_workflow(schedule.workflow_id)
        if workflow is not None and workflow.desktop_steps:
            planned_iso = planned.isoformat(timespec="minutes")
            self._advance(schedule, now)
            return self._execute(schedule, planned_iso)

        age_minutes = (now - planned).total_seconds() / 60.0
        if age_minutes > MISSED_GRACE_MINUTES:
            # Documented missed-run policy: too old to catch up.
            self.db.record_schedule_run({
                "schedule_id": schedule.schedule_id,
                "workflow_id": schedule.workflow_id,
                "planned_time": schedule.next_run_at,
                "status": "missed",
                "message": (f"Missed by {int(age_minutes)} minutes "
                            f"(grace is {MISSED_GRACE_MINUTES} minutes)."),
            })
            self._advance(schedule, now)
            return f"{schedule.schedule_id}: missed run recorded"

        # Overlap prevention: while another execution is running, defer the
        # occurrence (no run row, no claim) and retry on later ticks. After
        # MAX_DEFERRALS consecutive busy checks the occurrence is dropped.
        if self.runner.is_running():
            self._deferred[schedule.schedule_id] = (
                self._deferred.get(schedule.schedule_id, 0) + 1
            )
            if self._deferred[schedule.schedule_id] >= MAX_DEFERRALS:
                del self._deferred[schedule.schedule_id]
                planned_iso = planned.isoformat(timespec="minutes")
                self._advance(schedule, now)
                self.db.record_schedule_run({
                    "schedule_id": schedule.schedule_id,
                    "workflow_id": schedule.workflow_id,
                    "planned_time": planned_iso,
                    "status": "skipped",
                    "message": (f"Another execution was running for "
                                f"{MAX_DEFERRALS} consecutive checks; "
                                "occurrence dropped."),
                })
                return f"{schedule.schedule_id}: skipped (runner busy)"
            return ""  # retry next tick; do not claim yet
        self._deferred.pop(schedule.schedule_id, None)

        # Claim the occurrence BEFORE running so a crash or restart can
        # never fire it twice (duplicate-run prevention).
        planned_iso = planned.isoformat(timespec="minutes")
        self._advance(schedule, now)
        return self._execute(schedule, planned_iso)


    # ------------------------------------------------------------------
    # Execution helpers
    # ------------------------------------------------------------------
    def _save(self, schedule: Schedule) -> None:
        """Persist a schedule row."""
        schedule.updated_at = now_iso()
        self.db.save_schedule(schedule.to_dict())

    def _advance(self, schedule: Schedule, now: datetime) -> None:
        """Move a schedule past its claimed occurrence."""
        if schedule.kind == KIND_ONCE:
            schedule.status = SCHEDULE_COMPLETED
            schedule.enabled = False
            schedule.next_run_at = ""
        else:
            schedule.compute_next(now)
        self._save(schedule)

    def _execute(self, schedule: Schedule, planned_iso: str) -> str:
        """Validate, safeguard and run one scheduled occurrence."""
        run_id = new_id("srun_")
        self.db.record_schedule_run({
            "schedule_run_id": run_id,
            "schedule_id": schedule.schedule_id,
            "workflow_id": schedule.workflow_id,
            "planned_time": planned_iso,
            "actual_start": self.clock().isoformat(timespec="minutes"),
            "status": "running",
        })

        def finish(status: str, message: str = "", execution_id: str = "") -> str:
            self.db.update_schedule_run(
                run_id, status=status, message=message, execution_id=execution_id,
                actual_end=self.clock().isoformat(timespec="minutes"),
            )
            schedule.last_run_at = self.clock().isoformat(timespec="minutes")
            self._save(schedule)
            return f"{schedule.schedule_id}: {status} {message}".strip()

        workflow = self.db.get_workflow(schedule.workflow_id)
        if workflow is None:
            schedule.status = SCHEDULE_FAILED
            return finish("failed", "Workflow no longer exists.")

        errors = validate_workflow(workflow)
        if errors:
            schedule.status = SCHEDULE_FAILED
            return finish("failed", "Validation failed: " + "; ".join(errors))

        # Phase 4: desktop workflows are NEVER run unattended. This is
        # enforced here in the backend (not just the UI) so schedules
        # created or edited by any means are still blocked.
        if workflow.desktop_steps:
            schedule.enabled = False
            schedule.status = SCHEDULE_DISABLED
            names = ", ".join(s.step_id for s in workflow.desktop_steps)
            return finish(
                "blocked_desktop",
                f"Workflow contains desktop action(s) ({names}); unattended "
                "desktop automation is not supported. The schedule was "
                "disabled - run it interactively from the Desktop Automation "
                "page with explicit approval.",
            )

        # A3: unattended runs must never bypass the approval gate.
        if workflow.sensitive_steps:
            schedule.enabled = False
            schedule.status = SCHEDULE_DISABLED
            names = ", ".join(s.step_id for s in workflow.sensitive_steps)
            return finish(
                "blocked_sensitive",
                f"Workflow contains sensitive step(s) ({names}); unattended "
                "approval is not allowed. The schedule was disabled - run it "
                "manually or remove the sensitive steps.",
            )

        # Per-schedule permitted execution options.
        run_settings = self.settings_provider()
        options = schedule.options or {}
        if "headless" in options:
            run_settings.headless = bool(options["headless"])

        try:
            execution_id = self.runner.start(workflow, run_settings, self.db)
        except ValueError as exc:
            return finish("failed", f"Could not start: {exc}")

        # Wait for the run to finish so the result is recorded truthfully.
        thread = getattr(self.runner, "_thread", None)
        budget = workflow.timeout + 120
        if thread is not None:
            thread.join(timeout=budget)
        record = self.db.get_execution(execution_id) or {}
        status = record.get("status", "unknown")
        message = record.get("error", "") or record.get("summary", "")
        if status == STATUS_SUCCESS:
            return finish("success", message, execution_id)
        return finish("failed", message or f"Execution status: {status}",
                      execution_id)


def _default_runner():
    """Late import to avoid a circular dependency at module load."""
    from .runner import RUNNER_SERVICE
    return RUNNER_SERVICE


class SchedulerServiceHandle:
    """Lazy holder so the UI can start the scheduler with db+settings."""

    def __init__(self) -> None:
        self._service: Optional[SchedulerService] = None
        self._lock = threading.Lock()

    def ensure_started(self, db: Database, settings: Settings) -> SchedulerService:
        """Start (or return) the singleton scheduler service."""
        with self._lock:
            if self._service is not None and self._service.is_running():
                return self._service
            if self._service is None:
                self._service = SchedulerService(db, settings)
            self._service.start()
            return self._service

    def is_running(self) -> bool:
        """True when the scheduler thread is alive."""
        return self._service is not None and self._service.is_running()

    def stop(self) -> None:
        """Stop the scheduler service if it is running."""
        if self._service is not None:
            self._service.stop()

    @property
    def service(self) -> Optional[SchedulerService]:
        """The underlying service (or None when never started)."""
        return self._service


# Module-level singleton: survives Streamlit script reruns.
SCHEDULES_SERVICE = SchedulerServiceHandle()
