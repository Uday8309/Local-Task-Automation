"""Visual workflow builder - pure data logic (no UI code).

Converts between the visual editor's plain-dict "rows" and the existing
:class:`~automation.models.Workflow` schema. All safety properties are
delegated to the existing pipeline:

* only actions listed in ``ALLOWED_ACTIONS`` can ever be built
  (``step_from_row`` refuses anything else - no arbitrary code in steps);
* everything is re-validated with ``validate_workflow`` before save/execute;
* opening an existing workflow preserves its ``workflow_id`` (and
  ``created_at``) so saved history keeps pointing at the same workflow.

The Streamlit page (ui/workflow_builder.py) is a thin layer on top of this
module; tests exercise this module directly.
"""

from __future__ import annotations

from typing import Any, Dict, List, Optional

from .models import (
    ALLOWED_ACTIONS,
    BROWSER_ACTIONS,
    CSV_ACTIONS,
    DESKTOP_ACTIONS,
    FILE_ACTIONS,
    SENSITIVE_KEYWORDS,
    Step,
    Workflow,
    new_id,
    now_iso,
)
from .validator import validate_workflow

# ---------------------------------------------------------------------------
# Action catalog: which fields the visual editor renders per action.
# kind: "text" | "textarea" | "select" | "number"
# ---------------------------------------------------------------------------
_FIELD_TARGET = {"name": "target", "label": "Target", "kind": "text",
                 "required": True, "help": ""}
_FIELD_VALUE = {"name": "value", "label": "Value", "kind": "text",
                "required": True, "help": ""}

