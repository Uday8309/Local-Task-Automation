"""Deterministic documentation-to-workflow parser.

Converts TXT / Markdown / YAML task documentation into a structured
:class:`~automation.models.Workflow` using explicit line rules - never by
generating executable code. Lines that cannot be interpreted confidently are
reported as issues and turned into steps flagged ``requires_manual`` so the
user can clarify or fix them instead of the parser guessing.
"""

from __future__ import annotations

import re
from typing import Any, Dict, List, Optional, Tuple

import yaml

from .models import (
    DESKTOP_ACTIONS,
    ParseIssue,
    ParseResult,
    SENSITIVE_KEYWORDS,
    Step,
    Workflow,
    new_id,
    now_iso,
)
from .validator import (
    classify_step_risk,
    sanitize_path_string,
    validate_desktop_step,
    validate_url,
)

# ---------------------------------------------------------------------------
# Compiled instruction patterns (applied in order, first match wins)
# ---------------------------------------------------------------------------

_URL_RE = re.compile(r"https?://[^\s\)\"'\]>]+", re.IGNORECASE)

_PATTERNS: List[Tuple[str, re.Pattern]] = [
    ("expected_outcome", re.compile(r"^\s*[-*]?\s*(?:expected outcome|expected result|success criteria)\s*[:\-]\s*(?P<v>.+)$", re.I)),
    # --- Desktop patterns: ONLY explicit, confidently interpretable forms.
    # They must precede the generic click/screenshot/wait patterns so that
    # e.g. "click at 100, 200" becomes a reviewed desktop action and never a
    # browser click on the text "at 100, 200".
    ("desktop_move", re.compile(r"^\s*[-*]?\s*move\s+(?:the\s+)?mouse\s+to\s+(?P<x>\d{1,5})\s*,\s*(?P<y>\d{1,5})\s*$", re.I)),
    ("desktop_dblclick", re.compile(r"^\s*[-*]?\s*double[\s-]?click\s+at\s+(?P<x>\d{1,5})\s*,\s*(?P<y>\d{1,5})\s*$", re.I)),
    ("desktop_click_at", re.compile(r"^\s*[-*]?\s*click\s+at\s+(?P<x>\d{1,5})\s*,\s*(?P<y>\d{1,5})\s*$", re.I)),
    ("desktop_press", re.compile(r"^\s*[-*]?\s*press\s+(?:the\s+)?key\s+(?P<k>[a-z0-9+ \-]+?)\s*$", re.I)),
    ("desktop_press_combo", re.compile(r"^\s*[-*]?\s*press\s+(?:(?:ctrl|alt|shift)\+)+[a-z0-9]{1,12}\s*$", re.I)),
    ("desktop_wait", re.compile(r"^\s*[-*]?\s*wait\s+(?P<s>\d+(?:\.\d+)?)\s*seconds?\s*$", re.I)),
    ("desktop_screenshot", re.compile(r"^\s*[-*]?\s*(?:take\s+)?(?:a\s+)?desktop\s+screenshot(?:\s+(?:named|called)\s+(?P<n>[\w \-]+))?\s*$", re.I)),
    ("desktop_verify_window", re.compile(r"^\s*[-*]?\s*verify\s+(?:that\s+)?(?:the\s+)?window\s+(?:is\s+)?(?:titled|named|called)?\s*[\"']?(?P<t>[^\"']+?)[\"']?\s*$", re.I)),
    ("create_folder", re.compile(r"^\s*[-*]?\s*(?:create|make)\s+(?:a\s+|new\s+)?folder\s+(?:at\s+|named\s+)?(?P<t>.+?)\s*$", re.I)),
    ("list_files", re.compile(r"^\s*[-*]?\s*list\s+(?:the\s+)?files\s+(?:in|under)\s+(?P<t>.+?)\s*$", re.I)),
    ("copy_file", re.compile(r"^\s*[-*]?\s*copy\s+(?P<s>.+?)\s+\bto\b\s+(?P<d>.+?)\s*$", re.I)),
    ("move_file", re.compile(r"^\s*[-*]?\s*move\s+(?P<s>.+?)\s+\bto\b\s+(?P<d>.+?)\s*$", re.I)),
    ("rename_file", re.compile(r"^\s*[-*]?\s*rename\s+(?P<s>.+?)\s+\bto\b\s+(?P<d>.+?)\s*$", re.I)),
    ("verify_file_exists", re.compile(r"^\s*[-*]?\s*verify\s+(?:that\s+)?(?:the\s+)?file\s+(?:exists|is present)\s*:?\s*(?P<t>.+?)\s*$", re.I)),
    # --- CSV actions (explicit, confidently interpretable forms only). -----
    # Placed before the generic copy/move patterns so that e.g.
    # "filter rows in data.csv ..." never falls into copy_file.
    ("csv_read", re.compile(r"^\s*[-*]?\s*read\s+(?:the\s+)?csv\s+(?:file\s+)?(?P<t>.+?)\s*$", re.I)),
    ("csv_filter", re.compile(r"^\s*[-*]?\s*filter\s+(?:the\s+)?rows\s+in\s+(?P<t>.+?)\s+where\s+(?P<field>\w+)\s*(?P<op>>=|<=|!=|=|>|<)\s*(?P<val>.+?)(?:\s+save\s+(?:the\s+)?(?:result\s+)?to\s+(?P<out>.+?))?\s*$", re.I)),
    ("csv_select", re.compile(r"^\s*[-*]?\s*select\s+columns?\s+(?P<cols>.+?)\s+from\s+(?P<t>.+?)(?:\s+save\s+(?:the\s+)?(?:result\s+)?to\s+(?P<out>.+?))?\s*$", re.I)),
    ("csv_summary", re.compile(r"^\s*[-*]?\s*(?:calculate|compute)\s+(?:the\s+)?(?P<agg>sum|average|count)\s+(?:of\s+(?P<field>\w+)\s+)?in\s+(?P<t>.+?)\s*$", re.I)),
    ("csv_count", re.compile(r"^\s*[-*]?\s*count\s+(?:the\s+)?rows\s+in\s+(?P<t>.+?)\s*$", re.I)),
    # csv_write requires BOTH a source and a destination CSV so the step can
    # be built with target=source, value=destination. A bare "write the csv
    # rows to X" (no source) still matches here and becomes a manual step.
    ("csv_write", re.compile(r"^\s*[-*]?\s*write\s+(?:the\s+)?csv\s+(?:(?:file|rows?)\s+(?:from\s+)?)?(?P<src>[^\s,;]+\.csv)?\s*(?:to\s+(?P<d>[^\s,;]+\.csv))?\s*$", re.I)),
    ("save_download", re.compile(r"^\s*[-*]?\s*save\s+(?:the\s+|it\s+|this\s+)?(?:report|file|document|download)s?\s+(?:to|in|into)\s+(?P<t>.+?)\s*$", re.I)),
    ("wait_download", re.compile(r"^\s*[-*]?\s*(?:wait\s+for\s+(?:the\s+)?)?download\s*(?:to\s+)?(?:complete|finish)?\s*$", re.I)),
    ("download_trigger", re.compile(r"^\s*[-*]?\s*(?:download|grab|retrieve)\b(?!\s+folder)", re.I)),
    ("screenshot", re.compile(r"^\s*[-*]?\s*(?:take\s+)?(?:a\s+)?screenshot\b", re.I)),
    ("verify_text", re.compile(r"^\s*[-*]?\s*verify\s+that\s+(?:the\s+)?(?:page|text|website)(?:\s+contains)?\s*(?:text\s+)?[\"']?(?P<v>[^\"']+)[\"']?\s*$", re.I)),
    ("verify_text_generic", re.compile(r"^\s*[-*]?\s*(?:check|ensure)\s+that\s+(?:the\s+)?page\s+contains\s+[\"']?(?P<v>[^\"']+)[\"']?\s*$", re.I)),
    ("verify_url", re.compile(r"^\s*[-*]?\s*verify\s+(?:that\s+)?(?:the\s+)?(?:current\s+)?(?:page\s+)?url\s*(?:contains|is|matches)?\s*[\"']?(?P<v>[^\s\"']+)[\"']?\s*$", re.I)),
    ("extract_text", re.compile(r"^\s*[-*]?\s*extract\s+(?:the\s+)?(?:text|value|content)?\s*(?:from\s+)?[\"']?(?P<t>[^\"']+?)[\"']?\s*$", re.I)),
    ("open_url", re.compile(r"^\s*[-*]?\s*(?:open|go\s+to|navigate\s+to|visit)\b\s*(?:the\s+)?(?:website|site|page|url)?\s*[:\-]?\s*(?P<u>https?://\S+|.+?)\s*$", re.I)),
    ("uncheck", re.compile(r"^\s*[-*]?\s*(?:uncheck|deselect)\s+(?P<t>.+?)\s*$", re.I)),
    ("check", re.compile(r"^\s*[-*]?\s*check\s+(?:the\s+|the\s+)?(?P<t>.+?)\s*$", re.I)),
    ("select_option", re.compile(r"^\s*[-*]?\s*select\s+(?:the\s+)?[\"']?(?P<v>[^\"']+?)[\"']?\s+(?:from|in)\s+(?:the\s+)?(?P<t>.+?)\s*$", re.I)),
    ("fill", re.compile(r"^\s*[-*]?\s*(?:fill|type|enter)\s+(?:the\s+)?(?P<f>[^\"']+?)(?:\s+field)?\s+(?:with|:)\s*[\"']?(?P<v>.+?)[\"']?\s*$", re.I)),
    ("fill_into", re.compile(r"^\s*[-*]?\s*enter\s+[\"'](?P<v>[^\"]+)[\"']\s+into\s+(?:the\s+)?(?P<f>.+?)\s*$", re.I)),
    ("click", re.compile(r"^\s*[-*]?\s*(?:click|press|tap|hit)\s+(?:on\s+)?(?P<t>.+?)\s*$", re.I)),
    ("wait_element", re.compile(r"^\s*[-*]?\s*wait\s+for\s+(?:the\s+)?(?P<t>.+?)\s*$", re.I)),
]

