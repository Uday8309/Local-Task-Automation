"""Create / edit automation page.

Workflow: enter metadata -> upload or paste documentation -> parse into
structured steps -> preview instructions and issues -> edit steps ->
validate -> save locally.
"""

from __future__ import annotations

from typing import List

import streamlit as st

from automation.database import Database
from automation.models import (
    ALLOWED_ACTIONS, ParseResult, Step, Workflow, new_id,
)
from automation.nl_interpreter import interpret_task, offer_ollama_proposal
from automation.parser import parse_documentation
from automation.settings_store import Settings
from automation.validator import validate_workflow

_MAX_UPLOAD_BYTES_DEFAULT = 1_048_576


def _editor_key(base: str, editing_id: str | None) -> str:
    """Return a widget key scoped to the workflow being edited."""
    return f"{base}_{editing_id or 'new'}"


def render(db: Database, settings: Settings) -> None:
    """Render the create/edit automation page."""
    editing_id: str | None = st.session_state.get("editing_workflow_id")

    # When the user picks a different workflow (or switches between create
    # and edit), drop widget state scoped to the previous target. Streamlit
    # otherwise reuses widget values by key, which made the Edit screen show
    # blank / stale fields even though the workflow loaded correctly.
    last_loaded_for = st.session_state.get("_editor_loaded_for")
    if last_loaded_for != editing_id:
        for key in list(st.session_state.keys()):
            if key.startswith(("edit_name_", "edit_desc_", "edit_doc_",
                               "edit_nl_", "edit_expected_")):
                st.session_state.pop(key, None)
        # Force a fresh preload for the newly selected workflow.
        st.session_state.parse_result = None
        st.session_state["_editor_loaded_for"] = editing_id

    editing: Workflow | None = None
    if editing_id:
        loaded = db.get_workflow(editing_id)
        if loaded is None:
            st.error(f"Workflow **{editing_id}** could not be loaded from "
                     "the local library. It may have been deleted.")
            return
        editing = loaded
        st.title(f"✏️ Edit automation: {editing.name}")
    else:
        st.title("➕ Create automation")

    if "parse_result" not in st.session_state:
        st.session_state.parse_result = None
    if st.session_state.parse_result is None and editing is not None:
        # Preload saved steps so the step editor / validation show
        # immediately without requiring "Parse instructions" again.
        # The original documentation text was never persisted (the model
        # stores only structured steps), so preserve the executable steps
        # as-is instead of inventing instructions.
        st.session_state.parse_result = ParseResult(
            workflow=editing, issues=[], instructions=[],
        )
    result: ParseResult | None = st.session_state.parse_result
    if result is not None and editing is not None:
        if result.workflow.workflow_id == editing.workflow_id:
            # Keep editing the same in-memory object so metadata changes
            # made in the form below are not lost on rerun.
            editing = result.workflow
        else:
            # Safety: parse_result belongs to a different workflow (should
            # not happen after the reset above) — re-anchor it.
            st.session_state.parse_result = ParseResult(
                workflow=editing, issues=[], instructions=[],
            )
            result = st.session_state.parse_result

    _metadata_form(db, settings, editing)

    # Sync metadata widget values into the workflow object *before*
    # preview/validation/save so a harmless name/description/expected-outcome
    # edit persists even when the user never clicks "Parse instructions".
    if result is not None:
        _sync_metadata_to_workflow(result.workflow, editing_id)

    st.divider()

    if result is None:
        st.info("Enter a name and documentation above, then click "
                "**Parse instructions** to build the workflow.")
        return

    if editing is not None and not result.workflow.steps:
        st.error("The saved workflow has no executable steps to display. "
                 "Paste documentation above and click **Parse instructions**, "
                 "or add a step below.")
    _preview(result)
    _step_editor(result.workflow, editing_id)
    _actions(db, result, editing)


