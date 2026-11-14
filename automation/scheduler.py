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

import logging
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
STALE_RUN_RECOVERY_PAGE_SIZE = 200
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
        self._lifecycle_lock = threading.Lock()
        self._shutdown_requested = False
        self._starting = False
        self._startup_finished = threading.Event()
        self._startup_finished.set()
        self._deferred: Dict[str, int] = {}
        self._recovered_occurrences: Set[str] = set()

    # ------------------------------------------------------------------
    # Lifecycle
    # ------------------------------------------------------------------
    def start(self) -> None:
        """Start the scheduler thread (idempotent)."""
        with self._lifecycle_lock:
            if self._shutdown_requested:
                raise RuntimeError("The scheduler service is shutting down.")
            if self._starting:
                return
            if self._thread is not None and self._thread.is_alive():
                if self._stop.is_set():
                    raise RuntimeError(
                        "Scheduler shutdown is still in progress; "
                        "cannot start another scheduler thread."
                    )
                return

            self._thread = None
            self._stop.clear()
            self._starting = True
            self._startup_finished.clear()
        try:
            self._recover_stale_runs()
            with self._lifecycle_lock:
                if self._shutdown_requested or self._stop.is_set():
                    return
                thread = threading.Thread(
                    target=self._loop, name="lta-scheduler", daemon=True
                )
                self._thread = thread
                thread.start()
        except Exception:
            with self._lifecycle_lock:
                self._thread = None
                self._stop.set()
            raise
        finally:
            with self._lifecycle_lock:
                self._starting = False
                self._startup_finished.set()

    def stop(self, timeout: float = 10.0) -> bool:
        """Request shutdown and join; return whether the thread has stopped."""
        with self._lifecycle_lock:
            self._stop.set()
        return self.wait_stopped(timeout)

    def request_shutdown(self, timeout: Optional[float] = None) -> bool:
        """Boundedly stop polling and prevent this service from restarting."""
        deadline = None if timeout is None else time.monotonic() + max(0.0, timeout)
        acquired = (
            self._lifecycle_lock.acquire()
            if timeout is None
            else self._lifecycle_lock.acquire(timeout=max(0.0, timeout))
        )
        if not acquired:
            return False
        try:
            if self._shutdown_requested:
                return True
            self._shutdown_requested = True
            self._stop.set()
            return deadline is None or time.monotonic() <= deadline
        finally:
            self._lifecycle_lock.release()

    def wait_stopped(self, timeout: Optional[float] = None) -> bool:
        """Wait boundedly for the scheduler without holding its lifecycle lock."""
        deadline = None if timeout is None else time.monotonic() + max(0.0, timeout)
        remaining = (
            None if deadline is None
            else max(0.0, deadline - time.monotonic())
        )
        if not self._startup_finished.wait(remaining):
            return False
        remaining = (
            None if deadline is None
            else max(0.0, deadline - time.monotonic())
        )
        acquired = (
            self._lifecycle_lock.acquire()
            if remaining is None
            else self._lifecycle_lock.acquire(timeout=remaining)
        )
        if not acquired:
            return False
        try:
            thread = self._thread
        finally:
            self._lifecycle_lock.release()
        if thread is None:
            return True
        if thread is threading.current_thread():
            return False
        remaining = (
            None if deadline is None
            else max(0.0, deadline - time.monotonic())
        )
        thread.join(timeout=remaining)
        if thread.is_alive():
            logging.getLogger(__name__).warning(
                "Scheduler shutdown is incomplete; scheduler thread "
                "remains alive after %s seconds.",
                timeout,
            )
            return False
        remaining = (
            None if deadline is None
            else max(0.0, deadline - time.monotonic())
        )
        acquired = (
            self._lifecycle_lock.acquire()
            if remaining is None
            else self._lifecycle_lock.acquire(timeout=remaining)
        )
        if not acquired:
            return False
        try:
            if self._thread is thread:
                self._thread = None
        finally:
            self._lifecycle_lock.release()
        return True

    def shutdown(self, timeout: float = 30.0) -> bool:
        """Stop permanently and wait boundedly for the scheduler thread."""
        deadline = time.monotonic() + max(0.0, timeout)
        requested = self.request_shutdown(
            timeout=max(0.0, deadline - time.monotonic())
        )
        stopped = self.wait_stopped(timeout=max(0.0, deadline - time.monotonic()))
        return requested and stopped

    def is_running(self) -> bool:
        """True while the scheduler thread is alive."""
        return self._thread is not None and self._thread.is_alive()

    def _loop(self) -> None:
        while not self._stop.is_set():
            try:
                self.tick()
            except Exception:  # noqa: BLE001 - a tick failure must not stop polling
                logging.getLogger(__name__).exception(
                    "Scheduler tick failed on thread %s; continuing scheduler loop.",
                    threading.current_thread().name,
                )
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
        # Reconcile claims independently of replay. Only a single linked
        # success/failed row proves that the occurrence reached a terminal
        # outcome; uncertain and unlinked claims remain active.
        self.db.reconcile_terminal_occurrence_claims()

        # --- Mark all provably stale, unclaimed runs as interrupted ---------
        # The database scans bounded stable rowid pages and applies each page
        # atomically. Uncertain claims and live/unverifiable execution owners
        # stay untouched; this path never replays a workflow.
        after_rowid = 0
        recovery_end = self.clock().isoformat(timespec="minutes")
        while True:
            next_rowid = self.db.recover_stale_schedule_runs_page(
                after_rowid,
                STALE_RUN_RECOVERY_PAGE_SIZE,
                recovery_end,
            )
            if next_rowid is None:
                break
            after_rowid = next_rowid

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
            if next_dt.tzinfo is None:
                next_dt = next_dt.replace(tzinfo=resolve_timezone(schedule.timezone))
            if now.tzinfo is None:
                now = now.replace(tzinfo=next_dt.tzinfo)

            # Determine if this occurrence is within the grace window
            if next_dt >= grace_cutoff and next_dt <= now:
                # Grace-window catch-up is safe only when this occurrence was
                # never claimed and has no existing run, including an
                # interrupted run whose outcome is uncertain.
                occ_key = f"{schedule.schedule_id}:{schedule.next_run_at}"
                if occ_key in self._recovered_occurrences:
                    continue  # already handled this exact occurrence
                self._recovered_occurrences.add(occ_key)
                planned_iso = next_dt.isoformat(timespec="minutes")
                if (
                    self.db.has_occurrence_claim(
                        schedule.schedule_id, schedule.next_run_at
                    )
                    or self.db.has_schedule_run(schedule.schedule_id, planned_iso)
                    or self.db.has_schedule_run(
                        schedule.schedule_id, schedule.next_run_at
                    )
                ):
                    continue

                # Use the normal claim/advance/run path. Its unique occurrence
                # claim arbitrates recovery across scheduler instances.
                self._process(schedule, now)
            elif next_dt < grace_cutoff:
                planned_iso = next_dt.isoformat(timespec="minutes")
                if (
                    self.db.has_occurrence_claim(
                        schedule.schedule_id, schedule.next_run_at
                    )
                    or self.db.has_schedule_run(schedule.schedule_id, planned_iso)
                    or self.db.has_schedule_run(
                        schedule.schedule_id, schedule.next_run_at
                    )
                ):
                    continue
                # Older than grace window – mark as missed and advance per kind
                expected_next_run_at = schedule.next_run_at
                schedule.status = "missed"
                schedule.compute_next(now)
                schedule.updated_at = now_iso()
                self.db.record_missed_occurrence(
                    schedule_data=schedule.to_dict(),
                    run_data={
                        "schedule_run_id": new_id("srun_"),
                        "schedule_id": schedule.schedule_id,
                        "workflow_id": schedule.workflow_id,
                        "planned_time": expected_next_run_at,
                        "actual_start": now.isoformat(timespec="minutes"),
                        "actual_end": self.clock().isoformat(timespec="minutes"),
                        "status": "missed",
                        "execution_id": "",
                        "message": "Missed beyond grace period",
                    },
                    expected_next_run_at=expected_next_run_at,
                    now=now,
                )

    # ------------------------------------------------------------------
    # Core scan (clock-injectable for tests)
    # ------------------------------------------------------------------
    def tick(self, now: Optional[datetime] = None) -> List[str]:
        """Scan schedules; fire due ones. Returns action descriptions."""
        now = now or self.clock()
        actions: List[str] = []
        for data in self.db.list_schedules():
            if self._stop.is_set():
                break
            schedule = Schedule.from_dict(data)
            if not schedule.enabled or schedule.status != SCHEDULE_ACTIVE:
                continue
            action = self._process(schedule, now)
            if action:
                actions.append(action)
        return actions

    def _process(self, schedule: Schedule, now: datetime) -> Optional[str]:
        if self._stop.is_set():
            return None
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

        # Phase 4: desktop workflows are NEVER run unattended.
        # Enforce this in the backend so schedules created or edited by any means
        # are still blocked, even before the missed-run policy is applied.
        workflow = self.db.get_workflow(schedule.workflow_id)
        if workflow and workflow.desktop_steps:
            schedule.enabled = False
            schedule.status = SCHEDULE_DISABLED
            names = ", ".join(s.step_id for s in workflow.desktop_steps)
            # Claim the occurrence so we can record a run with a claim_id.
            # If the run row is recorded but the schedule save fails, the blocked
            # terminal state is already authoritative and the claim must still be
            # released. If the row itself cannot be recorded, use the pre-start
            # failure policy because the workflow never started and the claim must
            # not remain active.
            claim_id = self.db.claim_occurrence(
                {"schedule_id": schedule.schedule_id, "next_run_at": schedule.next_run_at},
                now,
            )
            if claim_id is None:
                # Another instance already claimed this occurrence
                return f"{schedule.schedule_id}: skipped (already claimed)"
            run_data = {
                "schedule_run_id": new_id("srun_"),
                "schedule_id": schedule.schedule_id,
                "workflow_id": schedule.workflow_id,
                "planned_time": planned.isoformat(timespec="minutes"),
                "status": "blocked_desktop",
                "message": f"Workflow contains desktop action(s) ({names}); unattended desktop automation is not supported. The schedule was disabled - run it interactively from the Desktop Automation page with explicit approval.",
                "claim_id": claim_id,
            }
            try:
                self.db.record_schedule_run(run_data)
            except Exception as exc:
                logging.getLogger(__name__).exception(
                    "Could not record blocked desktop occurrence %s; using the "
                    "known-not-started failure policy.",
                    schedule.schedule_id,
                )
                return self._record_prestart_failure(
                    schedule,
                    run_data,
                    claim_id,
                    RuntimeError(
                        f"Blocked desktop record failed: "
                        f"{type(exc).__name__}: {exc}"
                    ),
                    expected_next_run_at=schedule.next_run_at,
                    failure_schedule_next_run_at=schedule.next_run_at,
                )
            try:
                self._save(schedule)
            except Exception as exc:
                logging.getLogger(__name__).exception(
                    "Could not persist blocked desktop schedule %s; treating it as "
                    "a known-not-started failure because the workflow never ran.",
                    schedule.schedule_id,
                )
                return self._record_prestart_failure(
                    schedule,
                    run_data,
                    claim_id,
                    RuntimeError(
                        f"Blocked desktop schedule save failed: "
                        f"{type(exc).__name__}: {exc}"
                    ),
                    expected_next_run_at=schedule.next_run_at,
                    failure_schedule_next_run_at=schedule.next_run_at,
                )
            self._safe_release_claim(claim_id, status="released")
            return f"{schedule.schedule_id}: blocked_desktop"

        planned_iso = planned.isoformat(timespec="minutes")
        if (
            self.db.has_occurrence_claim(schedule.schedule_id, schedule.next_run_at)
            or self.db.has_schedule_run(schedule.schedule_id, planned_iso)
            or self.db.has_schedule_run(
                schedule.schedule_id, schedule.next_run_at
            )
        ):
            return f"{schedule.schedule_id}: skipped (occurrence already claimed)"

        age_minutes = (now - planned).total_seconds() / 60.0
        if age_minutes > MISSED_GRACE_MINUTES:
            # Documented missed-run policy: too old to catch up.
            expected_next_run_at = schedule.next_run_at
            if schedule.kind == KIND_ONCE:
                schedule.status = SCHEDULE_COMPLETED
                schedule.enabled = False
                schedule.next_run_at = ""
            else:
                schedule.compute_next(now)
            schedule.updated_at = now_iso()
            recorded = self.db.record_missed_occurrence(
                schedule_data=schedule.to_dict(),
                run_data={
                    "schedule_id": schedule.schedule_id,
                    "workflow_id": schedule.workflow_id,
                    "planned_time": expected_next_run_at,
                    "status": "missed",
                    "message": (f"Missed by {int(age_minutes)} minutes "
                                f"(grace is {MISSED_GRACE_MINUTES} minutes)."),
                },
                expected_next_run_at=expected_next_run_at,
                now=now,
            )
            if not recorded:
                return f"{schedule.schedule_id}: skipped (occurrence already claimed)"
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

        # Atomically claim this occurrence before executing.
        # Only one scheduler instance (across all processes) may claim a given
        # (schedule_id, next_run_at) pair.  If the claim fails another instance
        # already owns it; we skip here so that workflow is never started twice.
        #
        # Lifecycle invariant: claim → advance → execute → release.
        # The claim is acquired before advancing next_run_at and starting the
        # workflow.  Claim release is performed by existing code after workflow
        # completion; it is NOT automatically handled here.
        #
        # A failed claim causes the occurrence to be skipped without advancing
        # the schedule or executing the workflow.  Do not release a claim
        # merely because it is old, its claimant process ID is no longer
        # present, or a matching run row cannot be found; this mechanism does
        # not guarantee exactly-once execution after a crash.
        claimed_next_run_at = schedule.next_run_at
        planned_iso = planned.isoformat(timespec="minutes")
        run_id = new_id("srun_")
        run_data = {
            "schedule_run_id": run_id,
            "schedule_id": schedule.schedule_id,
            "workflow_id": schedule.workflow_id,
            "planned_time": planned_iso,
            "actual_start": self.clock().isoformat(timespec="minutes"),
            "status": "running",
            "claim_id": None,
        }
        claim_id = self.db.claim_occurrence(
            {
                "schedule_id": schedule.schedule_id,
                "next_run_at": claimed_next_run_at,
            },
            now,
        )
        if claim_id is None:
            # Another instance already claimed this occurrence.
            # Do not advance or execute; the claiming instance owns it.
            return f"{schedule.schedule_id}: skipped (already claimed)"

        # Claim succeeded – proceed to advance and execute.
        run_data["claim_id"] = claim_id
        try:
            if schedule.kind == KIND_ONCE:
                schedule.status = SCHEDULE_COMPLETED
                schedule.enabled = False
                schedule.next_run_at = ""
            else:
                schedule.compute_next(now)
            self.db.advance_and_record_run(
                schedule_data=schedule.to_dict(),
                run_data=run_data,
            )
        except Exception as exc:
            return self._record_prestart_failure(
                schedule,
                run_data,
                claim_id,
                exc,
                expected_next_run_at=claimed_next_run_at,
                failure_schedule_next_run_at=claimed_next_run_at,
            )
        return self._execute(
            schedule, planned_iso, claim_id, run_id, run_data,
            claimed_next_run_at,
        )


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

    def _safe_release_claim(
        self, claim_id: Optional[str], status: str = "released"
    ) -> None:
        """Resolve an active claim without leaving it silently stuck."""
        if claim_id is None:
            return
        try:
            self.db.release_claim(claim_id, status=status)
            return
        except Exception:
            logging.getLogger(__name__).exception(
                "Could not release claim %s with status %s; updating it in-place.",
                claim_id,
                status,
            )
        try:
            with self.db._connect() as conn:
                conn.execute(
                    "UPDATE occurrence_claims SET status = ? "
                    "WHERE claim_id = ? AND status = 'active'",
                    (status, claim_id),
                )
                conn.commit()
        except Exception:
            logging.getLogger(__name__).exception(
                "Occurrence claim %s could not be resolved after a release "
                "failure; the claim remains active and requires operator review.",
                claim_id,
            )

    def _record_prestart_failure(
        self,
        schedule: Schedule,
        run_data: Dict[str, Any],
        claim_id: str,
        error: Exception,
        expected_next_run_at: str,
        failure_schedule_next_run_at: str,
    ) -> str:
        """Record a terminal failure when the runner did not accept the run."""
        finished_at = self.clock().isoformat(timespec="minutes")
        message = (
            "Could not start workflow; it was not started: "
            f"{type(error).__name__}: {error}"
        )
        failure_schedule = schedule.to_dict()
        failure_schedule.update({
            "enabled": False,
            "status": SCHEDULE_FAILED,
            "next_run_at": failure_schedule_next_run_at,
            "last_run_at": finished_at,
            "updated_at": now_iso(),
        })
        failure_run = dict(run_data)
        failure_run.update({
            "actual_end": finished_at,
            "status": "failed",
            "execution_id": "",
            "message": message,
        })
        try:
            self.db.record_prestart_failure(
                failure_run,
                claim_id,
                schedule_data=failure_schedule,
                expected_next_run_at=expected_next_run_at,
            )
        except Exception:
            logging.getLogger(__name__).exception(
                "Could not persist known-not-started schedule failure for "
                "%s; retaining its active occurrence claim.",
                schedule.schedule_id,
            )
            raise
        schedule.enabled = False
        schedule.status = SCHEDULE_FAILED
        schedule.next_run_at = failure_schedule_next_run_at
        schedule.last_run_at = finished_at
        schedule.updated_at = failure_schedule["updated_at"]
        logging.getLogger(__name__).error(
            "Scheduled workflow was not started for %s: %s",
            schedule.schedule_id,
            message,
        )
        return f"{schedule.schedule_id}: failed before workflow start"

    def _execute(self, schedule: Schedule, planned_iso: str,
                 claim_id: Optional[str] = None,
                 run_id: Optional[str] = None,
                 run_data: Optional[Dict[str, Any]] = None,
                 claimed_next_run_at: str = "") -> str:
        """Validate and submit a claimed occurrence before waiting for it."""
        if run_id is None:
            run_id = new_id("srun_")
            run_data = {
                "schedule_run_id": run_id,
                "schedule_id": schedule.schedule_id,
                "workflow_id": schedule.workflow_id,
                "planned_time": planned_iso,
                "actual_start": self.clock().isoformat(timespec="minutes"),
                "status": "running",
                "claim_id": claim_id,
            }
            self.db.record_schedule_run(run_data)
        if run_data is None:
            raise RuntimeError("Missing schedule-run data for claimed occurrence.")

        def finish(status: str, message: str = "", execution_id: str = "") -> str:
            self.db.update_schedule_run(
                run_id, status=status, message=message, execution_id=execution_id,
                actual_end=self.clock().isoformat(timespec="minutes"),
            )
            schedule.last_run_at = self.clock().isoformat(timespec="minutes")
            self._save(schedule)
            return f"{schedule.schedule_id}: {status} {message}".strip()

        expected_db_next_run_at = schedule.next_run_at
        claimed_next_run_at = claimed_next_run_at or expected_db_next_run_at
        previous_execution_id = ""
        try:
            workflow = self.db.get_workflow(schedule.workflow_id)
            if workflow is None:
                schedule.status = SCHEDULE_FAILED
                try:
                    result = finish("failed", "Workflow no longer exists.")
                    self._safe_release_claim(claim_id, status="failed")
                    return result
                except Exception as exc:
                    return self._record_prestart_failure(
                        schedule,
                        run_data,
                        claim_id,
                        exc,
                        expected_next_run_at=expected_db_next_run_at,
                        failure_schedule_next_run_at=claimed_next_run_at,
                    )

            errors = validate_workflow(workflow)
            if errors:
                schedule.status = SCHEDULE_FAILED
                try:
                    result = finish(
                        "failed", "Validation failed: " + "; ".join(errors)
                    )
                    self._safe_release_claim(claim_id, status="failed")
                    return result
                except Exception as exc:
                    return self._record_prestart_failure(
                        schedule,
                        run_data,
                        claim_id,
                        exc,
                        expected_next_run_at=expected_db_next_run_at,
                        failure_schedule_next_run_at=claimed_next_run_at,
                    )

            if workflow.desktop_steps:
                schedule.enabled = False
                schedule.status = SCHEDULE_DISABLED
                names = ", ".join(s.step_id for s in workflow.desktop_steps)
                try:
                    result = finish(
                        "blocked_desktop",
                        f"Workflow contains desktop action(s) ({names}); unattended "
                        "desktop automation is not supported. The schedule was "
                        "disabled - run it interactively from the Desktop Automation "
                        "page with explicit approval.",
                    )
                    self._safe_release_claim(claim_id, status="released")
                    return result
                except Exception as exc:
                    logging.getLogger(__name__).exception(
                        "Could not finalize blocked desktop schedule %s; "
                        "resolving the occurrence claim explicitly.",
                        schedule.schedule_id,
                    )
                    try:
                        with self.db._connect() as conn:
                            row = conn.execute(
                                "SELECT status FROM schedule_runs WHERE schedule_run_id = ?",
                                (run_data.get("schedule_run_id"),),
                            ).fetchone()
                    except Exception:
                        row = None
                    if row is not None and row["status"] not in ("", "running", None):
                        self._safe_release_claim(claim_id, status="released")
                        return result if "result" in locals() else (
                            f"{schedule.schedule_id}: blocked_desktop"
                        )
                    try:
                        return self._record_prestart_failure(
                            schedule,
                            run_data,
                            claim_id,
                            RuntimeError(
                                f"Blocked desktop run could not be finalized: "
                                f"{type(exc).__name__}: {exc}"
                            ),
                            expected_next_run_at=expected_db_next_run_at,
                            failure_schedule_next_run_at=claimed_next_run_at,
                        )
                    except Exception:
                        self._safe_release_claim(claim_id, status="released")
                        return (
                            f"{schedule.schedule_id}: interrupted; blocked desktop "
                            "state could not be finalized"
                        )

            if workflow.sensitive_steps:
                schedule.enabled = False
                schedule.status = SCHEDULE_DISABLED
                names = ", ".join(s.step_id for s in workflow.sensitive_steps)
                try:
                    result = finish(
                        "blocked_sensitive",
                        f"Workflow contains sensitive step(s) ({names}); unattended "
                        "approval is not allowed. The schedule was disabled - run it "
                        "manually or remove the sensitive steps.",
                    )
                    self._safe_release_claim(claim_id, status="released")
                    return result
                except Exception as exc:
                    logging.getLogger(__name__).exception(
                        "Could not finalize blocked sensitive schedule %s; "
                        "resolving the occurrence claim explicitly.",
                        schedule.schedule_id,
                    )
                    try:
                        with self.db._connect() as conn:
                            row = conn.execute(
                                "SELECT status FROM schedule_runs WHERE schedule_run_id = ?",
                                (run_data.get("schedule_run_id"),),
                            ).fetchone()
                    except Exception:
                        row = None
                    if row is not None and row["status"] not in ("", "running", None):
                        self._safe_release_claim(claim_id, status="released")
                        return result if "result" in locals() else (
                            f"{schedule.schedule_id}: blocked_sensitive"
                        )
                    try:
                        return self._record_prestart_failure(
                            schedule,
                            run_data,
                            claim_id,
                            RuntimeError(
                                f"Blocked sensitive run could not be finalized: "
                                f"{type(exc).__name__}: {exc}"
                            ),
                            expected_next_run_at=expected_db_next_run_at,
                            failure_schedule_next_run_at=claimed_next_run_at,
                        )
                    except Exception:
                        self._safe_release_claim(claim_id, status="released")
                        return (
                            f"{schedule.schedule_id}: interrupted; blocked "
                            "sensitive state could not be finalized"
                        )

            run_settings = self.settings_provider()
            options = schedule.options or {}
            if "headless" in options:
                run_settings.headless = bool(options["headless"])
            snapshot = getattr(self.runner, "snapshot", None)
            if callable(snapshot):
                previous = snapshot()
                if isinstance(previous, dict):
                    previous_execution_id = str(
                        previous.get("execution_id") or ""
                    )

            with self._lifecycle_lock:
                if self._stop.is_set():
                    result = finish(
                        "skipped",
                        "Scheduler shutdown was requested before workflow start.",
                    )
                    if claim_id is not None:
                        self.db.release_claim(claim_id, status="released")
                    return result
                if claim_id is None:
                    raise RuntimeError(
                        "A scheduled workflow cannot start without an occurrence claim."
                    )
                try:
                    scheduled_start = getattr(
                        self.runner, "start_scheduled", None
                    )
                    if callable(scheduled_start):
                        execution_id = scheduled_start(
                            workflow, run_settings, self.db
                        )
                    else:
                        execution_id = self.runner.start(
                            workflow, run_settings, self.db
                        )
                except Exception as exc:
                    accepted_id = self._accepted_execution_after_start_error(
                        previous_execution_id
                    )
                    if accepted_id is not None:
                        self._record_uncertain_start_failure(
                            run_id, accepted_id, exc
                        )
                        return (
                            f"{schedule.schedule_id}: interrupted; "
                            "runner start outcome is uncertain"
                        )
                    raise
        except Exception as exc:
            return self._record_prestart_failure(
                schedule,
                run_data,
                claim_id,
                exc,
                expected_next_run_at=expected_db_next_run_at,
                failure_schedule_next_run_at=claimed_next_run_at,
            )

        return self._finish_started_run(
            schedule, claim_id, run_id, workflow, execution_id, finish
        )

    def _accepted_execution_after_start_error(
        self, previous_execution_id: str
    ) -> Optional[str]:
        """Return an execution ID when start may have accepted the workflow."""
        try:
            is_running = getattr(self.runner, "is_running", None)
            running = bool(is_running()) if callable(is_running) else False
            snapshot = getattr(self.runner, "snapshot", None)
            state = snapshot() if callable(snapshot) else None
            if not isinstance(state, dict):
                return "unknown" if running else None
            execution_id = state.get("execution_id")
            if not execution_id or execution_id == previous_execution_id:
                return "unknown" if running else None
            execution_id = str(execution_id)
            record = self.db.get_execution(execution_id) or {}
            thread = getattr(self.runner, "_thread", None)
            if running or (thread is not None and thread.is_alive()):
                return execution_id
            if record.get("status") not in ("", "pending", None):
                return execution_id
            return None
        except Exception:
            logging.getLogger(__name__).exception(
                "Could not determine whether runner accepted the scheduled "
                "execution; preserving its occurrence claim."
            )
            return "unknown"

    def _record_uncertain_start_failure(
        self, run_id: str, execution_id: str, error: Exception
    ) -> None:
        """Record uncertainty without releasing the occurrence claim."""
        message = (
            "Runner start raised after an execution may have been accepted: "
            f"{type(error).__name__}: {error}"
        )
        self.db.update_schedule_run(
            run_id,
            status="interrupted",
            execution_id="" if execution_id == "unknown" else execution_id,
            actual_end=self.clock().isoformat(timespec="minutes"),
            message=message,
        )
        logging.getLogger(__name__).error(
            "Scheduled execution start outcome is uncertain; retaining its "
            "occurrence claim: %s",
            message,
        )

    def _finish_started_run(
        self,
        schedule: Schedule,
        claim_id: Optional[str],
        run_id: str,
        workflow,
        execution_id: str,
        finish: Callable[..., str],
    ) -> str:
        """Wait for an accepted run; uncertain outcomes retain their claims."""
        try:
            thread = getattr(self.runner, "_thread", None)
            budget = workflow.timeout + 120
            if thread is not None:
                thread.join(timeout=budget)
                if thread.is_alive():
                    return finish(
                        "interrupted",
                        f"Workflow thread did not finish within {budget} seconds.",
                        execution_id,
                    )
            record = self.db.get_execution(execution_id) or {}
        except Exception as exc:
            logging.getLogger(__name__).exception(
                "Could not confirm scheduled execution %s; retaining claim.",
                execution_id,
            )
            return finish(
                "interrupted",
                f"Execution outcome is uncertain: {type(exc).__name__}: {exc}",
                execution_id,
            )

        status = record.get("status", "unknown")
        message = record.get("error", "") or record.get("summary", "")
        if status == STATUS_SUCCESS:
            result = finish("success", message, execution_id)
            if claim_id is not None:
                self.db.release_claim(claim_id, status="completed")
            return result
        if status == "unknown":
            return finish(
                "interrupted", message or f"Execution status: {status}", execution_id
            )
        result = finish("failed", message or f"Execution status: {status}",
                        execution_id)
        if claim_id is not None:
            self.db.release_claim(claim_id, status="failed")
        return result


