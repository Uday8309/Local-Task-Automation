# Local Task Automation Studio

A local-first desktop application that automates repetitive day-to-day
computer tasks by following your own documentation. Create automations from
TXT/Markdown/YAML instructions, review and edit the generated steps, run
them in a real browser, and track every execution — entirely on your own
machine.

**No paid APIs. No hosted AI. No telemetry. Your data never leaves this
computer.**

---

## Features

- **Documentation → workflow engine**: a deterministic parser converts
  numbered/bulleted instructions into a validated, structured workflow.
  Lines it cannot interpret confidently are flagged **"requires manual
  configuration"** instead of being guessed.
- **Browser automation** (Playwright/Chromium, visible window by default):
  `open_url`, `click`, `fill`, `select_option`, `check`, `uncheck`,
  `wait_for_element`, `wait_for_download`, `take_screenshot`, `verify_text`,
  `verify_url`, `extract_text`.
- **Local file actions** restricted to permitted folders: `create_folder`,
  `list_files`, `copy_file`, `move_file`, `rename_file`, `verify_file_exists`.
- **CSV processing** restricted to permitted folders: `read_csv`,
  `filter_rows`, `select_columns`, `calculate_summary`, `write_csv`
  (numeric-aware comparisons; outputs never overwrite the input).
- **Desktop automation** (PyAutoGUI, interactive only): `desktop_move`,
  `desktop_click`, `desktop_double_click`, `desktop_type`, `desktop_press`
  (allowlisted keys), `desktop_wait`, `desktop_screenshot`,
  `desktop_verify_window`. Requires explicit approval and is never run
  unattended (the scheduler blocks it).
- **Visual Workflow Builder**: add, reorder, edit and remove browser, file,
  CSV and desktop steps in a form-based editor, then validate and save.
- **Execution monitor**: live step-by-step progress, logs, start/end times,
  error messages, failure screenshots, and a safe **Stop** button.
- **Approval gates**: every run requires an explicit approval checkbox, and
  sensitive steps (pay/send/publish/delete/…) pause for a second,
  per-step approval.
- **Local storage**: SQLite for metadata and history, YAML for workflows,
  log files and screenshots under a configurable data directory.
- **Teach by Demonstration**: demonstrate a task once in an isolated,
  recording browser window and convert the captured actions into an
  editable, validated workflow (see *Teach a Task* below).
- **Settings**: download folder, browser engine, headless/visible mode,
  timeouts, retries, screenshot/log options, permitted directories, and an
  optional local **Ollama** endpoint (the app works fully without it).
- **Schedules**: one-time, daily and weekly runs of saved workflows with an
  explicit timezone, restart recovery, missed-run policy, duplicate/overlap
  prevention, per-run revalidation, and a block (never bypass) on workflows
  that need interactive approval (see *Scheduling* below).
- **Plain English (NL) creation**: describe a task in the Create Automation
  page's **Plain English** tab. A deterministic interpreter maps clauses to
  the same parser/validator pipeline as pasted docs; understood clauses and
  clarification requests are shown before saving. Ollama is optional and
  every proposal is re-parsed and re-validated, falling back safely when
  unavailable.

## Requirements

- Python 3.11+ (tested on Python 3.14, Windows)
- ~500 MB disk for the virtualenv and the Chromium browser

## Installation

```powershell
cd local-task-automation
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
.\.venv\Scripts\python.exe -m playwright install chromium
```

On macOS/Linux use `.venv/bin/python` instead.

## Starting the application

```powershell
cd local-task-automation
.\.venv\Scripts\python.exe -m streamlit run app.py
```

Then open <http://localhost:8501>. The server binds to `127.0.0.1` only
(see `.streamlit/config.toml`) — it is never exposed to the public internet.

## Running the tests

```powershell
cd local-task-automation
.\.venv\Scripts\python.exe -m pytest tests -q
```

The suite uses temporary directories and mocked browser interactions for
unit tests. The real-browser reliability and integration tests use the
local test site in `tests/local_site.py`; they require the Playwright
Chromium browser installed above, but do not use external websites or
accounts. Desktop automation is covered by mocked tests only because it
controls the real desktop. Live full-UI verification (all Streamlit pages
in a running server) is manual and not part of the pytest suite.