def _sync_metadata_to_workflow(workflow: Workflow, editing_id: str | None) -> None:
    """Copy current metadata widget values into *workflow* in place."""
    name_key = _editor_key("edit_name", editing_id)
    desc_key = _editor_key("edit_desc", editing_id)
    expected_key = _editor_key("edit_expected", editing_id)
    if name_key in st.session_state and str(st.session_state[name_key] or "").strip():
        workflow.name = str(st.session_state[name_key]).strip()
    if desc_key in st.session_state:
        workflow.description = str(st.session_state[desc_key] or "")
    if expected_key in st.session_state:
        workflow.expected_outcome = str(st.session_state[expected_key] or "")


def _metadata_form(db: Database, settings: Settings, editing: Workflow | None) -> None:
    """Name, description, documentation input and parse button."""
    editing_id = editing.workflow_id if editing else None
    with st.container(border=True):
        name = st.text_input(
            "Automation name",
            value=editing.name if editing else "",
            placeholder="Monthly report download",
            key=_editor_key("edit_name", editing_id),
        )
        description = st.text_area(
            "Description",
            value=editing.description if editing else "",
            height=80,
            key=_editor_key("edit_desc", editing_id),
        )

        tabs = st.tabs(
            ["📋 Paste documentation", "📁 Upload file", "💬 Plain English"]
        )
        doc_key = _editor_key("edit_doc", editing_id)
        if doc_key not in st.session_state:
            st.session_state[doc_key] = ""
        nl_key = _editor_key("edit_nl", editing_id)
        if nl_key not in st.session_state:
            st.session_state[nl_key] = ""
        content = ""
        filename = ""
        with tabs[0]:
            if editing is not None:
                st.caption(
                    "The original documentation text was not stored with this "
                    "workflow — only its structured steps were saved. Leave "
                    "this empty to keep the existing steps, or paste new "
                    "documentation to replace them."
                )
            content = st.text_area(
                "Task documentation (TXT or Markdown, one instruction per line)",
                height=220,
                placeholder=(
                    "Open the website https://example.com/reports\n"
                    'Click the "Download report" button\n'
                    "Wait for download\n"
                    "Save the report to reports"
                ),
                key=_editor_key("edit_doc", editing_id),
            )
        with tabs[2]:
            nl_text = st.text_area(
                "Describe the task in plain English "
                "(example: Open the website https://example.com/reports, then click Download)",
                height=120,
                key=_editor_key("edit_nl", editing_id),
            )
            n1, n2 = st.columns(2)
            nl_url = n1.text_input(
                "Website URL (used for the website / the specified site)",
                key=_editor_key("edit_nl_url", editing_id))
            nl_folder = n2.text_input(
                "Folder (used for my ... folder references)",
                key=_editor_key("edit_nl_folder", editing_id))
            use_ollama = st.checkbox(
                "Use configured Ollama endpoint (optional, falls back automatically)",
                value=False,
                key=_editor_key("edit_nl_ollama", editing_id),
            )
            st.caption(
                "Passwords, payments and logins are never automated - describe only "
                "mechanical browser/file steps."
            )
            if st.button(
                "Generate workflow from description",
                type="secondary",
                key=_editor_key("edit_nl_gen", editing_id),
            ):
                if not name.strip() or not (nl_text or "").strip():
                    st.error("Enter an automation name and a task description first.")
                else:
                    _nl_generate(
                        name=name,
                        description=description,
                        expected=st.session_state.get(
                            _editor_key("edit_expected", editing_id), "",
                        ),
                        settings=settings,
                        editing=editing,
                        nl_text=nl_text,
                        nl_url=nl_url,
                        nl_folder=nl_folder,
                        use_ollama=bool(use_ollama),
                    )
        with tabs[1]:
            uploaded = st.file_uploader(
                "TXT, Markdown or YAML (max "
                f"{settings.max_upload_bytes // 1024} KiB)",
                type=[t.lstrip(".") for t in settings.allowed_upload_types],
            )
            if uploaded is not None:
                size = getattr(uploaded, "size", 0) or len(uploaded.getvalue())
                if size > settings.max_upload_bytes:
                    st.error("File is too large - upload rejected.")
                else:
                    try:
                        content = uploaded.getvalue().decode("utf-8")
                        filename = uploaded.name
                        st.session_state.uploaded_doc = content
                        st.session_state.uploaded_name = uploaded.name
                        st.caption(f"Loaded {uploaded.name} ({size} bytes).")
                    except UnicodeDecodeError:
                        st.error("File is not valid UTF-8 text.")

        st.caption("Websites, URLs and folders are extracted from the documentation; "
                   "you can also set the expected outcome below.")
        expected = st.text_input(
            "Expected outcome (optional)",
            value=editing.expected_outcome if editing else "",
            placeholder='e.g. Page shows "Report downloaded"',
            key=_editor_key("edit_expected", editing_id),
        )

        if st.button("🔍 Parse instructions", type="primary",
                     key=_editor_key("edit_parse", editing_id)):
            # Note: Streamlit text areas commit on blur; the button click
            # itself provides the blur, so values are present on this rerun.
            if not name.strip() or not content.strip():
                st.error("Enter an automation name and some documentation first.")
            else:
                result = parse_documentation(
                    name.strip(),
                    description.strip(),
                    content,
                    filename=filename,
                    default_timeout=settings.timeout_seconds,
                )
                if expected.strip():
                    result.workflow.expected_outcome = expected.strip()
                if editing is not None:
                    result.workflow.workflow_id = editing.workflow_id
                    result.workflow.created_at = editing.created_at
                st.session_state.parse_result = result
                st.rerun()


