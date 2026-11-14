# Reliability Report — Local Task Automation Studio (Phase E)

Date: 2026-10-10
Baseline before Phase E: 78 tests passing.
Result after Phase E: **103 tests passing** (78 existing + 25 new).

## E1. Audit — defects found and fixed

| ID | Defect | Severity | Fix | Regression test |
|----|--------|----------|-----|-----------------|
| E-1 | `WorkflowRunner.run()` mapped a mid-step Stop (`STATUS_STOPPED` from `_run_step`) to **FAILED** in both the in-memory state and SQLite | High — safe cancellation misreported | `run()` now finishes with `STATUS_STOPPED` when a step reports stopped | `test_stop_during_step_reports_stopped_not_failed`, `test_stop_flag_during_download_wait_is_stopped` |
| E-2 | `RunnerService.stop()` did not resolve a pending sensitive-step approval wait, so Stop was ineffective for up to 180 s and the run then reported "rejected" instead of "stopped" | High — Stop appears broken during approval | `stop()` now calls `give_approval(False)`; the runner distinguishes stop-during-approval from user rejection | `test_stop_during_sensitive_approval_reports_stopped` |
| E-3 | `RunnerService.start()` had a check-then-start race: two callers (two browser sessions, or the future scheduler) could double-start an execution | High — duplicate execution risk | A `threading.Lock` guards the whole check-validate-create-start sequence | `test_concurrent_start_never_double_runs` |
| E-4 | `ExecutionLogger` never closed its file handlers; every run leaked a file handle (visible on Windows after many runs) | Medium | New `ExecutionLogger.close()`; the runner calls it in its `finally` block; closing is idempotent | `test_log_handlers_closed_after_run`, `test_execution_logger_close_is_idempotent` |
| E-5 | `wait_for_download` classified any dotted destination as a file (`out.suffix` heuristic), so a folder named `reports.2026` became a file path | Medium — downloads saved to wrong location | Extension must start with a letter (`\.[A-Za-z][A-Za-z0-9]{0,9}$`); dotted numeric folder names stay folders | `test_wait_for_download_dotted_folder_and_explicit_file` |

No security gaps requiring code changes were found in this audit: URL
scheme blocking, file-path containment, selector validation, and
sensitive-value masking were already enforced (re-verified by the
existing suites plus the new redaction test).

## E2. Local test environment

`tests/local_site.py` — a dependency-free local website (stdlib
`ThreadingHTTPServer`, ephemeral port, 127.0.0.1 only) with scenarios:
normal navigation, form fill/select/checkbox/submit, delayed element
(1.5 s), missing element, slow response (`/slow?ms=`), page navigation,
successful CSV download, failed (truncated) download, server-side invalid
input handling, selector that changes on every load, and a popup
generator.

Run it standalone for manual testing:

```powershell
.\.venv\Scripts\python.exe -m tests.local_site
```

## E3. Tests executed

All commands from the project root (`local-task-automation/`):

| Command | Tests | Result |
|---------|-------|--------|
| `.\.venv\Scripts\python.exe -m pytest tests -q` | 103 | **103 passed** (34.6 s) |
| `.\.venv\Scripts\python.exe -m pytest tests\test_reliability.py -q` | 12 | passed (mocked) |
| `.\.venv\Scripts\python.exe -m pytest tests\test_reliability_browser.py -q` | 13 | passed (real headless Chromium + local site, ~29 s) |

Coverage of the required scenarios:

- Repeated execution of the same saved workflow — mocked ×3 runs and real ×2 runs.
- Failed steps handled and logged — mocked + real (missing element, timeouts).
- Retry only for safe actions — `test_download_action_is_never_retried` plus existing retry tests.
- No duplicate execution — 4-way concurrent start test; exactly one succeeds.
- Failure logging — errors persisted to `executions`, `step_results` and log lines.
- Safe cancellation and cleanup — mocked stop-mid-step, real cancellation during slow navigation; browser confirmed closed.
- Sensitive-value redaction — passwords/values masked in log lines.
- Preservation of saved workflows — repeated reload-and-run from SQLite.
- Recorded (Teach) workflows execute on the normal runner — mocked + real replay on the local site.
- Browser closure mid-run is graceful — `test_browser_start_failure_is_reported_failed` (start) and cancellation test (mid-run close).
- Failed downloads surface as failures, never silent successes — real truncated-download test.
- Changed selectors: accessible/testid locators survive; stale ids fail loudly — both tested.

## Remaining limitations (documented, not defects)

1. **Stop responsiveness during a blocking Playwright call**: the stop flag is checked between steps and inside polling loops (`wait_for_download`, `verify_*`); a single in-flight navigation/locator call may run to its step timeout before the stop takes effect. Bounded by the per-step timeout.
2. **Single download capture**: the engine remembers only the most recent download per page; concurrent overlapping downloads are not modelled.
3. **Single-page playback**: popups are tolerated (main page keeps working) but steps inside new tabs are not executed.
4. **One execution at a time** by design; concurrent starts are now safely rejected.
5. **Workflow-level timeout** is checked between steps; an individual step may exceed the total slightly by at most its own timeout.

## P1 Closure — Action Registry (additive, no validator migration)

**Decision: close P1 as-is.** The action registry serves action
definitions, builder catalog generation, and conformance checks. No
validator integration is approved.