# Lines that are documentation scaffolding, not instructions.
_SKIP_RE = re.compile(
    r"^\s*(?:#+\s*)?(?:task\s*(?:name|title|description)|title|notes?|overview|"
    r"background|purpose|prerequisites?|summary|instructions?|expected\s+outcomes?|"
    r"success\s+criteria|what\s+to\s+do|steps?)\b\s*[:\-]?\s*$",
    re.I,
)

# Which patterns mark a created step (others only adjust workflow fields).
_STEP_KINDS = {
    "create_folder", "list_files", "copy_file", "move_file", "rename_file",
    "verify_file_exists", "save_download", "wait_download", "download_trigger",
    "csv_read", "csv_filter", "csv_select", "csv_summary", "csv_count",
    "csv_write",
    "screenshot", "verify_text", "verify_text_generic", "verify_url",
    "extract_text", "open_url", "uncheck", "check", "select_option", "fill",
    "fill_into", "click", "wait_element",
    "desktop_move", "desktop_dblclick", "desktop_click_at", "desktop_press",
    "desktop_press_combo", "desktop_wait", "desktop_screenshot",
    "desktop_verify_window",
}

# Role inference for click targets: keyword -> locator role.
_ROLE_KEYWORDS = (
    ("button", "button"),
    ("link", "link"),
    ("tab", "tab"),
    ("checkbox", "checkbox"),
    ("radio", "radio"),
    ("dropdown", "combobox"),
    ("menu item", "menuitem"),
    ("heading", "heading"),
)