def _nl_generate(
    name: str, description: str, expected: str, settings: Settings,
    editing: Workflow | None, nl_text: str, nl_url: str,
    nl_folder: str, use_ollama: bool,
) -> None:
    """Run the deterministic interpreter (optionally via Ollama) and adopt it."""
    ollama_errors: List[str] = []
    result: ParseResult | None = None
    clarifications: List[str] = []
    understood: List[str] = []
    source_mode = "deterministic"

    if use_ollama and settings.ollama_enabled:
        context = f"URL: {nl_url.strip()}\nFolder: {nl_folder.strip()}".strip()
        proposed, ollama_errors = offer_ollama_proposal(
            settings.ollama_endpoint, settings.ollama_model,
            nl_text.strip(), context,
            name.strip(), description.strip(), expected,
            default_timeout=settings.timeout_seconds,
        )
        if proposed is not None:
            result = proposed.parse_result
            clarifications = list(proposed.clarifications)
            understood = list(proposed.understood)
            source_mode = proposed.source_mode
    elif use_ollama and not settings.ollama_enabled:
        ollama_errors = ["Ollama is disabled in Settings - deterministic parsing used."]

    if result is None:
        nl_result = interpret_task(
            name.strip(), description.strip(), nl_text.strip(),
            url=nl_url.strip(), folder=nl_folder.strip(),
            expected=expected.strip(),
            default_timeout=settings.timeout_seconds,
        )
        result = nl_result.parse_result
        clarifications = list(nl_result.clarifications)
        understood = list(nl_result.understood)
        source_mode = nl_result.source_mode

    if editing is not None:
        result.workflow.workflow_id = editing.workflow_id
        result.workflow.created_at = editing.created_at

    st.session_state.nl_understood = understood
    st.session_state.nl_clarifications = clarifications
    st.session_state.nl_source_mode = source_mode
    for error in ollama_errors:
        st.warning(error)
    st.session_state.parse_result = result
    st.rerun()