def _default_runner():
    """Late import to avoid a circular dependency at module load."""
    from .runner import RUNNER_SERVICE
    return RUNNER_SERVICE


class SchedulerServiceHandle:
    """Lazy holder so the UI can start the scheduler with db+settings."""

    def __init__(self) -> None:
        self._service: Optional[SchedulerService] = None
        self._lock = threading.Lock()
        self._shutdown_requested = False
        self._startup_attempt = None

    def ensure_started(self, db: Database, settings: Settings) -> SchedulerService:
        """Start (or return) the singleton scheduler service."""
        with self._lock:
            if self._shutdown_requested:
                raise RuntimeError("The scheduler service is shutting down.")
            if self._service is not None and self._service.is_running():
                return self._service
            attempt = self._startup_attempt
            start_here = attempt is None or attempt.event.is_set()
            if start_here:
                if self._service is None:
                    self._service = SchedulerService(db, settings)
                service = self._service
                attempt = _SchedulerStartAttempt(service)
                self._startup_attempt = attempt
            else:
                service = attempt.service

        if not start_here:
            # Concurrent Streamlit sessions join the in-progress attempt so
            # they observe its result instead of reporting a false success.
            attempt.event.wait()
            if attempt.error is not None:
                raise RuntimeError(
                    f"Scheduler startup failed: {attempt.error}"
                ) from attempt.error
            with self._lock:
                if self._shutdown_requested:
                    raise RuntimeError(
                        "The scheduler service is shutting down."
                    )
                if service.is_running():
                    return service
            raise RuntimeError(
                "Scheduler startup completed without a running scheduler thread."
            )

        try:
            service.start()
            with self._lock:
                if self._shutdown_requested:
                    raise RuntimeError(
                        "Scheduler startup was cancelled by application shutdown."
                    )
            if not service.is_running():
                raise RuntimeError(
                    "Scheduler startup completed without a running scheduler thread."
                )
            return service
        except Exception as exc:
            attempt.error = exc
            raise RuntimeError(f"Scheduler startup failed: {exc}") from exc
        finally:
            attempt.event.set()

    def is_running(self) -> bool:
        """True when the scheduler thread is alive."""
        return self._service is not None and self._service.is_running()

    def stop(self) -> None:
        """Stop the scheduler service if it is running."""
        if self._service is not None:
            self._service.stop()

    def request_shutdown(self, timeout: Optional[float] = None) -> bool:
        """Permanently request shutdown of the current scheduler service."""
        deadline = None if timeout is None else time.monotonic() + max(0.0, timeout)
        acquired = (
            self._lock.acquire()
            if timeout is None
            else self._lock.acquire(timeout=max(0.0, timeout))
        )
        if not acquired:
            return False
        try:
            self._shutdown_requested = True
            service = self._service
        finally:
            self._lock.release()
        if service is not None:
            remaining = (
                None if deadline is None
                else max(0.0, deadline - time.monotonic())
            )
            requested = service.request_shutdown(timeout=remaining)
        else:
            requested = True
        return (
            requested
            and (deadline is None or time.monotonic() <= deadline)
        )

    def wait_stopped(self, timeout: Optional[float] = None) -> bool:
        """Wait for the current scheduler thread, if one has been started."""
        deadline = None if timeout is None else time.monotonic() + max(0.0, timeout)
        acquired = (
            self._lock.acquire()
            if timeout is None
            else self._lock.acquire(timeout=max(0.0, timeout))
        )
        if not acquired:
            return False
        try:
            service = self._service
        finally:
            self._lock.release()
        remaining = (
            None if deadline is None
            else max(0.0, deadline - time.monotonic())
        )
        return service is None or service.wait_stopped(remaining)

    def shutdown(self, timeout: float = 30.0) -> bool:
        """Permanently stop the scheduler and wait boundedly for completion."""
        deadline = time.monotonic() + max(0.0, timeout)
        requested = self.request_shutdown(
            timeout=max(0.0, deadline - time.monotonic())
        )
        stopped = self.wait_stopped(
            timeout=max(0.0, deadline - time.monotonic())
        )
        return requested and stopped

    @property
    def service(self) -> Optional[SchedulerService]:
        """The underlying service (or None when never started)."""
        return self._service


@dataclass
class _SchedulerStartAttempt:
    """Shared result for concurrent callers joining one startup attempt."""

    service: SchedulerService
    event: threading.Event = field(default_factory=threading.Event)
    error: Optional[Exception] = None


# Module-level singleton: survives Streamlit script reruns.
SCHEDULES_SERVICE = SchedulerServiceHandle()