# Words that make a click target ambiguous -> manual configuration.
_VAGUE_CLICK = re.compile(
    r"^\s*(?:it|them|that|this|the\s+(?:above|following|same)|button|link|element|item)\s*$",
    re.I,
)


def _quoted(text: str) -> Optional[str]:
    """Return the first quoted segment in *text*, if any."""
    match = re.search(r"[\"']([^\"']+)[\"']", text)
    return match.group(1) if match else None


def _strip_leading_article(text: str) -> str:
    """Remove a leading article from a target phrase."""
    return re.sub(r"^(?:a|an|the)\s+", "", text.strip(), flags=re.I)


def _looks_like_selector(text: str) -> bool:
    """True when the text already uses locator or CSS selector syntax."""
    text = text.strip()
    if re.match(r"^(role|text|label|placeholder|testid|css|name)=", text):
        return True
    return bool(text) and text[0] in "#.[" and " " not in text


def _resolve_click_target(raw: str) -> Tuple[str, bool]:
    """Turn a click phrase into a locator.

    Returns (locator, ambiguous). Ambiguous phrases become manual steps
    instead of guessed selectors.
    """
    raw = raw.strip().rstrip(".!")
    if not raw:
        return "", True
    if _looks_like_selector(raw):
        return raw, False
    quoted = _quoted(raw)
    if quoted:
        remainder = _strip_leading_article(raw.replace(quoted, "", 1)).strip(" .,:")
        lowered = remainder.lower()
        for keyword, role in _ROLE_KEYWORDS:
            if keyword in lowered:
                return f'role={role}[name="{quoted}"]', False
        if lowered and lowered not in ("", "on"):
            return f'text="{quoted}"', False
        return f'text="{quoted}"', False
    # Unquoted, e.g. `Click the Save button`
    lowered = raw.lower()
    for keyword, role in _ROLE_KEYWORDS:
        if lowered.endswith(keyword) or f" {keyword}" in lowered:
            name = re.sub(rf"\b(?:the\s+|a\s+|an\s+)?(?:{re.escape(keyword)})\b\.?$", "", raw, flags=re.I)
            name = _strip_leading_article(name).strip(" .,:")
            if name:
                return f'role={role}[name="{name}"]', False
            return f"role={role}", False
    if _VAGUE_CLICK.match(raw):
        return "", True
    if len(raw.split()) > 6:
        return "", True
    return f'text="{_strip_leading_article(raw)}"', False