def _preview(result: ParseResult) -> None:
    """Show extracted instructions and any parse issues."""
    st.subheader("1. Extracted instructions")
    source_mode = st.session_state.get("nl_source_mode", "")
    if source_mode:
        label = "configured Ollama endpoint" if source_mode == "ollama" else "deterministic parser"
        st.caption(f"Generated via {label}.")
    understood = st.session_state.get("nl_understood", []) or []
    clarifications = st.session_state.get("nl_clarifications", []) or []
    if understood:
        with st.expander(f"✅ Understood ({len(understood)})"):
            for clause in understood:
                st.caption(f"• {clause}")
    if clarifications:
        st.warning(
            f"{len(clarifications)} item(s) need review before this workflow can run."
        )
        for note in clarifications:
            st.caption(f"• {note}")
    if result.instructions:
        st.dataframe(
            [
                {"line": i["line"], "instruction": i["text"], "mapped action": i["action"]}
                for i in result.instructions
            ],
            use_container_width=True,
            hide_index=True,
        )
    errors = [i for i in result.issues if i.severity == "error"]
    warnings = [i for i in result.issues if i.severity == "warning"]
    if errors:
        st.warning(
            f"{len(errors)} line(s) need manual configuration before this "
            "workflow can run. They are marked in the step editor below - "
            "either fix them or delete the step."
        )
        for issue in errors:
            st.caption(f"Line {issue.line_number}: {issue.message} — \"{issue.text}\"")
    if warnings:
        with st.expander(f"ℹ️ {len(warnings)} unrecognized line(s) (ignored)"):
            for issue in warnings:
                st.caption(f"Line {issue.line_number}: {issue.text}")


def _step_editor(workflow: Workflow, editing_id: str | None = None) -> None:
    """Editable list of generated steps."""
    prefix = editing_id or "new"
    st.subheader(f"2. Workflow steps ({len(workflow.steps)})")
    if not workflow.steps:
        st.error("No steps were generated. Add one manually below or revise the docs.")
    to_delete: List[int] = []
    for index, step in enumerate(workflow.steps):
        title = step.description or step.action or "Unconfigured step"
        icon = "⚠️ " if step.requires_manual else ("🔒 " if step.sensitive else "")
        with st.expander(f"{index+1}. {icon}{title[:90]}", expanded=step.requires_manual):
            cols = st.columns([3, 2])
            new_action = cols[0].selectbox(
                "Action",
                options=["(manual - not executable)"] + list(ALLOWED_ACTIONS),
                index=(list(ALLOWED_ACTIONS).index(step.action) + 1)
                if step.action in ALLOWED_ACTIONS
                else 0,
                key=f"act_{prefix}_{index}",
            )
            step.timeout = cols[1].number_input(
                "Timeout (s)", min_value=1, max_value=600,
                value=int(step.timeout), key=f"to_{prefix}_{index}",
            )
            step.target = st.text_input(
                "Target (selector / path)", value=step.target, key=f"tgt_{prefix}_{index}",
                placeholder='role=button[name="Download"] or label="Email"',
            )
            step.value = st.text_input(
                "Value / option / text", value=step.value, key=f"val_{prefix}_{index}",
            )
            step.url = st.text_input(
                "URL (open_url / verify_url)", value=step.url, key=f"url_{prefix}_{index}",
            )
            step.description = st.text_input(
                "Description", value=step.description, key=f"desc_{prefix}_{index}",
            )
            c1, c2, c3 = st.columns(3)
            manual = c1.checkbox(
                "Needs manual configuration",
                value=step.requires_manual, key=f"man_{prefix}_{index}",
                help="Checked steps block execution until fixed.",
            )
            step.sensitive = c2.checkbox(
                "Sensitive action (asks approval)", value=step.sensitive, key=f"sens_{prefix}_{index}",
            )
            step.retry_count = c3.number_input(
                "Retries", min_value=0, max_value=5,
                value=int(step.retry_count), key=f"ret_{prefix}_{index}",
            )
            step.action = "" if new_action.startswith("(manual") else new_action
            step.requires_manual = manual
            if st.button("🗑️ Remove step", key=f"del_{prefix}_{index}"):
                to_delete.append(index)

    for index in reversed(to_delete):
        workflow.steps.pop(index)
        st.rerun()

    if st.button("➕ Add empty step"):
        workflow.steps.append(
            Step(step_id=new_id("step_"), action="open_url", description="New step")
        )
        st.rerun()



