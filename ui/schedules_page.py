"""Schedules page: create, monitor and manage automatic workflow runs."""

from __future__ import annotations

from datetime import datetime, time
import logging
import sqlite3
from typing import Any, Dict, List, Optional

import streamlit as st

from automation.database import Database, classify_occurrence_evidence
from automation.models import Workflow, new_id, now_iso
from automation.scheduler import (
    KINDS,
    SCHEDULE_ACTIVE,
    SCHEDULES_SERVICE,
    WEEKDAYS,
    Schedule,
    timezone_label,
)
from automation.settings_store import Settings

_KIND_LABELS = {"once": "One time", "daily": "Daily", "weekly": "Weekly"}
_STATUS_ICONS = {
    "running": "🔄", "success": "✅", "failed": "❌", "missed": "⏭️",
    "skipped": "⚠️", "blocked_sensitive": "🚫", "blocked_desktop": "🖥️",
    "interrupted": "🔌",
}


def render(db: Database, settings: Settings) -> None:
    """Render the Schedules page."""
    st.title("⏰ Schedules")
    st.caption(
        f"Times are interpreted in timezone **{timezone_label(settings.timezone)}** "
        "(configured in `config/settings.yaml` / Settings). Schedules only fire "
        "while the application is running; missed runs are caught up within "
        "60 minutes or recorded as missed."
    )

    _service_status(db, settings)
    _unresolved_claims(db)
    workflows = db.list_workflows()
    if not workflows:
        st.info("Create an automation first - schedules run saved workflows.")
        return

    _create_form(db, workflows, settings)
    _schedule_list(db, workflows)
    _history(db)


def _service_status(db: Database, settings: Settings) -> None:
    """Show whether the scheduler thread is alive, with start/stop controls."""
    running = SCHEDULES_SERVICE.is_running()
    c1, c2 = st.columns([4, 1])
    c1.markdown(
        f"**Scheduler service:** {'🟢 running' if running else '🔴 stopped'}"
    )
    if running:
        if c2.button("⏹️ Stop", help="Stop the scheduler service"):
            SCHEDULES_SERVICE.stop()
            st.rerun()
    else:
        if c2.button("▶️ Start", help="Start the scheduler service"):
            SCHEDULES_SERVICE.ensure_started(db, settings)
            st.rerun()
    st.divider()


def _create_form(db: Database, workflows: List[Workflow],
                 settings: Settings) -> None:
    """Form to create a new schedule."""
    with st.expander("➕ New schedule", expanded=False):
        names = [w.name for w in workflows]
        ids = [w.workflow_id for w in workflows]
        choice = st.selectbox("Workflow", names, key="schedule_workflow")
        workflow_id = ids[names.index(choice)]
        wf = next(w for w in workflows if w.workflow_id == workflow_id)
        if wf.desktop_steps:
            st.error(
                "This workflow contains desktop actions (mouse/keyboard). "
                "Desktop workflows cannot be scheduled for unattended "
                "execution in this release - run them interactively from "
                "the Desktop Automation page."
            )
        elif wf.sensitive_steps:
            st.warning(
                "This workflow contains sensitive steps. Scheduled runs "
                "will be blocked and the schedule disabled - the approval "
                "gate is never bypassed."
            )
        else:
            st.info(
                "Scheduled runs execute unattended (without you watching) "
                "when the app is running. Only workflows you have reviewed "
                "should be scheduled; sensitive steps always block "
                "unattended runs and disable the schedule."
            )
        confirm = st.checkbox(
            "I have reviewed this workflow's steps and approve unattended "
            "execution when the app is running.",
            key="schedule_approval",
        )
        with st.form("new_schedule"):
            k1, k2, k3 = st.columns(3)
            kind = k1.selectbox(
                "Frequency", list(_KIND_LABELS),
                format_func=lambda k: _KIND_LABELS[k],
            )
            run_time = k2.time_input("Time of day", time(9, 0))
            weekday = None
            run_date = None
            if kind == "weekly":
                weekday = k3.selectbox("Weekday", list(range(7)),
                                       format_func=lambda d: WEEKDAYS[d])
            elif kind == "once":
                run_date = k3.date_input("Run date",
                                         datetime.now().date()).isoformat()
            headless = st.checkbox(
                "Run headless (no visible browser window)", value=False,
                help="Visible-browser execution is the reliable default for "
                     "unattended runs; headless may behave differently on "
                     "some sites.",
            )
            # Build the Schedule object now so validation can run on it.
            schedule = Schedule(
                schedule_id=new_id("sched_"),
                workflow_id=workflow_id,
                kind=kind,
                time_of_day=f"{run_time.hour:02d}:{run_time.minute:02d}",
                weekday=weekday if kind == "weekly" else None,
                run_date=run_date if kind == "once" else None,
                timezone=settings.timezone,
                enabled=True,
                status=SCHEDULE_ACTIVE,
                options={"headless": headless},
            )
            errors = schedule.validate()
            submitted = st.form_submit_button(
                "💾 Create schedule",
                type="primary",
                disabled=not confirm,
                key="schedule_create",
            )
            if submitted:
                if wf.desktop_steps:
                    errors = ["This workflow contains desktop actions and cannot "
                              "be scheduled for unattended execution."]
                elif wf.sensitive_steps:
                    errors = ["This workflow contains sensitive steps and cannot "
                              "be scheduled for unattended execution."]
                if errors:
                    for err in errors:
                        st.error(err)
                else:
                    schedule.compute_next()
                    schedule.options = {"headless": headless}
                    schedule.next_run_at = schedule.next_run_at
                    schedule.last_run_at = ""
                    schedule.created_at = now_iso()
                    schedule.updated_at = now_iso()
                    db.save_schedule(schedule.to_dict())
                    st.success(
                        f"Schedule created for '{wf.name}' (id {schedule.schedule_id}). "
                        "Schedules only fire while the application is running; "
                        "missed runs are caught up within 60 minutes or recorded "
                        "as missed."
                    )
                    st.rerun()