def _field_selector(raw: str) -> str:
    """Turn a field phrase into a label/placeholder/css locator."""
    raw = raw.strip().rstrip(".!")
    if _looks_like_selector(raw):
        return raw
    quoted = _quoted(raw)
    if quoted:
        lowered = raw.lower()
        if "placeholder" in lowered:
            return f'placeholder="{quoted}"'
        if "name=" in lowered or "id=" in lowered:
            return f'css={quoted}'
        return f'label="{quoted}"'
    name = _strip_leading_article(raw).strip(" .,:")
    name = re.sub(r"^(?:field|input|box|textbox)\s+(?:called|named)\s+", "", name, flags=re.I)
    name = re.sub(r"\s+(?:field|input|box|textbox|text box)$", "", name, flags=re.I)
    return f'label="{name}"' if name else ""


def _is_sensitive(description: str) -> bool:
    """Flag steps that deserve explicit approval (payments, sending, ...)."""
    lowered = description.lower()
    return any(re.search(rf"\b{re.escape(word)}\b", lowered) for word in SENSITIVE_KEYWORDS)


def _manual_step(description: str, reason: str) -> Step:
    """Build a step that requires manual configuration."""
    return Step(
        step_id=new_id("step_"),
        action="",
        description=f"{description}  [{reason}]",
        requires_manual=True,
    )



