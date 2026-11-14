"""Workflow runner: executes validated workflows with logging and history.

Responsibilities:
1. Validate the workflow schema and actions.
2. Be started only after the UI showed a summary and the user approved.
3. Execute steps in order in a background thread.
4. Record per-step start/end/result/error in SQLite.
5. Pause for approval before sensitive steps.
6. Support safe cancellation, retries for idempotent actions and timeouts.
7. Verify the expected outcome and store the final result.

A failed step is never reported as successful: the run stops at the first
unrecoverable failure.
"""

from __future__ import annotations

import threading
import time
from typing import Dict, List, Optional

from .browser_engine import BrowserEngine, BrowserEngineError, EngineStopped
from .csv_engine import CsvEngine, CsvEngineError
from .database import Database
from .desktop_engine import DesktopEngine, DesktopEngineError, DesktopStopped
from .file_engine import FileEngine, FileEngineError
from .logging_service import ExecutionLogger
from .models import (
    BROWSER_ACTIONS,
    CSV_ACTIONS,
    DESKTOP_ACTIONS,
    STATUS_AWAITING_APPROVAL,
    STATUS_FAILED,
    STATUS_PENDING,
    STATUS_REJECTED,
    STATUS_RUNNING,
    STATUS_STOPPED,
    STATUS_SUCCESS,
    ExecutionRecord,
    Step,
    StepResult,
    Workflow,
    new_id,
    now_iso,
)
from .settings_store import Settings
from .validator import validate_workflow

# Actions safe to retry (idempotent browser operations).
_RETRYABLE = set(BROWSER_ACTIONS) - {"wait_for_download", "open_url"}

# How long a sensitive-step approval waits before auto-rejecting (seconds).
SENSITIVE_APPROVAL_TIMEOUT = 180


class RunState:
    """Thread-safe snapshot of one execution, read by the UI."""

    def __init__(self, execution_id: str, workflow: Workflow) -> None:
        self.execution_id = execution_id
        self.workflow_id = workflow.workflow_id
        self.workflow_name = workflow.name
        self.status = STATUS_PENDING
        self.current_step_index = -1
        self.step_results: List[StepResult] = [
            StepResult(step_id=s.step_id, action=s.action, description=s.description)
            for s in workflow.steps
        ]
        self.started_at = now_iso()
        self.finished_at = ""
        self.error = ""
        self.log_lines: List[str] = []
        self.awaiting_step_id = ""
        self.awaiting_step_description = ""
        self.approval_request_id: Optional[str] = None
        self._lock = threading.Lock()
        self._approval = threading.Event()
        self.approval_decision: Optional[bool] = None
        self._approval_deadline: Optional[float] = None

    def snapshot(self) -> Dict:
        """Return a plain-dict copy for safe cross-thread reads."""
        with self._lock:
            return {
                "execution_id": self.execution_id,
                "workflow_id": self.workflow_id,
                "workflow_name": self.workflow_name,
                "status": self.status,
                "current_step_index": self.current_step_index,
                "steps": [s.to_dict() for s in self.step_results],
                "started_at": self.started_at,
                "finished_at": self.finished_at,
                "error": self.error,
                "log_lines": list(self.log_lines[-300:]),
                "awaiting_step_id": self.awaiting_step_id,
                "awaiting_step_description": self.awaiting_step_description,
                "approval_request_id": self.approval_request_id,
            }

    def set_status(self, status: str, error: str = "") -> None:
        """Update status (and optional error) atomically."""
        with self._lock:
            self.status = status
            if error:
                self.error = error

    def append_log(self, line: str, timeout: Optional[float] = None) -> bool:
        """Append a log line for live display."""
        acquired = (
            self._lock.acquire()
            if timeout is None
            else self._lock.acquire(timeout=max(0.0, timeout))
        )
        if not acquired:
            return False
        try:
            self.log_lines.append(line)
            if len(self.log_lines) > 1000:
                del self.log_lines[:200]
            return True
        finally:
            self._lock.release()

    def request_approval(
        self, step: Step, stop_event: Optional[threading.Event] = None
    ) -> bool:
        """Pause for sensitive-step approval. True = proceed, False = reject."""
        with self._lock:
            if stop_event is not None and stop_event.is_set():
                return False
            self._approval.clear()
            approval_request_id = new_id("approval_")
            self.awaiting_step_id = step.step_id
            self.awaiting_step_description = step.description
            self.approval_request_id = approval_request_id
            self.status = STATUS_AWAITING_APPROVAL
            self.approval_decision = None
            self._approval_deadline = (
                time.monotonic() + SENSITIVE_APPROVAL_TIMEOUT
            )

        try:
            self._approval.wait(timeout=SENSITIVE_APPROVAL_TIMEOUT)
        finally:
            with self._lock:
                if self.approval_request_id == approval_request_id:
                    if self.approval_decision is None:
                        self.approval_decision = False
                    decision = self.approval_decision
                    self._clear_pending_approval_locked()
                    if self.status == STATUS_AWAITING_APPROVAL:
                        self.status = STATUS_RUNNING
                else:
                    decision = self.approval_decision
        return decision is True

    def give_approval(
        self,
        execution_id: str,
        approval_request_id: str,
        decision: bool,
    ) -> bool:
        """Resolve the matching pending request; return whether accepted."""
        with self._lock:
            return self._resolve_approval_locked(
                execution_id, approval_request_id, decision
            )

    def reject_pending_approval(
        self, timeout: Optional[float] = None
    ) -> bool:
        """Resolve a pending approval as rejected for a stop request."""
        acquired = (
            self._lock.acquire()
            if timeout is None
            else self._lock.acquire(timeout=max(0.0, timeout))
        )
        if not acquired:
            return False
        try:
            if self.approval_request_id is None:
                return True
            self._resolve_approval_locked(
                self.execution_id, self.approval_request_id, False
            )
            return True
        finally:
            self._lock.release()

    def _resolve_approval_locked(
        self,
        execution_id: str,
        approval_request_id: str,
        decision: bool,
    ) -> bool:
        if (
            execution_id != self.execution_id
            or approval_request_id != self.approval_request_id
            or self.status != STATUS_AWAITING_APPROVAL
            or self.approval_decision is not None
        ):
            return False
        if (
            self._approval_deadline is not None
            and time.monotonic() >= self._approval_deadline
        ):
            self.approval_decision = False
            self._clear_pending_approval_locked()
            self.status = STATUS_RUNNING
            self._approval.set()
            return False
        self.approval_decision = decision
        self._clear_pending_approval_locked()
        self.status = STATUS_RUNNING
        self._approval.set()
        return True

    def _clear_pending_approval_locked(self) -> None:
        self.awaiting_step_id = ""
        self.awaiting_step_description = ""
        self.approval_request_id = None
        self._approval_deadline = None