def _schedule_list(db: Database, workflows: List[Workflow]) -> None:
    """List saved schedules with enable/disable/edit/delete controls."""
    st.subheader("📋 Saved schedules")
    rows = db.list_schedules()
    if not rows:
        st.caption("No schedules yet.")
        return

    names = {w.workflow_id: w.name for w in workflows}
    editing_id = st.session_state.get("editing_schedule")

    for data in rows:
        schedule = Schedule.from_dict(data)
        wf_name = names.get(schedule.workflow_id, "‹deleted workflow›")
        state_icon = {
            "active": "🟢", "disabled": "⏸️", "completed": "✅", "failed": "❌",
        }.get(schedule.status, "•")
        recurrence = _KIND_LABELS.get(schedule.kind, schedule.kind)
        if schedule.kind == "weekly" and schedule.weekday is not None:
            recurrence = f"{WEEKDAYS[schedule.weekday]}s"
        next_run = schedule.next_run_at.replace("T", " ")[:16] or "—"

        with st.container(border=True):
            left, controls = st.columns([5, 2])
            left.markdown(f"**{wf_name}** — {state_icon} `{schedule.status}`")
            left.caption(
                f"{recurrence} at {schedule.time_of_day} · next: {next_run} · "
                f"last run: {schedule.last_run_at.replace('T', ' ')[:16] or '—'}"
            )
            b1, b2, b3 = controls.columns(3)
            enabled_key = f"toggle_{schedule.schedule_id}"
            if schedule.status == "completed":
                b1.button("✓", key=enabled_key, disabled=True, help="Completed")
            elif b1.button(
                "⏸️" if schedule.enabled else "▶️",
                key=enabled_key,
                help="Disable" if schedule.enabled else "Enable",
            ):
                schedule.enabled = not schedule.enabled
                schedule.status = ("disabled" if not schedule.enabled
                                   else "active")
                if schedule.enabled:
                    schedule.compute_next()
                db.save_schedule(schedule.to_dict())
                st.rerun()
            if b2.button("✏️", key=f"edit_{schedule.schedule_id}",
                         help="Edit schedule"):
                st.session_state.editing_schedule = schedule.schedule_id
                st.rerun()
            if b3.button("🗑️", key=f"del_{schedule.schedule_id}",
                         help="Delete schedule"):
                st.session_state.confirm_delete_schedule = schedule.schedule_id
                st.rerun()

        if editing_id == schedule.schedule_id:
            _edit_form(db, schedule)

    confirm = st.session_state.get("confirm_delete_schedule")
    if confirm:
        with st.container(border=True):
            st.warning("Delete this schedule and its run history?")
            d1, d2 = st.columns(2)
            if d1.button("Yes, delete", type="primary", key="del_ok"):
                db.delete_schedule(confirm)
                st.session_state.pop("confirm_delete_schedule", None)
                st.rerun()
            if d2.button("Cancel", key="del_no"):
                st.session_state.pop("confirm_delete_schedule", None)
                st.rerun()