def _build_step(
    kind: str, match: re.Match, line_text: str, default_timeout: int
) -> Tuple[Optional[Step], Optional[Tuple[str, str]]]:
    """Build a Step from a matched instruction line.

    Returns (step, workflow_field_update) where exactly one of the two is
    set; ``step`` is None when the line only sets a workflow-level field.
    """
    groups = match.groupdict()
    desc = line_text.strip()

    if kind == "expected_outcome":
        return None, ("expected_outcome", (groups.get("v") or "").strip())

    # --- Desktop actions (explicit coordinate / key forms only) ----------
    if kind in ("desktop_move", "desktop_dblclick", "desktop_click_at"):
        action = {
            "desktop_move": "desktop_move",
            "desktop_dblclick": "desktop_double_click",
            "desktop_click_at": "desktop_click",
        }[kind]
        step = Step(
            step_id=new_id("step_"),
            action=action,
            target=f"{groups.get('x')},{groups.get('y')}",
            description=desc,
            timeout=15,
            retry_count=0,  # pointer actions are never retried
        )
        step.sensitive = _is_sensitive(desc)
        if classify_step_risk(step):
            step.sensitive = True
        errors = validate_desktop_step(step)
        if errors:
            return _manual_step(desc, errors[0]), None
        return step, None

    if kind in ("desktop_press", "desktop_press_combo"):
        key = (groups.get("k") or desc.split("press", 1)[-1]).strip()
        key = key.removeprefix("key ").strip()
        step = Step(
            step_id=new_id("step_"),
            action="desktop_press",
            value=key,
            description=desc,
            timeout=10,
            retry_count=0,
        )
        step.sensitive = _is_sensitive(desc)
        if classify_step_risk(step):
            step.sensitive = True
        errors = validate_desktop_step(step)
        if errors:
            return _manual_step(desc, errors[0]), None
        return step, None

    if kind == "desktop_wait":
        step = Step(
            step_id=new_id("step_"),
            action="desktop_wait",
            value=str(groups.get("s") or ""),
            description=desc,
            timeout=15,
            retry_count=0,
        )
        errors = validate_desktop_step(step)
        if errors:
            return _manual_step(desc, errors[0]), None
        return step, None

    if kind == "desktop_screenshot":
        step = Step(
            step_id=new_id("step_"),
            action="desktop_screenshot",
            target=(groups.get("n") or "").strip(),
            description=desc,
            timeout=15,
            retry_count=0,
        )
        errors = validate_desktop_step(step)
        if errors:
            return _manual_step(desc, errors[0]), None
        return step, None

    if kind == "desktop_verify_window":
        fragment = (groups.get("t") or "").strip()
        if not fragment:
            return _manual_step(desc, "specify the window title to verify"), None
        step = Step(
            step_id=new_id("step_"),
            action="desktop_verify_window",
            target=fragment,
            description=desc,
            timeout=15,
            retry_count=0,
        )
        step.sensitive = _is_sensitive(desc)
        return step, None


    if kind == "save_download":
        # Applied to the previous download step by the caller.
        return Step(
            step_id=new_id("step_"),
            action="",
            description=desc,
            value=sanitize_path_string(groups.get("t") or ""),
            requires_manual=True,
        ), None

    if kind == "wait_download":
        return Step(
            step_id=new_id("step_"),
            action="wait_for_download",
            description=desc,
            timeout=max(default_timeout, 60),
            retry_count=0,
            expected_result="Download completed and saved",
        ), None

    if kind == "download_trigger":
        return _manual_step(desc, "specify which button or link triggers the download"), None

    if kind == "screenshot":
        name = _quoted(desc) or ""
        return Step(
            step_id=new_id("step_"),
            action="take_screenshot",
            target=name,
            description=desc,
            retry_count=0,
        ), None

    if kind in ("verify_text", "verify_text_generic"):
        return Step(
            step_id=new_id("step_"),
            action="verify_text",
            value=(groups.get("v") or "").strip(),
            description=desc,
        ), None

    if kind == "verify_url":
        return Step(
            step_id=new_id("step_"),
            action="verify_url",
            value=(groups.get("v") or "").strip(),
            description=desc,
        ), None

    if kind == "extract_text":
        target = sanitize_path_string(groups.get("t") or "")
        return Step(
            step_id=new_id("step_"),
            action="extract_text",
            target=target if _looks_like_selector(target) else f'text="{target}"',
            description=desc,
        ), None

    if kind == "open_url":
        candidate = (groups.get("u") or "").strip().strip("\"'")
        if _URL_RE.search(candidate):
            url = _URL_RE.search(candidate).group(0)
            ok, _ = validate_url(url)
            if ok:
                return Step(
                    step_id=new_id("step_"),
                    action="open_url",
                    url=url,
                    description=desc,
                ), None
            return _manual_step(desc, f"invalid URL: {url}"), None
        # A non-URL target for open/go to: needs clarification.
        return _manual_step(desc, "no valid http(s) URL found - add the full URL"), None

    if kind == "wait_element":
        target = _field_selector(groups.get("t") or "")
        if not target:
            return _manual_step(desc, "specify the element to wait for"), None
        return Step(
            step_id=new_id("step_"),
            action="wait_for_element",
            target=target,
            description=desc,
            timeout=max(default_timeout, 30),
        ), None

    if kind in ("fill", "fill_into"):
        field_raw = groups.get("f") or ""
        value = (groups.get("v") or "").strip()
        target = _field_selector(field_raw)
        if not target or not value:
            return _manual_step(desc, "specify the field and the value to enter"), None
        step = Step(
            step_id=new_id("step_"),
            action="fill",
            target=target,
            value=value,
            description=desc,
        )
        if re.search(r"password|passwd|secret|token", field_raw, re.I):
            step.requires_manual = True
            step.description = f"{desc}  [password-like field: configure explicitly, value is never logged]"
        return step, None

    if kind == "select_option":
        target = _field_selector(groups.get("t") or "")
        value = (groups.get("v") or "").strip().strip("\"'")
        if not target or not value:
            return _manual_step(desc, "specify the option and the field"), None
        if target.lower().endswith(".csv"):
            # A .csv target is a data file, not a dropdown field - the
            # generic select pattern misfires on CSV-ambiguous lines.
            return _manual_step(
                desc, "specify the dropdown field (a .csv path is not a field)"), None
        return Step(
            step_id=new_id("step_"),
            action="select_option",
            target=target,
            value=value,
            description=desc,
        ), None

    if kind in ("check", "uncheck"):
        target = _field_selector(groups.get("t") or "")
        if not target:
            return _manual_step(desc, "specify which checkbox to toggle"), None
        return Step(
            step_id=new_id("step_"),
            action=kind,
            target=target,
            description=desc,
        ), None


    if kind == "click":
        target, ambiguous = _resolve_click_target(groups.get("t") or "")
        if ambiguous or not target:
            return _manual_step(desc, "specify exactly what to click (role + name or selector)"), None
        step = Step(
            step_id=new_id("step_"),
            action="click",
            target=target,
            description=desc,
        )
        step.sensitive = _is_sensitive(desc)
        return step, None

    if kind == "create_folder":
        path = sanitize_path_string(groups.get("t") or "")
        return Step(
            step_id=new_id("step_"),
            action="create_folder",
            target=path,
            description=desc,
        ), None

    if kind == "list_files":
        path = sanitize_path_string(groups.get("t") or "")
        return Step(
            step_id=new_id("step_"),
            action="list_files",
            target=path,
            description=desc,
        ), None

    if kind in ("copy_file", "move_file", "rename_file"):
        src = sanitize_path_string(groups.get("s") or "")
        dst = sanitize_path_string(groups.get("d") or "")
        action = {"copy_file": "copy", "move_file": "move", "rename_file": "rename"}[kind]
        if not src or not dst:
            return _manual_step(desc, f"specify the file to {action} and its destination"), None
        return Step(
            step_id=new_id("step_"),
            action=kind,
            target=src,
            value=dst,
            description=desc,
        ), None

    if kind == "csv_read":
        path = sanitize_path_string(groups.get("t") or "")
        if not path or not path.lower().endswith(".csv"):
            return _manual_step(
                desc, "specify the CSV file to read (a .csv path)"), None
        return Step(
            step_id=new_id("step_"),
            action="read_csv",
            target=path,
            description=desc,
        ), None

    if kind == "csv_filter":
        path = sanitize_path_string(groups.get("t") or "")
        field = (groups.get("field") or "").strip()
        op = (groups.get("op") or "").strip()
        raw_val = (groups.get("val") or "").strip().strip("\"'")
        out = sanitize_path_string(groups.get("out") or "")
        op_name = {"=": "eq", "!=": "ne", ">": "gt", "<": "lt",
                   ">=": "ge", "<=": "le"}.get(op)
        if not path or not path.lower().endswith(".csv"):
            return _manual_step(
                desc, "specify the CSV file to filter (a .csv path)"), None
        if not field or not re.fullmatch(r"\w+", field):
            return _manual_step(
                desc, "specify the column to filter on"), None
        if op_name is None or not raw_val:
            return _manual_step(
                desc, "specify the filter comparison and value"), None
        # Quote the value exactly as the CSV engine expects.
        value = f'{op_name}({field}, "{raw_val}")'
        return Step(
            step_id=new_id("step_"),
            action="filter_rows",
            target=path,
            value=value,
            url=out,
            description=desc,
        ), None

    if kind == "csv_select":
        path = sanitize_path_string(groups.get("t") or "")
        raw_cols = (groups.get("cols") or "").strip().strip("\"'")
        out = sanitize_path_string(groups.get("out") or "")
        cols = [c.strip() for c in raw_cols.split(",") if c.strip()]
        if not path or not path.lower().endswith(".csv"):
            return _manual_step(
                desc, "specify the CSV file to select columns from"), None
        if not cols or not all(re.fullmatch(r"\w+", c) for c in cols):
            return _manual_step(
                desc, "specify the columns to select"), None
        return Step(
            step_id=new_id("step_"),
            action="select_columns",
            target=path,
            value=f"select_columns({', '.join(cols)})",
            url=out,
            description=desc,
        ), None

    if kind == "csv_summary":
        path = sanitize_path_string(groups.get("t") or "")
        agg = (groups.get("agg") or "").strip().lower()
        field = (groups.get("field") or "").strip()
        if not path or not path.lower().endswith(".csv"):
            return _manual_step(
                desc, "specify the CSV file to summarize"), None
        if agg == "count" and not field:
            value = "count"
        elif agg in ("sum", "average") and field and re.fullmatch(r"\w+", field):
            value = f"{'avg' if agg == 'average' else 'sum'}({field})"
        elif agg == "count" and field and re.fullmatch(r"\w+", field):
            value = f"count({field})"
        else:
            return _manual_step(
                desc, "specify the summary, e.g. sum of Price in data.csv"), None
        return Step(
            step_id=new_id("step_"),
            action="calculate_summary",
            target=path,
            value=value,
            description=desc,
        ), None

    if kind == "csv_count":
        path = sanitize_path_string(groups.get("t") or "")
        if not path or not path.lower().endswith(".csv"):
            return _manual_step(
                desc, "specify the CSV file to count rows in"), None
        return Step(
            step_id=new_id("step_"),
            action="calculate_summary",
            target=path,
            value="count",
            description=desc,
        ), None

    if kind == "csv_write":
        src = sanitize_path_string(groups.get("src") or "")
        dest = sanitize_path_string(groups.get("d") or "")
        if not src or not src.lower().endswith(".csv"):
            return _manual_step(
                desc, "specify the source CSV file, e.g. 'write the CSV file "
                      "data.csv to output.csv'"), None
        if not dest or not dest.lower().endswith(".csv"):
            return _manual_step(
                desc, "specify the destination CSV path, e.g. 'write the CSV "
                      "file data.csv to output.csv'"), None
        if src == dest:
            return _manual_step(
                desc, "the source and destination CSV paths are identical - "
                      "choose a different output file so the input is never "
                      "overwritten"), None
        return Step(
            step_id=new_id("step_"),
            action="write_csv",
            target=src,
            value=dest,
            description=desc,
        ), None

    if kind == "verify_file_exists":
        path = sanitize_path_string(groups.get("t") or "")
        return Step(
            step_id=new_id("step_"),
            action="verify_file_exists",
            target=path,
            description=desc,
            expected_result="File exists",
        ), None

    return None, None