class WorkflowRunner:
    """Executes one workflow: validation, approval summary, step loop."""

    def __init__(self, workflow: Workflow, settings: Settings, db: Database,
                 state: RunState, logger: ExecutionLogger) -> None:
        """Wire the runner with everything it needs for one execution."""
        self.workflow = workflow
        self.settings = settings
        self.db = db
        self.state = state
        self.logger = logger
        self.stop_event = threading.Event()
        self.browser: Optional[BrowserEngine] = None
        self.files: Optional[FileEngine] = None
        self.csv: Optional[CsvEngine] = None
        self.desktop: Optional[DesktopEngine] = None
        self._started_at = time.monotonic()

    def summary(self) -> List[str]:
        """Human readable action summary shown before approval."""
        return [
            f"{i+1}. [{s.action or 'manual'}] {s.description or s.target or s.value}"
            for i, s in enumerate(self.workflow.steps)
        ]

    def run(self) -> str:
        """Execute all steps. Returns the final status string."""
        errors = validate_workflow(self.workflow)
        if errors:
            self.logger.close()
            return self._finish(STATUS_FAILED, "; ".join(errors))

        deadline = self._started_at + self.workflow.timeout
        self.state.set_status(STATUS_RUNNING)
        self.db.update_execution(self.state.execution_id, STATUS_RUNNING)
        self.logger.info("Execution started", workflow=self.workflow.name)

        needs_browser = any(s.action in BROWSER_ACTIONS for s in self.workflow.steps)
        file_actions = {"create_folder", "list_files", "copy_file", "move_file",
                        "rename_file", "verify_file_exists"}
        needs_files = any(s.action in file_actions for s in self.workflow.steps)
        needs_csv = any(s.action in CSV_ACTIONS for s in self.workflow.steps)
        needs_desktop = any(s.action in DESKTOP_ACTIONS for s in self.workflow.steps)
        try:
            if needs_browser:
                self.browser = BrowserEngine(self.settings, self.stop_event,
                                             self.state.execution_id)
                self.logger.info("Starting browser", engine=self.settings.browser_engine,
                                 headless=self.settings.headless)
                self.browser.start()
            if needs_files:
                self.files = FileEngine(self.settings.resolved_allowed_directories(),
                                        self.settings.download_path)
            if needs_csv:
                self.csv = CsvEngine(self.settings.resolved_allowed_directories(),
                                     self.settings.download_path)
            if needs_desktop:
                self.desktop = DesktopEngine(self.settings, self.stop_event,
                                             self.state.execution_id)
                self.logger.info(
                    "Starting desktop engine - this workflow may move the "
                    "mouse and type into the active Windows session. "
                    "Emergency stop: slam the mouse into the top-left "
                    "corner (PyAutoGUI fail-safe) or press Stop.")
                self.desktop.start()

            for index, step in enumerate(self.workflow.steps):
                if self.stop_event.is_set():
                    return self._finish(STATUS_STOPPED, "Stopped by user.")
                if time.monotonic() > deadline:
                    return self._finish(STATUS_FAILED,
                                        "Workflow exceeded its overall timeout.")
                self.state.current_step_index = index
                self.logger.info(
                    f"Step {index+1}/{len(self.workflow.steps)}: "
                    f"{step.description or step.action}"
                )
                if step.sensitive:
                    approved = self.state.request_approval(
                        step, stop_event=self.stop_event
                    )
                    if not approved:
                        if self.stop_event.is_set():
                            # Stop pressed while waiting for approval.
                            return self._finish(STATUS_STOPPED, "Stopped by user.")
                        return self._finish(
                            STATUS_REJECTED,
                            f"Sensitive step not approved: {step.description}",
                        )
                    if self.stop_event.is_set():
                        return self._finish(STATUS_STOPPED, "Stopped by user.")
                    self.logger.info("Sensitive step approved by user", step=step.step_id)
                status, error = self._run_step(step)
                result = self.state.step_results[index]
                result.status = status
                result.error = error
                self.db.record_step_result(self.state.execution_id, result)
                if status == STATUS_STOPPED:
                    # A mid-step Stop must be reported as stopped, not failed.
                    return self._finish(STATUS_STOPPED, "Stopped by user.")
                if status != STATUS_SUCCESS:
                    return self._finish(STATUS_FAILED, error or f"Step {index+1} failed.")
            outcome = self._verify_expected_outcome()
            if outcome:
                return self._finish(STATUS_FAILED, outcome)
            return self._finish(STATUS_SUCCESS, "")
        except (EngineStopped, DesktopStopped):
            return self._finish(STATUS_STOPPED, "Stopped by user.")
        except Exception as exc:  # noqa: BLE001 - top-level guard
            self.logger.error("Unexpected runner error", error=str(exc))
            return self._finish(STATUS_FAILED, f"Unexpected error: {exc}")
        finally:
            if self.browser is not None:
                self.browser.close()
                self.logger.info("Browser closed.")
            if self.desktop is not None:
                self.desktop.close()
                self.logger.info("Desktop engine released.")
            # Close log handlers so per-run file handles are released.
            self.logger.close()


    # ------------------------------------------------------------------
    def _run_step(self, step: Step) -> tuple:
        """Execute one step with retries. Returns (status, error)."""
        result = self.state.step_results[self.state.current_step_index]
        result.started_at = now_iso()
        attempts = max(1, step.retry_count + 1)
        timeout_ms = int(max(1, step.timeout) * 1000)
        last_error = ""
        for attempt in range(1, attempts + 1):
            if self.stop_event.is_set():
                result.finished_at = now_iso()
                return STATUS_STOPPED, "Stopped by user."
            try:
                self._dispatch(step, timeout_ms)
                result.finished_at = now_iso()
                self.logger.info(f"Step OK: {step.action}", step=step.step_id)
                return STATUS_SUCCESS, ""
            except EngineStopped:
                result.finished_at = now_iso()
                return STATUS_STOPPED, "Stopped by user."
            except DesktopStopped:
                result.finished_at = now_iso()
                return STATUS_STOPPED, "Stopped by user."
            except (BrowserEngineError, FileEngineError, DesktopEngineError,
                    CsvEngineError) as exc:
                last_error = str(exc)
                # Sensitive steps (payments, publishing, deleting...) are
                # never retried automatically: a retry could double-submit.
                retryable = (step.action in _RETRYABLE and attempt < attempts
                             and not step.sensitive)
                if retryable:
                    self.logger.warning(
                        f"Retry {attempt}/{attempts - 1} for {step.action}",
                        step=step.step_id, reason=last_error,
                    )
                    time.sleep(min(2.0, 0.5 * attempt))
                    continue
                break
        result.finished_at = now_iso()
        # Screenshot on failure when it is safe and enabled.
        if self.browser is not None and self.settings.capture_screenshots:
            try:
                result.screenshot_path = self.browser.take_screenshot(
                    f"fail_{step.step_id}"
                )
            except Exception:  # noqa: BLE001 - never mask the real error
                pass
        self.logger.error(f"Step failed: {step.action}", step=step.step_id,
                          error=last_error)
        return STATUS_FAILED, last_error or "Unknown step failure."

    def _dispatch(self, step: Step, timeout_ms: int) -> None:
        """Route a step to the browser, file or desktop engine."""
        action, b, f, d = step.action, self.browser, self.files, self.desktop
        if action in DESKTOP_ACTIONS:
            if d is None:
                raise DesktopEngineError("Desktop engine is not available.")
            if action == "desktop_move":
                d.move_to(step.target)
            elif action == "desktop_click":
                d.click(step.target, button=step.value or "left")
            elif action == "desktop_double_click":
                d.double_click(step.target)
            elif action == "desktop_type":
                d.type_text(step.value)
            elif action == "desktop_press":
                d.press(step.value)
            elif action == "desktop_wait":
                d.wait(float(step.value))
            elif action == "desktop_screenshot":
                path = d.screenshot(step.target or step.value or "shot")
                self.logger.info("Desktop screenshot captured", path=path)
            elif action == "desktop_verify_window":
                title = step.target or step.value
                if not d.verify_window(title):
                    raise DesktopEngineError(
                        f"No visible window matching '{title}' was found.")
                self.logger.info("Window verified", title=title)
            else:
                # Unreachable while the validator gates on DESKTOP_ACTIONS,
                # but never let an unknown action fall through silently.
                raise DesktopEngineError(f"Unsupported desktop action: {action}")
            return
        if action in BROWSER_ACTIONS:
            if b is None:
                raise BrowserEngineError("Browser engine is not available.")
            if action == "open_url":
                b.open_url(step.url or step.target, timeout_ms)
            elif action == "click":
                b.click(step.target, timeout_ms)
            elif action == "fill":
                b.fill(step.target, step.value, timeout_ms)
            elif action == "select_option":
                b.select_option(step.target, step.value, timeout_ms)
            elif action == "check":
                b.check(step.target, timeout_ms, mark=True)
            elif action == "uncheck":
                b.check(step.target, timeout_ms, mark=False)
            elif action == "wait_for_element":
                b.wait_for_element(step.target, timeout_ms)
            elif action == "wait_for_download":
                saved = b.wait_for_download(step.value, timeout_ms)
                self.logger.info("Download saved", path=saved)
            elif action == "take_screenshot":
                path = b.take_screenshot(step.target or step.value or "shot")
                self.logger.info("Screenshot captured", path=path)
            elif action == "verify_text":
                b.verify_text(step.value or step.target, timeout_ms)
            elif action == "verify_url":
                b.verify_url(step.value or step.url or step.target, timeout_ms)
            elif action == "extract_text":
                name = step.value or step.target
                text = b.extract_text(step.target, name, min(timeout_ms, 10_000))
                self.logger.info("Text extracted", name=name, length=len(text))
            return

        if action in CSV_ACTIONS:
            self._dispatch_csv(step)
            return

        if f is None:
            raise FileEngineError("File engine is not available.")
        if action == "create_folder":
            f.create_folder(step.target)
        elif action == "list_files":
            names = f.list_files(step.target)
            self.logger.info("Listed files", folder=step.target, count=len(names))
        elif action == "copy_file":
            f.copy_file(step.target, step.value)
        elif action == "move_file":
            f.move_file(step.target, step.value)
        elif action == "rename_file":
            f.rename_file(step.target, step.value)
        elif action == "verify_file_exists":
            if not f.verify_file_exists(step.target):
                raise FileEngineError(f"File not found: {step.target}")
        else:
            raise FileEngineError(f"Unsupported action: {action}")

    def _dispatch_csv(self, step: Step) -> None:
        """Route a CSV step to the CSV engine.

        Parameter mapping (all paths confined to the allowed roots):

        * read_csv:          target = input CSV
        * filter_rows:       target = input, value = ops, url = output (opt.)
        * select_columns:    target = input, value = ops, url = output (opt.)
        * calculate_summary: target = input, value = ops
        * write_csv:         target = input source, value = output path

        ``write_csv``/output steps refuse to overwrite an existing file unless
        the step was approved as sensitive (which routes through the existing
        approval gate before this runs).
        """
        if self.csv is None:
            raise CsvEngineError("CSV engine is not available.")
        c = self.csv
        action = step.action
        allow_overwrite = bool(step.sensitive)
        if action == "read_csv":
            result = c.read_csv(step.target)
            self.logger.info("CSV read", rows=result.row_count,
                             columns=result.columns)
        elif action == "filter_rows":
            result = c.filter_rows(step.target, step.value,
                                   output=step.url, allow_overwrite=allow_overwrite)
            self.logger.info("CSV filtered", matched=result.row_count,
                             output=result.output_path)
        elif action == "select_columns":
            result = c.select_columns(step.target, step.value,
                                      output=step.url, allow_overwrite=allow_overwrite)
            self.logger.info("CSV columns selected", rows=result.row_count,
                             columns=result.columns, output=result.output_path)
        elif action == "calculate_summary":
            result = c.calculate_summary(step.target, step.value)
            self.logger.info("CSV summary", summary=result.summary)
        elif action == "write_csv":
            rows = c.read_rows(step.target)
            result = c.write_csv(rows, step.value, allow_overwrite=allow_overwrite)
            self.logger.info("CSV written", rows=result.row_count,
                             output=result.output_path)
        else:
            raise CsvEngineError(f"Unsupported CSV action: {action}")


    # ------------------------------------------------------------------
    def _verify_expected_outcome(self) -> str:
        """Verify the workflow-level expected outcome after all steps.

        Returns an error message when verification fails, else "".
        Explicit verify_* steps already ran as part of the loop; this check
        only applies when the workflow declares an expected_outcome that is
        not already covered by a verify_text/verify_url step.
        """
        expected = (self.workflow.expected_outcome or "").strip()
        if not expected:
            return ""
        already_verifying = any(
            s.action in ("verify_text", "verify_url") for s in self.workflow.steps
        )
        if already_verifying or self.browser is None:
            return ""
        last_timeout = self.workflow.steps[-1].timeout if self.workflow.steps else 15
        try:
            self.browser.verify_text(expected, min(last_timeout, 15) * 1000)
        except BrowserEngineError as exc:
            return f"Expected outcome not verified: {exc}"
        return ""

    def _finish(self, status: str, error: str) -> str:
        """Record the final result in SQLite and in the run state."""
        finished = now_iso()
        total = len(self.workflow.steps)
        done = sum(1 for s in self.state.step_results if s.status == STATUS_SUCCESS)
        summary = f"{done}/{total} steps succeeded"
        self.state.set_status(status, error)
        self.state.finished_at = finished
        self.db.update_execution(
            self.state.execution_id, status, finished_at=finished,
            error=error, summary=summary,
        )
        if status == STATUS_SUCCESS:
            self.logger.info("Execution finished", status=status, summary=summary)
        else:
            self.logger.error("Execution finished", status=status, summary=summary,
                              error=error)
        return status