def _sync_step_widgets_to_workflow(workflow: Workflow, editing_id: str | None) -> None:
    """Copy current step widget values into *workflow* steps in place."""
    prefix = editing_id or "new"
    for index, step in enumerate(workflow.steps):
        act = st.session_state.get(f"act_{prefix}_{index}")
        if isinstance(act, str):
            step.action = "" if act.startswith("(manual") else act
        for attr, key in (("timeout", f"to_{prefix}_{index}"),
                          ("target", f"tgt_{prefix}_{index}"),
                          ("value", f"val_{prefix}_{index}"),
                          ("url", f"url_{prefix}_{index}"),
                          ("description", f"desc_{prefix}_{index}")):
            if key in st.session_state:
                val = st.session_state[key]
                setattr(step, attr, int(val) if attr == "timeout" else str(val or ""))
        if f"man_{prefix}_{index}" in st.session_state:
            step.requires_manual = bool(st.session_state[f"man_{prefix}_{index}"])
        if f"sens_{prefix}_{index}" in st.session_state:
            step.sensitive = bool(st.session_state[f"sens_{prefix}_{index}"])
        if f"ret_{prefix}_{index}" in st.session_state:
            step.retry_count = int(st.session_state[f"ret_{prefix}_{index}"])


def _actions(db: Database, result: ParseResult, editing: Workflow | None) -> None:
    """Validation summary and save buttons."""
    workflow = result.workflow
    st.subheader("3. Validate & save")
    editing_id = st.session_state.get("editing_workflow_id")
    _sync_step_widgets_to_workflow(workflow, editing_id)
    errors = validate_workflow(workflow)

    if errors:
        st.error("This workflow cannot run yet:")
        for error in errors:
            st.caption(f"• {error}")
    else:
        st.success("Workflow is valid and ready to run.")

    col1, col2, col3 = st.columns([2, 2, 1])
    if col1.button("✅ Validate again", use_container_width=True):
        st.rerun()

    save_disabled = bool(errors)
    if col2.button(
        "💾 Save workflow", type="primary", use_container_width=True, disabled=save_disabled
    ):
        # If this workflow came from the library, update the existing record
        # (upsert on the stable workflow_id) instead of creating a new one.
        if editing_id is not None:
            workflow.workflow_id = editing_id
            # Preserve the original created_at so the workflow's history in
            # list_workflows / get_workflow stays tied to the original record.
            original = db.get_workflow(editing_id)
            if original is None:
                st.error(f"Workflow **{editing_id}** could not be loaded from "
                         "the local library. It may have been deleted.")
                return
            workflow.created_at = original.created_at
        errors = validate_workflow(workflow)
        if errors:
            st.error("This workflow cannot be saved:")
            for error in errors:
                st.caption(f"• {error}")
            return
        db.save_workflow(workflow)
        st.session_state.parse_result = None
        st.session_state.editing_workflow_id = None
        st.session_state.pop("uploaded_doc", None)
        st.session_state.pop("uploaded_name", None)
        st.session_state.pop("nl_understood", None)
        st.session_state.pop("nl_clarifications", None)
        st.session_state.pop("nl_source_mode", None)
        st.success(f"Saved **{workflow.name}** to the local library.")
        st.session_state.nav_request = "Automation Library"
        st.rerun()

    if col3.button("❌ Cancel", use_container_width=True):
        st.session_state.parse_result = None
        st.session_state.editing_workflow_id = None
        st.session_state.pop("nl_understood", None)
        st.session_state.pop("nl_clarifications", None)
        st.session_state.pop("nl_source_mode", None)
        st.rerun()

    with st.expander("📄 Workflow YAML preview"):
        st.code(workflow.to_yaml(), language="yaml")