def _parse_yaml_steps(content: str, workflow: Workflow) -> ParseResult:
    """Parse a YAML document that already contains structured steps."""
    issues: List[ParseIssue] = []
    instructions: List[Dict[str, Any]] = []
    try:
        data = yaml.safe_load(content) or {}
    except yaml.YAMLError as exc:
        issues.append(ParseIssue(0, "", "error", f"Invalid YAML: {exc}"))
        return ParseResult(workflow=workflow, issues=issues, instructions=instructions)
    if not isinstance(data, dict):
        issues.append(ParseIssue(0, "", "error", "YAML root must be a mapping with a 'steps' list."))
        return ParseResult(workflow=workflow, issues=issues, instructions=instructions)

    if data.get("expected_outcome"):
        workflow.expected_outcome = str(data["expected_outcome"])
    if data.get("timeout"):
        workflow.timeout = int(data["timeout"])

    raw_steps = data.get("steps") or []
    if not raw_steps:
        issues.append(ParseIssue(0, "", "error", "YAML document contains no steps."))
    for index, raw in enumerate(raw_steps, start=1):
        if not isinstance(raw, dict):
            issues.append(ParseIssue(index, str(raw), "error", "Each step must be a mapping."))
            continue
        raw = dict(raw)
        raw.setdefault("step_id", new_id("step_"))
        raw.setdefault("description", str(raw.get("description") or f"Step {index}"))
        step = Step.from_dict(raw)
        workflow.steps.append(step)
        instructions.append(
            {"line": index, "text": step.description, "action": step.action or "manual"}
        )
    return ParseResult(workflow=workflow, issues=issues, instructions=instructions)