ACTION_CATALOG: Dict[str, List[Dict[str, Any]]] = {
    # --- browser ----------------------------------------------------------
    "open_url": [
        {"name": "url", "label": "URL (http/https)", "kind": "text",
         "required": True, "help": "Only http:// and https:// are allowed."},
    ],
    "click": [_FIELD_TARGET],
    "fill": [_FIELD_TARGET, _FIELD_VALUE],
    "select_option": [_FIELD_TARGET, _FIELD_VALUE],
    "check": [_FIELD_TARGET],
    "uncheck": [_FIELD_TARGET],
    "wait_for_element": [_FIELD_TARGET],
    "wait_for_download": [
        {"name": "value", "label": "Destination folder", "kind": "text",
         "required": False, "help": "Relative to the download directory."},
    ],
    "take_screenshot": [
        {"name": "target", "label": "Screenshot name", "kind": "text",
         "required": False, "help": ""},
    ],
    "verify_text": [
        {"name": "value", "label": "Text that must be visible", "kind": "text",
         "required": True, "help": ""},
    ],
    "verify_url": [
        {"name": "value", "label": "URL fragment", "kind": "text",
         "required": True, "help": ""},
    ],
    "extract_text": [_FIELD_TARGET, _FIELD_VALUE],
    # --- file -------------------------------------------------------------
    "create_folder": [_FIELD_TARGET],
    "list_files": [_FIELD_TARGET],
    "copy_file": [_FIELD_TARGET,
                  {"name": "value", "label": "Destination", "kind": "text",
                   "required": True, "help": ""}],
    "move_file": [_FIELD_TARGET,
                  {"name": "value", "label": "Destination", "kind": "text",
                   "required": True, "help": ""}],
    "rename_file": [_FIELD_TARGET,
                    {"name": "value", "label": "New name", "kind": "text",
                     "required": True, "help": ""}],
    "verify_file_exists": [_FIELD_TARGET],
    # --- csv ----------------------------------------------------------------
    "read_csv": [
        {"name": "target", "label": "CSV input path", "kind": "text",
         "required": True, "help": "Path inside an allowed directory."},
    ],
    "filter_rows": [
        {"name": "target", "label": "CSV input path", "kind": "text",
         "required": True, "help": "Path inside an allowed directory."},
        {"name": "value", "label": "Filter, e.g. eq(Product, \"Pen\")",
         "kind": "text", "required": True,
         "help": "eq/ne/gt/lt/ge/le, e.g. ge(Price, \"20\")."},
        {"name": "url", "label": "Output CSV (optional)", "kind": "text",
         "required": False, "help": "Written only when provided."},
    ],
    "select_columns": [
        {"name": "target", "label": "CSV input path", "kind": "text",
         "required": True, "help": "Path inside an allowed directory."},
        {"name": "value", "label": "Columns, e.g. select_columns(a, b)",
         "kind": "text", "required": True,
         "help": "Column names to keep, e.g. select_columns(Product, Price)."},
        {"name": "url", "label": "Output CSV (optional)", "kind": "text",
         "required": False, "help": "Written only when provided."},
    ],
    "calculate_summary": [
        {"name": "target", "label": "CSV input path", "kind": "text",
         "required": True, "help": "Path inside an allowed directory."},
        {"name": "value", "label": "Summary, e.g. sum(Price)",
         "kind": "text", "required": True,
         "help": "sum(column), avg(column) or count."},
    ],
    "write_csv": [
        {"name": "target", "label": "Input source path", "kind": "text",
         "required": True, "help": "CSV whose rows are written out."},
        {"name": "value", "label": "Output CSV path", "kind": "text",
         "required": True,
         "help": "Must not exist unless the step is approved as sensitive."},
    ],
    # --- desktop ----------------------------------------------------------
    "desktop_move": [
        {"name": "target", "label": "Coordinates 'x,y'", "kind": "text",
         "required": True, "help": "Screen coordinates; checked against the "
                                   "live screen at execution time."},
    ],
    "desktop_click": [
        {"name": "target", "label": "Coordinates 'x,y'", "kind": "text",
         "required": True, "help": ""},
        {"name": "value", "label": "Button", "kind": "select",
         "required": False, "options": ["", "left", "right"], "help": ""},
    ],
    "desktop_double_click": [
        {"name": "target", "label": "Coordinates 'x,y'", "kind": "text",
         "required": True, "help": ""},
    ],
    "desktop_type": [
        {"name": "value", "label": "Text to type", "kind": "textarea",
         "required": True, "help": "Sensitive text (passwords, OTPs, card "
                                   "numbers) is rejected by the validator."},
    ],
    "desktop_press": [
        {"name": "value", "label": "Key / combination", "kind": "text",
         "required": True, "help": "Allowlisted keys only, e.g. enter, "
                                   "ctrl+c. Win/Meta and system combos are "
                                   "rejected."},
    ],
    "desktop_wait": [
        {"name": "value", "label": "Seconds (max 30)", "kind": "number",
         "required": True, "help": ""},
    ],
    "desktop_screenshot": [
        {"name": "target", "label": "Screenshot name", "kind": "text",
         "required": False, "help": ""},
    ],
    "desktop_verify_window": [
        {"name": "target", "label": "Window title contains", "kind": "text",
         "required": True, "help": ""},
    ],
}


def catalog_groups() -> Dict[str, List[str]]:
    """Actions grouped for the editor, keyed by engine."""
    return {
        "Browser": [a for a in BROWSER_ACTIONS if a in ACTION_CATALOG],
        "File": [a for a in FILE_ACTIONS if a in ACTION_CATALOG],
        "CSV": [a for a in CSV_ACTIONS if a in ACTION_CATALOG],
        "Desktop": [a for a in DESKTOP_ACTIONS if a in ACTION_CATALOG],
    }


def fields_for(action: str) -> List[Dict[str, Any]]:
    """Field specs the editor should render for *action* (empty if unknown)."""
    return [dict(f) for f in ACTION_CATALOG.get(action, [])]


def suggest_sensitive(description: str, value: str = "") -> bool:
    """True when a description/value looks like a sensitive action."""
    haystack = f"{description} {value}".lower()
    return any(word in haystack for word in SENSITIVE_KEYWORDS)


# ---------------------------------------------------------------------------
# Row <-> Step conversion
# ---------------------------------------------------------------------------
# Step fields the visual editor may set. Anything else in a row is dropped,
# so a crafted row can never smuggle extra attributes into a workflow.
_ROW_FIELDS = ("step_id", "action", "target", "value", "url", "description",
               "timeout", "retry_count", "expected_result",
               "requires_manual", "sensitive")