class RunnerService:
    """Owns the single background execution thread (one run at a time)."""

    def __init__(self) -> None:
        self._thread: Optional[threading.Thread] = None
        self._state: Optional[RunState] = None
        self._runner: Optional[WorkflowRunner] = None
        self._shutdown_requested = False
        # Guards the check-then-start sequence so two callers (UI sessions,
        # scheduler) can never double-start an execution.
        self._start_lock = threading.Lock()

    def is_running(self) -> bool:
        """True while a background execution is active."""
        return self._thread is not None and self._thread.is_alive()

    def snapshot(self) -> Optional[Dict]:
        """Return the current (or last) run state for the UI, if any."""
        if self._state is None:
            return None
        return self._state.snapshot()

    def start(self, workflow: Workflow, settings: Settings, db: Database,
              desktop_approved: bool = False, *,
              execution_source: str = "manual") -> str:
        """Validate and launch a workflow execution in the background.

        Raises ValueError when the workflow is invalid or another run is
        active. The UI must show the summary and collect approval first.
        Workflows containing desktop actions additionally require
        ``desktop_approved=True`` - the caller must have shown the complete
        desktop action sequence and obtained explicit user confirmation.
        The scheduler never sets this flag, so desktop workflows can never
        run unattended.
        """
        with self._start_lock:
            if self._shutdown_requested:
                raise ValueError("The runner service is shutting down.")
            if execution_source not in ("manual", "scheduled"):
                raise ValueError("execution_source must be manual or scheduled")
            if self.is_running():
                raise ValueError("Another execution is already running.")
            errors = validate_workflow(workflow)
            if errors:
                raise ValueError("Workflow is invalid: " + "; ".join(errors))
            if workflow.desktop_steps and not desktop_approved:
                raise ValueError(
                    "This workflow contains desktop actions (mouse/keyboard). "
                    "Review the complete action sequence and explicitly "
                    "approve it before execution.")
            execution_id = new_id("exec_")
            state = RunState(execution_id, workflow)
            logger = ExecutionLogger(
                execution_id,
                settings.logs_dir,
                level=settings.log_level,
                save_to_file=settings.save_logs,
            )
            runner = WorkflowRunner(workflow, settings, db, state, logger)
            logger.on_line = state.append_log  # live log feed for the monitor
            db.create_execution(
                execution_id, workflow.workflow_id, workflow.name,
                len(workflow.steps), execution_source=execution_source,
            )
            self._state = state
            self._runner = runner

            self._thread = threading.Thread(target=runner.run, name="lta-runner",
                                            daemon=True)
            self._thread.start()
            return execution_id

    def start_scheduled(
        self, workflow: Workflow, settings: Settings, db: Database
    ) -> str:
        """Start a scheduler-owned run excluded from manual crash recovery."""
        return self.start(
            workflow, settings, db, execution_source="scheduled"
        )

    def stop(self) -> None:
        """Request safe cancellation of the running workflow."""
        with self._start_lock:
            self._request_stop_locked("Stop requested by user.")

    def request_shutdown(self, timeout: Optional[float] = None) -> bool:
        """Boundedly reject new runs and signal the active run to stop."""
        deadline = None if timeout is None else time.monotonic() + max(0.0, timeout)
        acquired = (
            self._start_lock.acquire()
            if timeout is None
            else self._start_lock.acquire(timeout=max(0.0, timeout))
        )
        if not acquired:
            return False
        try:
            first_request = not self._shutdown_requested
            self._shutdown_requested = True
            runner = self._runner
            state = self._state
            if runner is not None:
                runner.stop_event.set()
        finally:
            self._start_lock.release()
        if state is not None:
            remaining = (
                None if deadline is None
                else max(0.0, deadline - time.monotonic())
            )
            if not state.reject_pending_approval(timeout=remaining):
                return False
            remaining = (
                None if deadline is None
                else max(0.0, deadline - time.monotonic())
            )
            if first_request and not state.append_log(
                "Application shutdown requested.", timeout=remaining
            ):
                return False
        return (
            not first_request
            or deadline is None
            or time.monotonic() <= deadline
        )

    def _request_stop_locked(self, message: str) -> None:
        runner = self._runner
        state = self._state
        if runner is not None:
            runner.stop_event.set()
            runner.logger.info(message)
        if state is not None:
            state.reject_pending_approval()
            state.append_log(message)

    def wait_stopped(self, timeout: Optional[float] = None) -> bool:
        """Wait up to *timeout* seconds; never hold the service lock in join."""
        deadline = None if timeout is None else time.monotonic() + max(0.0, timeout)
        acquired = (
            self._start_lock.acquire()
            if timeout is None
            else self._start_lock.acquire(timeout=max(0.0, timeout))
        )
        if not acquired:
            return False
        try:
            thread = self._thread
        finally:
            self._start_lock.release()
        if thread is None:
            return True
        if thread is threading.current_thread():
            return False
        remaining = (
            None if deadline is None
            else max(0.0, deadline - time.monotonic())
        )
        thread.join(timeout=remaining)
        return not thread.is_alive()

    def shutdown(self, timeout: float = 30.0) -> bool:
        """Signal Stop and wait boundedly; False means the worker is still alive."""
        deadline = time.monotonic() + max(0.0, timeout)
        requested = self.request_shutdown(timeout=max(0.0, deadline - time.monotonic()))
        stopped = self.wait_stopped(timeout=max(0.0, deadline - time.monotonic()))
        return requested and stopped

    def approve_sensitive(
        self,
        execution_id: str,
        approval_request_id: str,
        decision: bool,
    ) -> bool:
        """Resolve a matching pending request; return whether accepted."""
        with self._start_lock:
            state = self._state
            if state is None:
                return False
            return state.give_approval(
                execution_id, approval_request_id, decision
            )


# Module-level singleton: survives Streamlit script reruns.
RUNNER_SERVICE = RunnerService()