def parse_documentation(
    name: str,
    description: str,
    content: str,
    filename: str = "",
    default_timeout: int = 30,
) -> ParseResult:
    """Parse task documentation into a structured workflow.

    Supports plain text / Markdown line instructions and YAML documents that
    already define ``steps``. Ambiguous lines are flagged for manual
    configuration rather than guessed.
    """
    workflow = Workflow(
        workflow_id=new_id("wf_"),
        name=(name or "").strip() or "Untitled automation",
        description=(description or "").strip(),
        timeout=max(default_timeout, 600),
    )
    content = content or ""
    stripped = content.strip()
    is_yaml = filename.lower().endswith((".yaml", ".yml")) or (
        "steps:" in stripped[:2000]
        and stripped.startswith(("steps:", "#", "workflow_id", "name", "description", "timeout", "expected"))
    )
    if stripped and is_yaml:
        result = _parse_yaml_steps(stripped, workflow)
        if result.issues and result.issues[0].severity == "error" and "steps:" not in stripped:
            result = _parse_text(content, workflow, default_timeout)
        return _protect_risky_steps(result)
    return _protect_risky_steps(_parse_text(content, workflow, default_timeout))


def _protect_risky_steps(result: ParseResult) -> ParseResult:
    """Mark classified parser output for the runner's approval gate."""
    for step in result.workflow.steps:
        if classify_step_risk(step):
            step.sensitive = True
    return result