**Completed steps (commits on `main`):**
- Step 1 (`ae70c25`): added `automation/actions.py` — 31 frozen
  `ActionSpec` (12 browser / 6 file / 5 csv / 8 desktop) — plus
  `tests/test_action_registry.py` conformance tests. No consumers
  migrated.
- Step 3 (`a3c61bb`): migrated `automation/builder.py` to generate
  `ACTION_CATALOG` from the registry. One intentional improvement:
  `desktop_verify_window` now renders both target and value fields
  (validator accepts either). Validator, runner, parser untouched.
- Step 4 (`f3dccc0`): added `test_gap_cases_targeted_to_validator_semantics`
  pinning alternate-field acceptance (`verify_text` target-only,
  `verify_url` text-fragment) and bespoke rejections (desktop
  coordinate range, desktop sensitive-text).

**Why validator integration was rejected:** the validator accepts
alternate-field forms (`verify_text` value-or-target, `verify_url`
value-or-url-or-target, `desktop_verify_window` target-or-value) that
the registry's single-field `required_fields()` cannot express. Any
delegation would duplicate branching rather than unify it, risking
false rejects on currently-valid steps, for zero new capability —
conformance tests already assert the same equalities without touching
the validator. Bespoke rules (URL schemes, selector grammar,
coordinates, key allowlist, credential scan, extra-approval,
timeout/retry, `requires_manual`) are excluded by design.

**Test evidence:** Full suite: 416 passed in the previously executed
run; not rerun for this closure. Baseline tag `v1.0` remains at
`b841d5f`.

**Remaining release-readiness gaps (accepted, non-blocking):**
- Live 9-page Streamlit server smoke: still manual (AppTests only;
  historical manual runs for live navigation).
- Real desktop mouse/keyboard: mocked-only by design, never
  exercised live.

**9-page AppTest smoke — completed 2026-10-20 (isolated, render-only):**
- Test file: `tests/test_all_pages_smoke.py`
- Result: `10 passed in 6.90s`
  (`pytest tests/test_all_pages_smoke.py -q`).
- Coverage: nine page render entry points (`ui/dashboard`,
  `ui/automation_editor`, `ui/workflow_builder`, `ui/teach_page`,
  `ui/desktop_page`, `ui/automation_library`, `ui/execution_monitor`,
  `ui/schedules_page`, `ui/settings_page`) plus the `app.py`
  dashboard-routing smoke.
- Isolation: temporary `LTA_DATA_DIR` per test, verified distinct from
  the real `.app_data` before any database open.
- Safeguards: render-only; no workflow runs, process operations, real
  desktop input, or changes to existing app data.
- Limitations: does not validate live server navigation (covered
  separately below), CSS/layout in a browser, live scheduler/recorder
  paths, or real desktop mouse/keyboard automation.

## Live Streamlit Browser Smoke (2026-10-20)

- 9/9 pages navigated in headless Chromium and rendered without
  exceptions (Dashboard, Create Automation, Workflow Builder,
  Teach a Task, Desktop Automation, Automation Library,
  Execution Monitor, Schedules, Settings).
- The server used a verified isolated temporary data directory
  outside the project and `.app_data` (sidebar `Data:` path
  confirmed at runtime; sidebar state Idle).
- Port 8501 was free before launch; the owned server process
  (verified parent/child via Windows process inspection) was stopped
  afterward and the port was no longer listening.
- Read-only smoke: no workflow execution, save, approval, schedule
  creation, recording, deletion, or stop controls were clicked.
- The temporary directory was intentionally left intact.
- Limitations: headless-only (no visible-browser CSS/pixel validation
  or cross-browser coverage); fresh DB only (no existing-data
  migration validation); no execution, retry, downloads, scheduler
  firing, recorder capture, approval, desktop input, concurrency, or
  restart-recovery testing.

**Authorization scope of this note: none.** This note authorizes no
implementation, staging, commit, or tag change.

## Runner-hang investigation closeout — 2026-10-20

**Disposition: not reproduced in the isolated run; original root cause
unconfirmed.**

The isolated diagnostic app used its own local data directory and CSV files.
Workflow `runner_diag_csv_20261019_1220` (`wf_06b32d69f9b4`) ran once as
execution `exec_961d0cab8b97`. Its isolated SQLite record reports terminal
`success`, no error, and `2/2 steps succeeded`; both step-result records are
successful. The isolated output contained the header and the expected
`Notebook` and `Folder` rows, with `Pen` excluded.

Immediately after the run, the isolated UI displayed a running state. A single
thread dump, newly written after its isolated trigger was consumed, contained
no `lta-runner` thread. On a subsequent browser reload the isolated UI showed
idle. This reproduces a stale rendered running indicator, but it does not
identify why the original process was previously reported as still running.
In particular, `ExecutionLogger.close()` remains unconfirmed as a cause.

At closeout, the original app was not responding on `127.0.0.1:8501`, and no
matching Streamlit process was found by the read-only process check. No
recovery action was taken. The original `.app_data`, `Testing` workflow, and
successful `smoke_csv2` evidence were not accessed or changed during this
closeout.

If the issue recurs, collect a same-process thread dump while the affected
worker is still present, using the opt-in local diagnostic. Use a verified
local data directory and preserve the dump for analysis. Do not infer a
production fix from the isolated run or clear the active-run guard based only
on terminal database status.
