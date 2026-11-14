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

from .actions import BY_NAME as _ACTION_SPECS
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
from .validator import classify_step_risk, validate_workflow

# ---------------------------------------------------------------------------
# Action catalog: which fields the visual editor renders per action.
# kind: "text" | "textarea" | "select" | "number"
# ---------------------------------------------------------------------------
_FIELD_TARGET = {"name": "target", "label": "Target", "kind": "text",
                 "required": True, "help": ""}
_FIELD_VALUE = {"name": "value", "label": "Value", "kind": "text",
                "required": True, "help": ""}

# ---------------------------------------------------------------------------
# Action catalog: which fields the visual editor renders per action.
# kind: "text" | "textarea" | "select" | "number"
#
# Generated from the declarative registry (automation/actions.py) so the
# catalog cannot drift from the validated action contracts. Presentational
# details (labels, kinds, select options) live in _FIELD_PRESENTATION;
# required-ness follows the validator-backed registry spec.
# ---------------------------------------------------------------------------
_FIELD_TARGET = {"name": "target", "label": "Target", "kind": "text",
                 "required": True, "help": ""}
_FIELD_VALUE = {"name": "value", "label": "Value", "kind": "text",
                "required": True, "help": ""}

# Per-action presentational overrides (label/kind/options/help shown in the
# editor). "required" is NOT overridable here - it always follows the
# registry spec, except the two documented builder-strictness cases
# (rename_file + extract_text value) flagged explicitly below.
_FIELD_PRESENTATION: Dict[str, Dict[str, Dict[str, Any]]] = {
    "open_url": {"url": {"label": "URL (http/https)",
                         "help": "Only http:// and https:// are allowed."}},
    "wait_for_download": {"value": {"label": "Destination folder",
                                    "help": "Relative to the download directory."}},
    "take_screenshot": {"target": {"label": "Screenshot name"}},
    "verify_text": {"value": {"label": "Text that must be visible"}},
    "verify_url": {"value": {"label": "URL fragment"}},
    "copy_file": {"value": {"label": "Destination"}},
    "move_file": {"value": {"label": "Destination"}},
    "rename_file": {"value": {"label": "New name", "required": True}},
    "extract_text": {"value": {"required": True}},
    "read_csv": {"target": {"label": "CSV input path",
                            "help": "Path inside an allowed directory."}},
    "filter_rows": {"target": {"label": "CSV input path",
                               "help": "Path inside an allowed directory."},
                    "value": {"label": 'Filter, e.g. eq(Product, "Pen")',
                              "help": 'eq/ne/gt/lt/ge/le, e.g. ge(Price, "20").'},
                    "url": {"label": "Output CSV (optional)",
                            "help": "Written only when provided."}},
    "select_columns": {"target": {"label": "CSV input path",
                                  "help": "Path inside an allowed directory."},
                       "value": {"label": "Columns, e.g. select_columns(a, b)",
                                 "help": "Column names to keep, e.g. select_columns(Product, Price)."},
                       "url": {"label": "Output CSV (optional)",
                               "help": "Written only when provided."}},
    "calculate_summary": {"target": {"label": "CSV input path",
                                     "help": "Path inside an allowed directory."},
                          "value": {"label": "Summary, e.g. sum(Price)",
                                    "help": "sum(column), avg(column) or count."}},
    "write_csv": {"target": {"label": "Input source path",
                             "help": "CSV whose rows are written out."},
                  "value": {"label": "Output CSV path",
                            "help": "Must not exist unless the step is approved as sensitive."}},
    "desktop_move": {"target": {"label": "Coordinates 'x,y'",
                                "help": "Screen coordinates; checked against the live screen at execution time."}},
    "desktop_click": {"target": {"label": "Coordinates 'x,y'"},
                      "value": {"label": "Button", "kind": "select",
                                "options": ["", "left", "right"]}},
    "desktop_double_click": {"target": {"label": "Coordinates 'x,y'"}},
    "desktop_type": {"value": {"label": "Text to type", "kind": "textarea",
                               "help": "Sensitive text (passwords, OTPs, card numbers) is rejected by the validator."}},
    "desktop_press": {"value": {"label": "Key / combination",
                                "help": "Allowlisted keys only, e.g. enter, ctrl+c. Win/Meta and system combos are rejected."}},
    "desktop_wait": {"value": {"label": "Seconds (max 30)", "kind": "number"}},
    "desktop_screenshot": {"target": {"label": "Screenshot name"}},
    "desktop_verify_window": {"target": {"label": "Window title contains"}},
}


def _field_for(action: str, slot: str) -> Dict[str, Any]:
    """Build one editor field dict for *action*/*slot* from the registry."""
    spec = _ACTION_SPECS[action]
    if slot == "target":
        base = dict(_FIELD_TARGET)
        # target_or_value means "either target or value" - each field is
        # shown but not individually required; the pair jointly satisfies
        # validation. This is an intentional improvement over the old
        # hand-written catalog, which hid the value option entirely.
        required = bool(spec.target_required) if not spec.target_or_value else False
    elif slot == "value":
        base = dict(_FIELD_VALUE)
        required = bool(spec.value_required) if not spec.target_or_value else False
    else:  # url slot
        base = {"name": "url", "label": "URL", "kind": "text",
                "required": False, "help": ""}
        required = bool(spec.url_required)
    overrides = _FIELD_PRESENTATION.get(action, {}).get(slot, {})
    strict_required = overrides.get("required", None)
    if strict_required is True:
        # Documented builder-strictness only (rename_file, extract_text
        # value): the editor demands a value the validator does not.
        required = True
    for key, val in overrides.items():
        if key != "required":
            base[key] = val
    base["required"] = required
    if spec.url_optional and slot == "url" and not base.get("help"):
        base["help"] = "Written only when provided."
    return base


def _catalog_entry(action: str) -> List[Dict[str, Any]]:
    """Field list for *action*: target?, value?, url? - in that order."""
    spec = _ACTION_SPECS[action]
    present = _FIELD_PRESENTATION.get(action, {})
    fields: List[Dict[str, Any]] = []
    if spec.target_required or spec.target_or_value or spec.target_optional \
            or "target" in present:
        fields.append(_field_for(action, "target"))
    if spec.value_required or spec.target_or_value or "value" in present:
        fields.append(_field_for(action, "value"))
    if spec.url_required or spec.url_optional or "url" in present:
        fields.append(_field_for(action, "url"))
    return fields


ACTION_CATALOG: Dict[str, List[Dict[str, Any]]] = {
    name: _catalog_entry(name) for name in ALLOWED_ACTIONS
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
    step = Step.from_dict(data)
    # Preserve any existing approval flag and add the shared backend risk
    # classification when an editor changes an action into a risky one.
    if classify_step_risk(step):
        step.sensitive = True
    return step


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