def _parse_text(content: str, workflow: Workflow, default_timeout: int) -> ParseResult:
    """Parse free-form text / Markdown instruction lines."""
    issues: List[ParseIssue] = []
    instructions: List[Dict[str, Any]] = []
    pending_download: Optional[Step] = None  # wait_for_download awaiting a folder

    for line_number, line in enumerate(content.splitlines(), start=1):
        text = line.strip()
        if not text:
            continue
        cleaned = re.sub(r"^\s*(?:#+\s*|>\s*)", "", text)
        cleaned = re.sub(r"^\s*(?:[-*+]|\d+[.)])\s+", "", cleaned).strip()
        cleaned = re.sub(r"^\s*\d+[.)]\s+", "", cleaned).strip()  # nested numbers
        if not cleaned:
            continue
        # A level-1 Markdown heading (# ...) is the document title, not an
        # instruction; skip it before patterns are matched.
        if re.match(r"^#\s+\S", text):
            continue
        if _SKIP_RE.match(cleaned) or re.match(r"^(?:#+)?\s*step\s*\d+[\.\):\-]*\s*$", cleaned, re.I):
            continue

        matched = False
        for kind, pattern in _PATTERNS:
            match = pattern.match(cleaned)
            if not match:
                continue
            matched = True
            step, update = _build_step(kind, match, cleaned, default_timeout)
            if update:
                setattr(workflow, update[0], update[1])
                instructions.append({"line": line_number, "text": cleaned, "action": update[0]})
                break
            if step is None:
                instructions.append({"line": line_number, "text": cleaned, "action": kind})
                break

            if kind == "save_download":
                if pending_download is not None:
                    pending_download.value = step.value
                    pending_download.description = (
                        f"{pending_download.description} -> save to {step.value}"
                    )
                    pending_download = None
                    instructions.append(
                        {"line": line_number, "text": cleaned, "action": "save_download"}
                    )
                else:
                    issues.append(
                        ParseIssue(
                            line_number,
                            cleaned,
                            "error",
                            "'save to folder' without a preceding 'wait for download' step - manual configuration required.",
                        )
                    )
                    workflow.steps.append(step)
                    instructions.append({"line": line_number, "text": cleaned, "action": "manual"})
                break

            if step.requires_manual:
                reason = step.description.split("[")[-1].rstrip("]")
                issues.append(ParseIssue(line_number, cleaned, "error", reason))
            elif step.action == "open_url":
                ok, reason = validate_url(step.url)
                if not ok:
                    step.requires_manual = True
                    issues.append(ParseIssue(line_number, cleaned, "error", reason))
            if step.action == "wait_for_download":
                pending_download = step
            workflow.steps.append(step)
            instructions.append(
                {"line": line_number, "text": cleaned, "action": step.action or "manual"}
            )
            break

        if not matched:
            url_match = _URL_RE.search(cleaned)
            if url_match and re.match(r"^\s*(?:open|go|navigate|visit)", cleaned, re.I):
                url = url_match.group(0)
                ok, reason = validate_url(url)
                step = Step(
                    step_id=new_id("step_"),
                    action="open_url" if ok else "",
                    url=url if ok else "",
                    description=cleaned,
                    requires_manual=not ok,
                )
                if not ok:
                    issues.append(ParseIssue(line_number, cleaned, "error", reason))
                workflow.steps.append(step)
                instructions.append(
                    {"line": line_number, "text": cleaned, "action": step.action or "manual"}
                )
            else:
                issues.append(
                    ParseIssue(
                        line_number,
                        cleaned,
                        "warning",
                        "Line not recognized as a supported instruction - ignored.",
                    )
                )
                instructions.append({"line": line_number, "text": cleaned, "action": "unrecognized"})

    if pending_download is not None and pending_download.value == "":
        issues.append(
            ParseIssue(
                0,
                pending_download.description,
                "info",
                "No target folder given for the download - the configured default download directory will be used.",
            )
        )
    if not workflow.steps:
        issues.append(
            ParseIssue(0, "", "error", "No supported instructions were found in the documentation.")
        )
    return ParseResult(workflow=workflow, issues=issues, instructions=instructions)