def _unresolved_claims(db: Database) -> None:
    """Show active occurrence claims and require audited operator resolution."""
    st.subheader("⚠️ Unresolved scheduled occurrences")
    claims = db.list_unresolved_occurrence_claims()
    if not claims:
        st.caption("No active unresolved occurrence claims.")
        return

    for claim in claims:
        claim["evidence"] = classify_occurrence_evidence(claim["runs"])

    pending = st.session_state.get("pending_claim_resolution")
    pending_claim = next(
        (claim for claim in claims if str(claim["claim_id"]) == (
            str(pending["claim_id"]) if pending else ""
        )),
        None,
    )
    if pending and (
        pending_claim is None
        or pending_claim["evidence"]["kind"] != pending["resolution"]
    ):
        st.session_state.pop("pending_claim_resolution", None)
        pending = None

    for claim in claims:
        linked_runs = claim["runs"]
        evidence = claim["evidence"]
        resolution = evidence["kind"]
        labels = {
            "not_started": "Confirmed not started",
            "completed": "Confirmed completed execution",
            "failed": "Confirmed execution failure",
            "uncertain": "Uncertain — resolution is not permitted",
        }

        schedule_name = claim["schedule_name"] or "‹deleted workflow›"
        with st.expander(
            f"{schedule_name} — claim {claim['claim_id']}", expanded=True
        ):
            st.markdown(f"**Evidence:** {labels[resolution]}")
            st.caption(evidence["reason"])
            st.write(f"Schedule: {schedule_name}")
            st.code(claim["schedule_id"], language=None)
            st.write(f"Occurrence: {claim['next_run_at']}")
            st.write(f"Claim status: {claim['status']}")
            st.write(f"Claimed at: {claim['claimed_at']}")
            st.write(
                f"Schedule updated at: {claim['schedule_updated_at'] or '—'}"
            )
            if linked_runs:
                for run in linked_runs:
                    st.markdown(
                        f"**Schedule run:** `{run['schedule_run_id']}` · "
                        f"status `{run['run_status']}`"
                    )
                    st.write(
                        f"Execution: `{run['execution_id'] or '—'}` · "
                        f"status `{run['execution_status'] or '—'}`"
                    )
                    if run["execution_started_at"] or run["actual_start"]:
                        st.write(
                            "Started: "
                            f"{run['execution_started_at'] or run['actual_start']}"
                        )
                    if run["execution_finished_at"] or run["actual_end"]:
                        st.write(
                            "Finished: "
                            f"{run['execution_finished_at'] or run['actual_end']}"
                        )
                    reason = run["execution_error"] or run["message"]
                    if reason:
                        st.caption(f"Recorded reason: {reason}")
                    if run["execution_summary"]:
                        st.caption(f"Execution summary: {run['execution_summary']}")
            else:
                st.caption("No schedule-run record is linked to this claim.")

            if resolution == "not_started":
                if st.button(
                    "Confirm workflow was not started",
                    key=f"claim_not_started_{claim['claim_id']}",
                ):
                    st.session_state.pending_claim_resolution = {
                        "claim_id": str(claim["claim_id"]),
                        "resolution": "not_started",
                    }
                    st.rerun()
            elif resolution == "completed":
                if st.button(
                    "Confirm execution completed",
                    key=f"claim_completed_{claim['claim_id']}",
                ):
                    st.session_state.pending_claim_resolution = {
                        "claim_id": str(claim["claim_id"]),
                        "resolution": "completed",
                    }
                    st.rerun()
            elif resolution == "failed":
                if st.button(
                    "Confirm execution failed",
                    key=f"claim_failed_{claim['claim_id']}",
                ):
                    st.session_state.pending_claim_resolution = {
                        "claim_id": str(claim["claim_id"]),
                        "resolution": "failed",
                    }
                    st.rerun()
            else:
                st.warning(
                    "This occurrence remains uncertain. Keep its claim active; "
                    "no resolution action is available."
                )

    resolutions = db.list_occurrence_claim_resolutions(limit=20)
    if resolutions:
        with st.expander("Recent operator resolutions"):
            st.dataframe(
                [
                    {
                        "schedule": row["schedule_name"] or row["schedule_id"],
                        "schedule ID": row["schedule_id"],
                        "occurrence": row["next_run_at"],
                        "resolution": row["resolution"],
                        "claim status": row["status"],
                        "resolved at": row["resolved_at"],
                        "reason": row["reason"],
                    }
                    for row in resolutions
                ],
                use_container_width=True,
                hide_index=True,
            )

    pending = st.session_state.get("pending_claim_resolution")
    if pending:
        resolution = pending["resolution"]
        labels = {
            "not_started": "confirmed not started",
            "completed": "confirmed completed",
            "failed": "confirmed failed",
        }
        st.warning(
            f"Resolve claim {pending['claim_id']} as "
            f"**{labels.get(resolution, 'unknown')}**. This decision is recorded "
            "with your reason. Resolving a claim does not automatically replay "
            "its occurrence."
        )
        if resolution == "not_started":
            st.info(
                "The original occurrence timestamp remains protected by duplicate "
                "prevention. To retry, edit the schedule to create a new occurrence."
            )
        reason = st.text_area(
            "Operator reason",
            key=f"claim_resolution_reason_{pending['claim_id']}",
        )
        confirmed = st.checkbox(
            f"I confirm this occurrence is {labels.get(resolution, 'resolved')}.",
            key=f"claim_resolution_confirm_{pending['claim_id']}",
        )
        confirm_column, cancel_column = st.columns(2)
        confirm_resolution = confirm_column.button(
            "Confirm and record resolution",
            disabled=not confirmed or not reason.strip(),
            key=f"claim_resolution_submit_{pending['claim_id']}",
        )
        cancel_resolution = cancel_column.button(
            "Cancel",
            key=f"claim_resolution_cancel_{pending['claim_id']}",
        )
        if cancel_resolution:
            st.session_state.pop("pending_claim_resolution", None)
            st.rerun()
        if confirm_resolution:
            try:
                db.resolve_occurrence_claim(
                    pending["claim_id"], resolution, reason
                )
            except (ValueError, sqlite3.Error) as exc:
                logging.getLogger(__name__).exception(
                    "Could not resolve occurrence claim %s.",
                    pending["claim_id"],
                )
                st.error(f"Could not resolve claim: {exc}")
            else:
                st.session_state.pop("pending_claim_resolution", None)
                st.success("Occurrence resolution recorded.")
                st.rerun()