### Scheduling page verification (Phase 2)

The **Schedules** page now carries an explicit approval gate:

- **Approval checkbox**: the "Create schedule" button is disabled until
  the user checks *"I have reviewed this workflow's steps and approve
  unattended execution when the app is running."* A workflow whose steps
  contain sensitive actions is rejected at creation and cannot be
  scheduled for unattended execution.
- **Backend enforcement**: the schedule service (`automation/scheduler.py`)
  revalidates the workflow before every scheduled run and blocks workflows
  that contain sensitive steps (`status=blocked_sensitive`, schedule
  disabled). The backend never bypasses the approval requirement even if a
  schedule is created or edited through other means.
- **Forbidden for unattended scheduling**: any workflow containing
  sensitive steps (payment/purchase, send/submit/publish/post/delete,
  transfer, sign/agree/accept, …) is never executed unattended, is
  disabled rather than bypassed, and is flagged at creation time on the
  Schedules page.

The rest of the scheduling behaviour is unchanged:

- **Frequencies**: one-time (date + time), daily, or weekly (weekday +
  time).
- **Timezone**: times are interpreted in the timezone configured as
  `app.timezone` in `config/settings.yaml` (default `local` = this
  computer's timezone; IANA names like `Europe/Berlin` are accepted). The
  configured timezone is always displayed on the Schedules page — times
  are never silently assumed to be UTC.
- **Controls**: enable/disable, edit, delete (with confirmation); next
  planned run and last run are always visible, and every scheduled
  execution is recorded in the run history with its planned time, actual
  start/end, result and message.
- **Per-schedule options**: run headless or in a visible browser (visible
  is the default for reliability).

### How scheduled runs behave

- Schedules are stored in SQLite and restored automatically after an
  application restart.
- Each occurrence is **claimed before it runs**, so a crash or restart can
  never launch the same occurrence twice.
- Only one execution runs at a time; if another run is active when a
  schedule is due, the occurrence is retried on later checks and recorded
  as *skipped* after ~3 minutes (20 checks × 10 s).
- Workflows are **revalidated before every scheduled run**; a deleted or
  invalid workflow marks the schedule as *failed* with a clear message.
- **Missed runs** (app was closed): a run missed by less than 60 minutes
  is caught up once at startup; anything older is recorded as *missed* and
  the schedule advances. One-time schedules that were missed are marked
  *completed*.
- **Sensitive steps are never executed unattended.** If a scheduled
  workflow contains a sensitive step (payments, sending, publishing,
  deleting…), the run is recorded as *blocked_sensitive* and the schedule
  is disabled — the approval gate is not bypassed just because a run is
  scheduled. Run such workflows manually.
- Runs left mid-flight by an application stop are recorded as
  *interrupted* on the next start.

### Server and desktop-session requirements

- The scheduling service is a background thread inside the Streamlit app
  process. **The application (and the desktop session that launched it)
  must remain running for schedules to fire.** Unlike an OS-level
  scheduler (e.g. Windows Task Scheduler), the in-process scheduler does
  not persist across machines or reboots.
- The scheduler stops automatically when the application exits, or manually
  via the **Stop** button on the Schedules page (press **Start** to resume).
  Schedules are not lost when the scheduler is stopped — they simply do not
  fire until it is running again.
- The Streamlit server binds to `127.0.0.1` only (see
  `.streamlit/config.toml`) — it is never exposed to the public internet.

1. **Dashboard** — totals, success/failure counters, recent activity.
2. **Create Automation** — enter a name, paste documentation (or upload
   `.txt` / `.md` / `.yaml`), click *Parse instructions*, review the
   extracted steps, edit anything ambiguous, validate, save.
3. **Teach a Task** — demonstrate a task in a dedicated recording browser,
   review/edit the captured actions, convert them to a workflow, save it.
4. **Automation Library** — search/filter, run, edit, duplicate, delete
   (delete asks for confirmation).
5. **Execution Monitor** — approve and start a run, watch live progress and
   logs, stop it safely, inspect the persisted report and history.
6. **Schedules** — run saved workflows automatically (one-time, daily or
   weekly); see next run, history, enable/disable/edit/delete.
7. **Settings** — configure directories, browser, timeouts, logging, and
   the optional Ollama integration.

## Schedules (automatic runs)

The **Schedules** page runs saved workflows automatically:

- **Frequencies**: one-time (date + time), daily, or weekly (weekday + time).
- **Timezone**: times are interpreted in the timezone configured as
  `app.timezone` in `config/settings.yaml` (default `local` = this
  computer's timezone; IANA names like `Europe/Berlin` are accepted). The
  configured timezone is always displayed on the Schedules page — times
  are never silently assumed to be UTC.
- **Controls**: enable/disable, edit, delete (with confirmation); next
  planned run and last run are always visible, and every scheduled
  execution is recorded in the run history with its planned time, actual
  start/end, result and message.
- **Per-schedule options**: run headless or in a visible browser (visible
  is the default for reliability).

### How scheduled runs behave

- Schedules are stored in SQLite and restored automatically after an
  application restart.
- Each occurrence is **claimed before it runs**, so a crash or restart can
  never launch the same occurrence twice.
- Only one execution runs at a time; if another run is active when a
  schedule is due, the occurrence is retried on later checks and recorded
  as *skipped* after ~3 minutes (20 checks × 10 s).
- Workflows are **revalidated before every scheduled run**; a deleted or
  invalid workflow marks the schedule as *failed* with a clear message.
- **Missed runs** (app was closed): a run missed by less than 60 minutes
  is caught up once at startup; anything older is recorded as *missed* and
  the schedule advances. One-time schedules that were missed are marked
  *completed*.
- **Sensitive steps are never executed unattended.** If a scheduled
  workflow contains a sensitive step (payments, sending, publishing,
  deleting…), the run is recorded as *blocked_sensitive* and the schedule
  is disabled — the approval gate is not bypassed just because a run is
  scheduled. Run such workflows manually.
- Runs left mid-flight by an application stop are recorded as
  *interrupted* on the next start.

### Stopping the scheduler

The scheduler is a background thread inside the app process. It stops
automatically when the application exits, or manually via the **Stop**
button on the Schedules page (press **Start** to resume). Schedules are
not lost when the scheduler is stopped — they simply do not fire until it
is running again.

Limitation: unlike an OS-level scheduler (e.g. Windows Task Scheduler), a
lightweight in-process scheduler only fires while the application is
running. This design was chosen so scheduled runs reuse the app's
validation, approval gates, locking, logging and cancellation exactly like
manual runs, with no extra OS configuration.


## Quick tour

1. **Dashboard** — totals, success/failure counters, recent activity.
2. **Create Automation** — enter a name, paste documentation (or upload
   `.txt` / `.md` / `.yaml`), click *Parse instructions*, review the
   extracted steps, edit anything ambiguous, validate, save.
3. **Teach a Task** — demonstrate a task in a dedicated recording browser,
   review/edit the captured actions, convert them to a workflow, save it.
4. **Automation Library** — search/filter, run, edit, duplicate, delete
   (delete asks for confirmation).
5. **Execution Monitor** — approve and start a run, watch live progress
   and logs, stop it safely, inspect the persisted report and history.
6. **Schedules** — run saved workflows automatically (one-time, daily or
   weekly); see next run, history, enable/disable/edit/delete.
7. **Settings** — configure directories, browser, timeouts, logging, and
   the optional Ollama integration.


## Teach a Task (Teach by Demonstration)



Instead of writing documentation, you can *show* the automation once:

1. Open **Teach a Task**, enter a task name, and optionally a starting URL
   and the *Record input values for non-sensitive fields* toggle (off by
   default).
2. Click **Start teaching session** — an isolated, visible Chromium window
   opens with its own profile (never shared with normal runs).
3. Perform the task manually: navigate, click, fill, select, check.
   Form submissions and downloads are also observed.
4. Use **Pause / Resume / Stop recording** on the page. Closing the
   teaching browser window also ends the session gracefully — everything
   captured so far is kept for review. **Discard** asks for confirmation
   before deleting the capture.
5. Review the captured timeline: each action shows its kind, page URL,
   role/name/label/placeholder/id metadata and any warnings. You can edit
   annotations and values, override an accessible name (to fix a locator),
   reorder actions and remove steps.
6. Click **Convert captured actions** to generate the existing workflow
   schema, preview the steps and YAML, **Validate**, then **Validate &
   save** (or *Open in full editor* for deeper step editing). The saved
   workflow appears in the Automation Library and runs on the normal
   Execution Monitor like any other automation.

### How capture works (and what is never captured)

- Capture uses supported Playwright APIs only: a script is injected into
  the teaching browser (`add_init_script`) that forwards DOM events
  (`click`, committed `change`, `submit`) through an exposed binding, and
  page events (`framenavigated`, `download`, popups, close) are observed
  directly. No CDP or undocumented browser internals are used.
- Only events inside the dedicated teaching browser are recorded — no
  global keystroke logging.
- Values are read from **committed** changes only (never per keystroke).
- Passwords, OTPs, tokens and payment-like fields are **never recorded**:
  the injected script refuses to send their values, and the Python side
  masks again as defence in depth. Sensitive steps are generated as
  "requires manual configuration" and flagged for per-step approval.
- Non-sensitive input values are stored only when the recording toggle is
  explicitly enabled; otherwise the step is flagged for manual entry.
- Nothing captured is executed during recording — the generated workflow
  only runs after you review, validate and approve it.

### Generated locators

Captured elements are mapped to the existing selector syntax, preferring
accessible strategies in order: `role=…[name="…"]`, `label="…"`,
`placeholder="…"`, `testid=…`, `name=…`, a stable `css=#id` (generated-looking
ids are rejected), then short link/button text. Steps whose element has no
trustworthy identifier, or which are ambiguous (several matches), open a
new tab, or were submitted via the Enter key are flagged **requires manual
review** instead of guessing.

### Teach-by-Demonstration limitations

- Key-only navigations inside single-page apps (URL changes without a page
  load) are not captured.
- Popups/new tabs are captured with a warning; playback uses a single page
  — such steps should be reviewed or removed.
- `wait_for_download` steps assume the download is triggered by the
  preceding click, as in normal execution.
- The teaching browser is always visible; recording requires a display.
- Actions like hover, drag & drop, right-click and keyboard shortcuts are
  not captured (a clear warning is shown and the step can be added
  manually in the editor).

## Writing documentation the parser understands

One instruction per line; Markdown headings, numbered lists (`1. `) and
bullets (`- `) are supported:

```markdown
# Monthly report download

1. Open the website https://example.com/reports
2. Click the "Download report" button
3. Wait for download
4. Save the report to reports
5. Verify that the page contains "Thank you"
6. Take a screenshot

Expected outcome: A new report file exists in the reports folder
```

Supported instruction forms: `open/go to/navigate to <url>`,
`click <target>`, `fill/enter <field> with <value>`, `select <option> from
<field>`, `check/uncheck <field>`, `wait for <element>`, `wait for
download`, `save <file> to <folder>`, `take a screenshot`, `verify that the
page contains "<text>"`, `verify the URL contains <fragment>`,
`extract <text>`, `create folder <path>`, `list files in <path>`,
`copy/move/rename <x> to <y>`, `verify file exists <path>`.

Ambiguous instructions ("Click it") and password-like fields are marked as
**requiring manual configuration** — the app shows the problem and asks you
to clarify; it never guesses. YAML documents with a `steps:` list are
imported directly as structured workflows.

Selector syntax used in steps: `role=button[name="Save"]`, `text=Download`,
`label=Email`, `placeholder=Search`, `testid=submit`, `name=username`,
`css=#main` (or any bare CSS selector).

## Examples

- `examples/example_report_download.md` / `.yaml` — the report-download
  flow from the documentation (targets the placeholder domain
  `example.com`; edit the URL/button names for your real site).
- `examples/example_safe_page_check.yaml` — a safe workflow that opens
  <https://example.com>, verifies visible text and the URL, and takes a
  screenshot. Upload it from the Create Automation page to try the example.

## Data locations

Everything lives under the app data directory `<project>/.app_data/`
(override with the `LTA_DATA_DIR` environment variable):

| Path            | Contents                            |
|-----------------|-------------------------------------|
| `automation.db` | workflows, executions, step results |
| `workflows/`    | mirrored workflow YAML files        |
| `logs/`         | one log file per execution          |
| `screenshots/`  | failure/evidence screenshots        |
| `downloads/`    | default download folder             |
| `settings.yaml` | your settings                       |

Use **Settings → Data management** to delete execution history and
screenshots.


## Security model

- Only `http://` and `https://` URLs are accepted; `file://`,
  `javascript:`, `data:` etc. are rejected.
- File operations are confined to configured directories; paths that escape
  (via `..`, symlinks, absolute paths) are rejected.
- Credentials are never stored, and sensitive form values are masked in
  logs. Secrets stay out of workflow files.
- No arbitrary shell/code execution: documentation maps only to the
  whitelisted actions above.
- Sensitive actions pause for explicit approval; nothing is submitted,
  paid, sent, published or deleted without you.
- No authentication bypass: CAPTCHA, MFA and login flows must be completed
  by you in the visible browser (a persistent local profile keeps your
  session between runs without ever extracting cookies or tokens).
- The app binds to localhost, sends no telemetry, and uses no hosted APIs.

## Optional Ollama integration

Settings → Ollama: enable it and point to your local endpoint (default
`http://localhost:11434`). A *Check connection* button reports whether the
endpoint and model are available. Ollama is never required: if it is
unavailable, the app behaves exactly the same.

## Limitations (v1)

- One manual execution at a time; scheduled runs defer while a run is busy.
- Schedules only fire while the application is running; missed runs are
  caught up within 60 minutes or recorded as missed (documented policy in
  `automation/scheduler.py`).
- Workflows with sensitive steps (payments, credentials, send/publish/delete)
  are blocked from unattended scheduled runs — the schedule is disabled
  rather than bypassing approval.
- Desktop automation is interactive-only: it moves the real mouse/keyboard,
  requires an explicit approval and a live desktop session, is never run
  unattended (the scheduler blocks it), and its real behavior is covered by
  mocked tests only - it has not been exercised against a real desktop.
- Downloads must be triggered by a preceding `click` step so the engine can
  capture the browser download event.
- The documentation parser is deliberately conservative: unusual phrasings
  are ignored (warning) or marked for manual configuration instead of
  being guessed.
- Headless mode may behave differently on sites that detect automation;
  visible mode is the default.

## Project structure

```
local-task-automation/
    app.py                     # Streamlit entry point
    requirements.txt
    README.md
    .streamlit/config.toml     # localhost-only, no telemetry
    config/settings.yaml       # default configuration
    automation/                # core package (no UI code)
        models.py              # workflow/step schema
        parser.py              # documentation -> workflow
        validator.py           # schema, URL, selector validation
        database.py            # SQLite storage
        logging_service.py     # per-execution logs (redacted)
        file_engine.py         # sandboxed local file actions
        csv_engine.py          # sandboxed CSV processing (read/filter/summary/write)
        browser_engine.py      # Playwright engine
        desktop_engine.py      # PyAutoGUI desktop engine (interactive only)
        runner.py              # execution, approvals, cancellation
        scheduler.py           # one-time/daily/weekly local scheduling
        nl_interpreter.py      # deterministic Plain English -> workflow
        recorder.py            # teach-by-demo capture (recording core)
        generator.py           # captured actions -> workflow schema
        builder.py             # visual workflow builder (step catalog + logic)
        settings_store.py      # local settings
        ollama_client.py       # optional local AI
    ui/                        # Streamlit pages
        dashboard.py
        automation_editor.py
        automation_library.py
        execution_monitor.py
        settings_page.py
        teach_page.py          # Teach a Task page
        schedules_page.py      # Scheduling page
        desktop_page.py        # Desktop Automation page
        workflow_builder.py    # Visual Workflow Builder page
    examples/                  # sample documentation & workflows
    scripts/                   # launcher and Windows start/stop entry points
    tests/                     # pytest suite (mocked browser)
```