def row_from_step(step: Step) -> Dict[str, Any]:
    """Project a Step onto a plain-dict row for the visual editor."""
    return {field: getattr(step, field) for field in _ROW_FIELDS}


def step_from_row(row: Dict[str, Any]) -> Step:
    """Build a Step from a visual-editor row.

    Raises ValueError when the action is not in ALLOWED_ACTIONS - the
    builder can never introduce new executable behaviour.
    """
    action = str(row.get("action") or "").strip()
    if action not in ALLOWED_ACTIONS:
        raise ValueError(
            f"Unknown action '{action}' - only existing workflow actions "
            "can be built.")
    data = {field: row.get(field) for field in _ROW_FIELDS
            if field in row}
    # Reuse the schema's own coercion rules (str/int/bool normalization).
    data["step_id"] = str(data.get("step_id") or "") or new_id("step_")
    data["action"] = action
    return Step.from_dict(data)


def rows_from_steps(steps: List[Step]) -> List[Dict[str, Any]]:
    """Project a step list onto editor rows (order preserved)."""
    return [row_from_step(s) for s in steps]


def steps_from_rows(rows: List[Dict[str, Any]]) -> List[Step]:
    """Convert editor rows back to Steps (order preserved)."""
    return [step_from_row(r) for r in rows]


# ---------------------------------------------------------------------------
# Reordering / removal (pure functions; the caller owns the session state)
# ---------------------------------------------------------------------------
def move_row(rows: List[Dict[str, Any]], index: int,
             delta: int) -> List[Dict[str, Any]]:
    """Return a copy of *rows* with row *index* moved by *delta*.

    Index out of range or a move that would leave the list raises
    ValueError; otherwise the original list is not mutated.
    """
    if not 0 <= index < len(rows):
        raise ValueError(f"Row index {index} is out of range.")
    target = index + delta
    if not 0 <= target < len(rows):
        raise ValueError("Cannot move the row beyond the list boundary.")
    copied = list(rows)
    row = copied.pop(index)
    copied.insert(target, row)
    return copied


def remove_row(rows: List[Dict[str, Any]], index: int) -> List[Dict[str, Any]]:
    """Return a copy of *rows* without the row at *index*."""
    if not 0 <= index < len(rows):
        raise ValueError(f"Row index {index} is out of range.")
    return [r for i, r in enumerate(rows) if i != index]


# ---------------------------------------------------------------------------
# Workflow assembly + validation
# ---------------------------------------------------------------------------
def workflow_from_rows(rows: List[Dict[str, Any]], *, workflow_id: str,
                       name: str, description: str = "",
                       timeout: int = 600,
                       expected_outcome: str = "",
                       created_at: str = "") -> Workflow:
    """Assemble a Workflow from visual-editor rows.

    ``workflow_id`` is always supplied by the caller so that editing an
    existing workflow keeps its identity; ``created_at`` is preserved when
    provided so first-save timestamps do not drift.
    """
    steps = steps_from_rows(rows)
    seen = set()
    for step in steps:
        if step.step_id in seen:
            step.step_id = new_id("step_")
        seen.add(step.step_id)
    return Workflow(
        workflow_id=workflow_id,
        name=(name or "").strip(),
        description=description or "",
        steps=steps,
        timeout=int(timeout),
        expected_outcome=expected_outcome or "",
        created_at=created_at or now_iso(),
        updated_at=now_iso(),
    )


def validate_rows(rows: List[Dict[str, Any]]) -> List[str]:
    """Validate editor rows as a workflow (empty = valid).

    Row-level problems (unknown actions) surface as conversion errors;
    everything else is reported by the existing validator.
    """
    try:
        steps = steps_from_rows(rows)
    except ValueError as exc:
        return [str(exc)]
    wf = Workflow(workflow_id="wf_preview", name="Preview", steps=steps)
    return validate_workflow(wf)