def _edit_form(db: Database, schedule: Schedule) -> None:
    """Inline editor for one schedule."""
    with st.container(border=True):
        st.markdown(f"**Edit schedule** (`{schedule.schedule_id}`)")
        e1, e2, e3 = st.columns(3)
        kind = e1.selectbox(
            "Frequency", list(_KIND_LABELS), index=list(KINDS).index(schedule.kind),
            format_func=lambda k: _KIND_LABELS[k], key="edit_kind",
        )
        current = datetime.strptime(schedule.time_of_day, "%H:%M").time()
        new_time = e2.time_input("Time of day", current, key="edit_time")
        weekday = schedule.weekday
        run_date = schedule.run_date
        if kind == "weekly":
            weekday = e3.selectbox(
                "Weekday", list(range(7)),
                index=(schedule.weekday or 0),
                format_func=lambda d: WEEKDAYS[d], key="edit_weekday",
            )
        elif kind == "once":
            base = (datetime.fromisoformat(schedule.run_date).date()
                    if schedule.run_date else datetime.now().date())
            run_date = e3.date_input("Run date", base,
                                     key="edit_date").isoformat()
        c1, c2 = st.columns(2)
        if c1.button("💾 Save changes", type="primary", key="edit_save"):
            schedule.kind = kind
            schedule.time_of_day = f"{new_time.hour:02d}:{new_time.minute:02d}"
            schedule.weekday = weekday if kind == "weekly" else None
            schedule.run_date = run_date if kind == "once" else None
            errors = schedule.validate()
            if errors:
                st.error("; ".join(errors))
            else:
                if schedule.status in ("completed", "failed") and schedule.enabled:
                    schedule.status = "active"
                schedule.compute_next()
                db.save_schedule(schedule.to_dict())
                st.session_state.pop("editing_schedule", None)
                st.rerun()
        if c2.button("Cancel", key="edit_cancel"):
            st.session_state.pop("editing_schedule", None)
            st.rerun()


def _history(db: Database) -> None:
    """Previous scheduled executions."""
    st.subheader("📜 Scheduled run history")
    runs = db.list_schedule_runs(limit=30)
    if not runs:
        st.caption("No scheduled runs recorded yet.")
        return
    rows = []
    for run in runs:
        icon = _STATUS_ICONS.get(run["status"], "•")
        rows.append({
            "when (planned)": run["planned_time"].replace("T", " ")[:16],
            "status": f"{icon} {run['status']}",
            "message": (run["message"] or "")[:80],
            "execution": run["execution_id"] or "—",
        })
    st.dataframe(rows, use_container_width=True, hide_index=True)
