"""Deterministic natural-language -> workflow interpretation (Phase B).

The interpreter never generates code. It normalizes plain-English clauses
into the canonical instruction lines the existing documentation parser
already understands, then reuses :func:`automation.parser.parse_documentation`
for step construction, issue tracking and validation. Clauses that cannot
be interpreted confidently become manual-review steps with a clear reason -
nothing is invented (no guessed selectors, no credentials, no business
rules).

Safety: authentication/sign-in/payments language is never mapped to steps;
it is reported as a clarification so the user performs it manually. The
workflow schema, validator and approval gates are unchanged.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import List, Optional, Tuple
from urllib.parse import urljoin, urlparse

from .models import ParseIssue, ParseResult, Step, Workflow, new_id
from .ollama_client import propose_workflow_lines as _propose_workflow_lines
from .parser import parse_documentation
from .validator import sanitize_path_string, validate_url, validate_workflow

# Clauses that must never become automated steps.
_BLOCKED_INTENTS = re.compile(
    r"\b(sign|log)\s*in\b|\blogin\b|\bauthenticate\b|\bpassword\b|\bcaptcha\b"
    r"|\bmfa\b|\b2fa\b|\btwo[- ]factor\b|\bpay\b|\bpayment\b|\bpurchase\b"
    r"|\bbuy\b|\bcheckout\b|\btransfer\b|\bsend\b|\bpublish\b|\bpost\b"
    r"|\bdelete\b|\bremove\b",
    re.I,
)

_ACTION_START = re.compile(
    r"^\s*(open|go to|navigate|visit|load|click|press|tap|fill|enter|type|set"
    r"|select|choose|pick|check|tick|uncheck|untick|download|save|verify"
    r"|ensure|make sure|check that|wait|take|capture|create|make|copy|move"
    r"|rename|list|log in|sign in)\b",
    re.I,
)

_URL_RE = re.compile(r"https?://[^\s\)\"'\]>]+", re.I)
_FOLDER_RE = re.compile(
    r"\b(?:in|to|into|under)\s+(?:my\s+|the\s+)?(?P<name>[\w .\-]+)"
    r"\s+(?:folder|directory)\b",
    re.I,
)
_PATH_RE = re.compile(r"(?P<p>(?:[A-Za-z]:\\|\.?/)[\w .\-\\/]*)")

# Desktop intents: explicit forms the documentation parser can build a
# validated desktop step from (coordinates or an allowlisted key press).
_DESKTOP_CONFIDENT = re.compile(
    r"^(?:move\s+(?:the\s+)?mouse\s+to\s+\d{1,5}\s*,\s*\d{1,5}"
    r"|click\s+at\s+\d{1,5}\s*,\s*\d{1,5}"
    r"|double[\s-]?click\s+at\s+\d{1,5}\s*,\s*\d{1,5}"
    r"|press\s+(?:the\s+)?key\s+[a-z0-9+]+"
    r"|press\s+(?:(?:ctrl|alt|shift)\+)+[a-z0-9]{1,12}"
    r"|wait\s+\d+(?:\.\d+)?\s*seconds?"
    r"|take\s+(?:a\s+)?desktop\s+screenshot"
    r"|verify\s+(?:that\s+)?(?:the\s+)?window\b.*)$",
    re.I,
)

# Anything else mentioning the mouse, screen coordinates, desktop apps or
# keyboard shortcuts is ambiguous and must require manual configuration.
_DESKTOP_INTENT = re.compile(
    r"\b(?:mouse|pointer|double[\s-]?click|right[\s-]?click|hotkey"
    r"|keyboard|key\s+combo|screen\s+coordinates?|taskbar|system\s+tray"
    r"|desktop\s+app|notepad|calc(?:ulator)?)\b",
    re.I,
)


@dataclass
class NLResult:
    """Outcome of interpreting a natural-language task description."""

    parse_result: ParseResult
    understood: List[str] = field(default_factory=list)
    clarifications: List[str] = field(default_factory=list)
    urls: List[str] = field(default_factory=list)
    folders: List[str] = field(default_factory=list)
    source_mode: str = "deterministic"  # or "ollama"

    @property
    def workflow(self) -> Workflow:
        """The generated workflow (for the shared editor flow)."""
        return self.parse_result.workflow


def _split_clauses(text: str) -> List[Tuple[int, str]]:
    """Split *text* into clauses, respecting quotes.

    Returns (line_number, clause) pairs. Splits on newlines, semicolons,
    periods followed by a space, commas and " and "/" then " outside quotes.
    """
    clauses: List[Tuple[int, str]] = []
    for line_no, raw_line in enumerate(text.splitlines(), start=1):
        buf, quote, start = "", "", 0
        line = raw_line.strip()
        if not line:
            continue
        for i, ch in enumerate(line):
            if ch in "\"'":
                quote = "" if quote == ch else (ch if not quote else quote)
            boundary = False
            if not quote:
                # A comma between two numbers is part of an "x, y"
                # coordinate pair, not a clause separator.
                coord_comma = (
                    ch == "," and i > 0 and line[i - 1].isdigit()
                    and line[i + 1:i + 6].lstrip()[:1].isdigit()
                )
                # A comma inside a "select columns A, B from ..." column
                # list is part of the list, not a clause separator.
                select_comma = (
                    ch == ","
                    and re.search(r"(?i)\bselect\s+(?:the\s+)?columns?\b",
                                  line[:i])
                    and re.search(r"(?i)\bfrom\b", line[i:])
                )
                boundary = (
                    ch == ";"
                    or (ch == "," and not coord_comma and not select_comma)
                    or (ch == "." and (i + 1 >= len(line) or line[i + 1] == " "))
                )
                if not boundary and ch == " ":
                    rest = line[i + 1:i + 5].lower()
                    if line[max(0, i - 4):i].lower().endswith((" and", "then")) or \
                       rest.startswith(("and ", "then ")):
                        boundary = True
            if boundary:
                piece = buf.strip()
                if piece:
                    clauses.append((line_no, piece))
                buf = ""
            else:
                buf += ch
        piece = buf.strip()
        if piece:
            clauses.append((line_no, piece))
    return [(n, c) for n, c in clauses
            if c and c.lower() not in ("and", "then", "&", "or")
            and not c.lower().startswith(("and ", "then ", "or "))]


def extract_context(text: str, url: str = "", folder: str = "",
                    expected: str = "") -> Tuple[List[str], List[str], str]:
    """Extract (urls, folders, expected) from user fields + free text."""
    urls: List[str] = []
    if url.strip():
        urls.extend(_URL_RE.findall(url))
    urls.extend(_URL_RE.findall(text))
    seen, unique = set(), []
    for u in urls:
        u = u.rstrip(".,;:!?")  # free-text punctuation is not part of the URL
        if u and u not in seen:
            seen.add(u)
            unique.append(u)

    folders: List[str] = []
    if folder.strip():
        folders.append(sanitize_path_string(folder))
    for match in _FOLDER_RE.finditer(text):
        name = sanitize_path_string(match.group("name"))
        if name and name.lower() not in ("folder", "directory") and name not in folders:
            folders.append(name)
    return unique, folders, expected.strip()


# ---------------------------------------------------------------------------

_CSV_OPS = (
    ("greater than or equal to", "ge"), ("at least", "ge"),
    ("less than or equal to", "le"), ("at most", "le"),
    ("not equal to", "ne"), ("is not", "ne"), ("isnt", "ne"),
    ("does not equal", "ne"), ("different from", "ne"),
    ("greater than", "gt"), ("more than", "gt"), ("over", "gt"),
    ("less than", "lt"), ("under", "lt"), ("below", "lt"),
    ("equal to", "eq"), ("equals", "eq"), ("is", "eq"),
)


def _csv_intent(clause: str, low: str):
    """Return canonical CSV instruction line, or None if ambiguous."""
    from .validator import sanitize_path_string as _san
    m = re.search(r"([^\s,;]+\.csv)", clause, re.I)
    path = _san(m.group(1).strip()) if m else ""
    out = ""
    om = re.search(r"\bsave\s+(?:the\s+)?(?:result\s+)?to\s+([^\s,;]+\.csv)",
                   clause, re.I)
    if om:
        out = _san(om.group(1).strip())
    suffix = f" save to {out}" if out else ""
    fm = re.match(
        r"^\s*(?:filter|keep|show|find|get|select)\s+(?:the\s+)?rows?\s+"
        r"(?:in|from|of)\s+([^\s,;]+\.csv)\s+where\s+"
        r"(\w+)\s*(>=|<=|!=|=|>|<|greater than or equal to|less than or "
        r"equal to|not equal to|greater than|less than|equal to|equals|at "
        r"least|at most|more than|is not|isnt|is|over|under|below|does not "
        r"equal|different from)\s*(.+?)(?:\s+save\s+(?:the\s+)?(?:result\s+)?"
        r"to\s+[^\s,;]+\.csv)?\s*$",
        clause, re.I)
    if fm:
        fpath = _san(fm.group(1).strip())
        field = fm.group(2).strip()
        op_raw = fm.group(3).strip().lower()
        raw_val = fm.group(4).strip().strip("\"'")
        op_name = {">=": "ge", "<=": "le", "!=": "ne", "=": "eq",
                   ">": "gt", "<": "lt"}.get(op_raw)
        if op_name is None:
            for phrase, name in _CSV_OPS:
                if op_raw == phrase:
                    op_name = name
                    break
        if (fpath and fpath.lower().endswith(".csv")
                and re.fullmatch(r"\w+", field or "")
                and op_name and raw_val):
            # Emit the canonical symbol form the parser understands.
            sym = {"eq": "=", "ne": "!=", "gt": ">", "lt": "<",
                   "ge": ">=", "le": "<="}[op_name]
            return (f"Filter rows in {fpath} where {field} "
                    f"{sym} {raw_val}{suffix}")
        return None
    sm = re.match(
        r"^\s*select\s+(?:the\s+)?columns?\s+(.+?)\s+from\s+"
        r"([^\s,;]+\.csv)(?:\s+save\s+(?:the\s+)?(?:result\s+)?to\s+"
        r"([^\s,;]+\.csv))?\s*$",
        clause, re.I)
    if sm:
        cols = [c.strip() for c in sm.group(1).split(",") if c.strip()]
        p2 = _san(sm.group(2).strip())
        sout = _san((sm.group(3) or "").strip()) if sm.group(3) else ""
        ssuffix = f" save to {sout}" if sout else ""
        if (p2 and p2.lower().endswith(".csv") and cols
                and all(re.fullmatch(r"\w+", c) for c in cols)):
            return (f"Select columns {', '.join(cols)} from {p2}{ssuffix}")
        return None
    cm = re.match(
        r"^\s*(?:count|number)\s+(?:the\s+)?rows?\s+in\s+"
        r"([^\s,;]+\.csv)\s*$",
        clause, re.I)
    if cm:
        p5 = _san(cm.group(1).strip())
        if p5 and p5.lower().endswith(".csv"):
            return f"Count rows in {p5}"
        return None
    am = re.match(
        r"^\s*(?:calculate|compute|find|get|show|what(?:'s| is))\s+"
        r"(?:the\s+)?(sum|total|average|avg|mean|count|number)(?:\s+of)?"
        r"\s*(?:(?!rows?\b)(\w+))?\s*(?:rows?\s+)?in\s+([^\s,;]+\.csv)\s*$",
        clause, re.I)
    if am:
        word = am.group(1).strip().lower()
        field = (am.group(2) or "").strip()
        p3 = _san(am.group(3).strip())
        agg = {"sum": "sum", "total": "sum", "average": "avg",
               "avg": "avg", "mean": "avg"}.get(word)
        if word in ("count", "number") and not field:
            return f"Count rows in {p3}"
        if agg and field and re.fullmatch(r"\w+", field):
            noun = "average" if agg == "avg" else "sum"
            return f"Calculate the {noun} of {field} in {p3}"
        if word in ("count", "number") and field \
                and re.fullmatch(r"\w+", field):
            return f"Calculate the count of {field} in {p3}"
        return None
    wm = re.match(
        r"^\s*(?:write|export)\s+(?:the\s+)?(?:csv\s+)?(?:file\s+|rows?\s+from\s+)?"
        r"([^\s,;]+\.csv)\s+to\s+([^\s,;]+\.csv)\s*$",
        clause, re.I)
    if wm:
        wsrc = _san(wm.group(1).strip())
        wdst = _san(wm.group(2).strip())
        if wsrc and wdst and wsrc != wdst:
            return f"Write the CSV file {wsrc} to {wdst}"
        return None
    rm = re.match(r"^\s*read\s+(?:the\s+)?(?:csv\s+)?(?:file\s+)?"
                  r"([^\s,;]+\.csv)\s*$", clause, re.I)
    if rm:
        p4 = _san(rm.group(1).strip())
        if p4 and p4.lower().endswith(".csv"):
            return f"Read the CSV file {p4}"
        return None
    return None


# Clause -> canonical instruction mapping
# ---------------------------------------------------------------------------
def _interpret_clause(
    clause: str,
    line_no: int,
    context_urls: List[str],
    context_folders: List[str],
    pending_download: bool,
) -> Tuple[List[str], Optional[str], bool]:
    """Map one clause to canonical parser lines.

    Returns (canonical_lines, clarification_or_None, pending_download).
    A clarification means the clause needs manual configuration; the caller
    turns it into a manual step with a clear reason. Nothing is guessed.
    """
    text = clause.strip().rstrip(".")
    low = text.lower()

    # Never automate authentication, payments or destructive actions.
    if _BLOCKED_INTENTS.search(low):
        return [], (f"'{text}' involves an action that must be performed "
                    "manually (authentication/payment/sending/deleting is "
                    "never automated)."), pending_download

    # --- desktop (mouse/keyboard) intents --------------------------------
    # Only these explicit, confidently interpretable forms are ever mapped
    # to desktop actions; they are handed to the documentation parser which
    # builds a *validated* desktop step. Every other desktop-flavoured
    # clause becomes a clarification so nothing mouse- or keyboard-related
    # is ever guessed.
    if _DESKTOP_CONFIDENT.match(text):
        return [text[0].upper() + text[1:]], None, pending_download
    if _DESKTOP_INTENT.search(low):
        return [], (f"'{text}' looks like a desktop action but is ambiguous "
                    "- desktop mouse/keyboard steps are never guessed. "
                    "Configure it explicitly on the Desktop Automation page "
                    "using screen coordinates or an allowlisted key."), \
            pending_download

    first_url = context_urls[0] if context_urls else ""

    # --- download + save pairing -----------------------------------------
    if re.match(r"^(?:download|grab|retrieve)\b", low):
        return ["Wait for download"], None, True

    if re.match(r"^(?:save|store|put)\b", low):
        match = _FOLDER_RE.search(text)
        if not match:
            # No explicit "... folder" phrase: let the existing parser try
            # the rest of the clause (e.g. "Save the report to reports.").
            return None, None, pending_download
        target = sanitize_path_string(match.group("name"))
        if not target:
            return [], (f"'{text}' does not name a target folder "
                        "(e.g. 'save it in my Reports folder')."), pending_download
        if pending_download:
            return [f"Save the report to {target}"], None, False
        return [], (f"'{text}' has no preceding download step - specify which "
                    "file to save and where it comes from."), pending_download


    # --- navigation -------------------------------------------------------
    if re.match(r"^(?:open|go to|navigate|visit|load)\b", low):
        url_match = _URL_RE.search(text)
        if url_match:
            url = url_match.group(0)
            ok, _ = validate_url(url)
            if ok:
                return [f"Open the website {url}"], None, pending_download
            return [], (f"'{url}' is not an allowed URL."), pending_download
        if re.search(r"(specified|given|provided)\s+(?:website|url|site)", low) \
                and first_url:
            return [f"Open the website {first_url}"], None, pending_download
        # A path-like target may be joined onto a known base URL.
        path_match = _PATH_RE.search(text)
        if path_match and first_url:
            absolute = urljoin(first_url, path_match.group("p"))
            ok, _ = validate_url(absolute)
            if ok:
                return [f"Open the website {absolute}"], None, pending_download
        return [], (f"'{text}' needs a full URL - add the URL of the page "
                    "to open."), pending_download

    # --- click ------------------------------------------------------------
    if re.match(r"^(?:click|press|tap|hit)\b", low):
        target = re.sub(r"^(?:click|press|tap|hit)\s+(?:on\s+)?", "", text,
                        flags=re.I).strip()
        if not target or re.match(r"^(?:it|them|that|the button|the link)$",
                                  target, re.I):
            return [], (f"'{text}' does not say what to click."), pending_download
        return [f"Click {target}"], None, pending_download

    # --- fill -------------------------------------------------------------
    fill_match = re.match(
        r"^(?:fill|enter|type)\s+(?:the\s+)?(?P<f>[^\"']+?)\s+field\s+"
        r"(?:with|:)\s*[\"']?(?P<v>.+?)[\"']?\s*$", text, re.I)
    into_match = re.match(
        r"^(?:enter|type)\s+[\"'](?P<v>[^\"']+)[\"']\s+into\s+(?:the\s+)?"
        r"(?P<f>.+)$", text, re.I)
    set_match = re.match(
        r"^set\s+(?:the\s+)?(?P<f>[^\"']+?)\s+to\s+[\"']?(?P<v>.+?)[\"']?\s*$",
        text, re.I)
    if fill_match or into_match or set_match:
        m = fill_match or into_match or set_match
        field_name, value = m.group("f").strip(), m.group("v").strip()
        if re.search(r"password|secret|token", field_name, re.I):
            return [], (f"'{text}' targets a credential field - values are "
                        "never captured; fill it in manually."), pending_download
        return [f'Enter "{value}" into the {field_name}'], None, pending_download


    # --- CSV intents: emit canonical lines the parser's CSV patterns match.
    low_csv = clause.lower()
    has_csv_path = re.search(r"[^\s,;]+\.csv", clause, re.I) is not None
    has_csv_op = re.search(r"\bfilter\b|\bfiltering\b|\bcolumns?\b|\bsummar\w*\b"
                           r"|\baverage\b|\btotal\b|\bcount\b|\bread\b"
                           r"|\bcalculate\b|\bcompute\b|\bspreadsheet\b"
                           r"|\bwrite\b|\bexport\b",
                           low_csv) is not None
    if ((has_csv_path and has_csv_op)
            or re.search(r"\brows?\b.*\bwhere\b", low_csv)
            or re.search(r"\bcolumns?\b.*\bfrom\b", low_csv)):
        csv = _csv_intent(clause, low_csv)
        if csv is not None:
            return [csv], None, pending_download
        return [], (f"'{clause}' does not say which CSV file, columns and "
                    "operation to use - e.g. 'filter rows in data.csv where "
                    "Price >= 20'."), pending_download

    # --- select / choose --------------------------------------------------
    sel_match = re.match(
        r"^(?:select|choose|pick)\s+(?:the\s+)?[\"']?(?P<v>[^\"']+?)[\"']?\s+"
        r"(?:from|in)\s+(?:the\s+)?(?P<f>.+)$", text, re.I)
    if sel_match:
        return ([f"Select {sel_match.group('v')} from the "
                 f"{sel_match.group('f').strip()}"], None, pending_download)
    if re.match(r"^(?:select|choose|pick)\b", low):
        return [], (f"'{text}' does not say which field to choose from - "
                    "add 'from <field>'."), pending_download

    # --- checkboxes -------------------------------------------------------
    if re.match(r"^(?:uncheck|untick|deselect)\b", low):
        target = re.sub(r"^(?:uncheck|untick|deselect)\s+(?:the\s+)?", "", text,
                        flags=re.I).strip()
        return ([f"Uncheck the {target}"] if target else [],
                None if target else f"'{text}' does not say what to uncheck.",
                pending_download)
    if re.match(r"^(?:check|tick)\b(?!\s+that)", low):
        target = re.sub(r"^(?:check|tick)\s+(?:the\s+)?", "", text,
                        flags=re.I).strip()
        return ([f"Check the {target}"] if target else [],
                None if target else f"'{text}' does not say what to check.",
                pending_download)

    # --- verify page text / URL -----------------------------------------
    if re.match(r"^(?:verify|ensure|check\s+that|make\s+sure|confirm)\b", low):
        page_match = re.match(
            r"^(?:verify|ensure|check\s+that|make\s+sure|confirm)\s+"
            r"(?:that\s+)?(?:the\s+)?(?:page|text|website|site|screen)"
            r"(?:\s+contains|\s+shows?|\s+displays?|\s+includes?|\s+has"
            r"|\s+says?)?\s+(?:text\s+)?[\"']?(?P<v>.+?)[\"']?\s*$",
            text, re.I)
        if page_match and page_match.group("v").strip():
            return ([f"Verify that the page contains "
                     f"{page_match.group('v').strip()}"],
                    None, pending_download)
        url_match = re.match(
            r"^(?:verify|ensure|check\s+that|make\s+sure|confirm)\s+"
            r"(?:that\s+)?(?:the\s+)?(?:current\s+)?(?:page\s+)?url"
            r"\s*(?:contains|is|matches)?\s*(?P<v>.+)$",
            text, re.I)
        if url_match and url_match.group("v").strip():
            return ([f"Verify the URL contains {url_match.group('v').strip()}"],
                    None, pending_download)

    # --- verify the file exists -----------------------------------------
    file_match = re.match(
        r"^(?:verify|ensure|make\s+sure|check)\s+(?:that\s+)?(?:the\s+)?"
        r"file\s+(?:exists|was\s+(?:saved|downloaded)|is\s+(?:present|saved|in\s+place))"
        r"\s*(.*?)$", text, re.I)
    if file_match:
        remainder = (file_match.group(1) or "").strip().lstrip(":- ")
        remainder = re.sub(
            r"^(?:in|under|inside)\s+(?:my\s+|the\s+)?([\w .\-]+?)\s*$",
            r"\1", remainder, flags=re.I)
        candidate = sanitize_path_string(remainder)
        if candidate:
            return [f"Verify file exists {candidate}"], None, pending_download
        if context_folders:
            return ([f"Verify file exists {context_folders[0]}"],
                    f"verify_file_exists cannot check '{context_folders[0]}' "
                    "and confirm the downloaded file name at once - replace "
                    "the folder with the full file path if needed.",
                    pending_download)
        return [], (f"'{text}' does not say where the file should be - name "
                    "the full file path to verify."), pending_download

    return None, None, pending_download  # not handled here; caller decides



# ---------------------------------------------------------------------------
# Public entry point
# ---------------------------------------------------------------------------
def interpret_task(
    name: str,
    description: str,
    text: str,
    url: str = "",
    folder: str = "",
    expected: str = "",
    default_timeout: int = 30,
) -> NLResult:
    """Interpret a plain-English task into a structured workflow.

    Clauses the interpreter understands are normalized to canonical
    instruction lines and handed to the existing documentation parser.
    Clauses it does not handle are passed through verbatim, so anything
    the parser already supports (verify/wait/screenshot/file operations)
    keeps working; anything neither understands becomes a manual-review
    step with a clear reason. User-supplied URLs/folders/expected outcomes
    are preserved.
    """
    urls, folders, expected_text = extract_context(text, url, folder, expected)

    if not (text or "").strip():
        # Explicit guidance for a blank input (Phase B1 completeness).
        workflow = Workflow(workflow_id=new_id("wf_"),
                            name=(name or "").strip() or "Untitled automation",
                            description=(description or "").strip(),
                            timeout=default_timeout)
        return NLResult(
            parse_result=ParseResult(workflow=workflow, issues=[
                ParseIssue(0, "", "error",
                           "The task description is empty - describe the task "
                           "in plain English (one action per line is fine).")]),
            understood=[],
            clarifications=["The task description is empty - describe the "
                            "task you want to automate."],
            urls=urls, folders=folders,
        )

    canonical: List[str] = []      # lines fed to the existing parser
    understood: List[str] = []     # clauses mapped with confidence
    clarifications: List[str] = [] # clauses needing manual configuration
    pending_download = False

    for line_no, clause in _split_clauses(text):
        result = _interpret_clause(clause, line_no, urls, folders,
                                   pending_download)
        lines, clarification, pending_download = result
        if lines:
            canonical.extend(lines)
            understood.append(clause)
        if clarification:
            # A clause may produce an honest step *and* a caveat (kept), or
            # only a clarification (lines empty) - nothing is dropped silently.
            clarifications.append(clarification)
            continue
        if lines is None:
            # Not handled by the NL layer: pass through verbatim so the
            # existing parser can recognize verify/wait/screenshot/file ops.
            canonical.append(clause)
            understood.append(clause)
            continue

    canonical_text = "\n".join(canonical)
    parse_result = parse_documentation(
        name, description, canonical_text,
        filename="", default_timeout=default_timeout,
    )
    if expected_text:
        parse_result.workflow.expected_outcome = expected_text

    def _add_manual(note: str) -> None:
        step = Step(
            step_id=new_id("step_"),
            action="",
            description=f"[Needs clarification] {note}",
            requires_manual=True,
        )
        parse_result.workflow.steps.append(step)
        parse_result.issues.append(
            ParseIssue(0, step.description, "error",
                       "This step needs manual configuration before running.")
        )

    # Manual-review steps for interpreter-level clarifications. No step was
    # created for these clauses, so one is always added.
    for note in clarifications:
        _add_manual(note)

    # The parser keeps its own manual steps inline; only lines the parser
    # dropped entirely get an explicit manual step here - no duplicates.
    manual_lines = {
        entry["line"] for entry in parse_result.instructions
        if entry.get("action") == "manual"
    }
    seen = {note for note in clarifications}  # dedupe interpreter notes later
    for issue in list(parse_result.issues):
        line = issue.line_number or 0
        text = (issue.text or "").strip()
        if line == 0:
            continue  # own generated manual-step issues; already represented
        if issue.severity == "error" and f"Line {line} ('{text}')" in seen:
            continue  # the NL note covers this parser error; no duplicate
        if issue.severity == "error":
            clarifications.append(
                f"Line {line} ('{text}'): {issue.message}")
            if line and line not in manual_lines:
                _add_manual(
                    f"Line {line} ('{text}'): {issue.message}")
                manual_lines.add(line)
        elif issue.severity == "warning" and "not recognized" in issue.message \
                and text:
            # A clause neither the NL layer nor the parser understood is
            # flagged for manual review instead of being silently dropped.
            clarifications.append(
                f"Line {line} ('{text}'): this instruction was not understood "
                "- please rephrase it or build the step manually.")
            _add_manual(
                f"Line {line} ('{text}'): instruction not understood.")


    # Surface required URLs and folders that were never used.
    used_urls = {s.url for s in parse_result.workflow.steps if s.url}
    for u in urls:
        if u not in used_urls and not any(
                u in (s.description or "") for s in parse_result.workflow.steps):
            clarifications.append(
                f"The URL '{u}' was provided but no step opens it - add an "
                "'open' step if needed.")

    return NLResult(
        parse_result=parse_result,
        understood=understood,
        clarifications=clarifications,
        urls=urls,
        folders=folders,
    )


# ---------------------------------------------------------------------------
# Optional configurable Ollama-endpoint mode (B3)
# ---------------------------------------------------------------------------
def offer_ollama_proposal(
    endpoint: str,
    model: str,
    task: str,
    context: str,
    name: str,
    description: str,
    expected: str = "",
    default_timeout: int = 30,
) -> Tuple[Optional[NLResult], List[str]]:
    """Try the configured model endpoint, returning (NLResult | None, errors).

    The model may only produce canonical instruction lines; those are fed
    through the SAME deterministic parser + validator as manual input, and
    anything the validator rejects becomes manual-review steps. "MANUAL:"
    lines from the model are preserved as manual steps. Only the task text
    and user-supplied context are sent as provided to the configured endpoint.
    This function does not detect or remove secrets from that text; callers
    should review it before enabling the model request.
    """
    errors: List[str] = []
    try:
        lines_text = _propose_workflow_lines(endpoint, model, task, context)
    except (OSError, ValueError) as exc:
        return None, [f"Ollama unavailable, deterministic parsing used: {exc}"]

    manual_hints: List[str] = []
    cleaned: List[str] = []
    for raw in lines_text.splitlines():
        line = raw.strip().lstrip("-*+0123456789. )")
        if not line:
            continue
        if line.upper().startswith("MANUAL:"):
            manual_hints.append(line[len("MANUAL:"):].strip())
            continue
        cleaned.append(line)
    if not cleaned and not manual_hints:
        return None, ["Ollama returned nothing usable; deterministic parsing used."]

    result = interpret_task(name, description, "\n".join(cleaned),
                            default_timeout=default_timeout)
    if expected.strip():
        result.workflow.expected_outcome = expected.strip()
    for hint in manual_hints:
        result.clarifications.append(f"Model-declared manual step: {hint}")
    for hint in manual_hints:
        step = Step(
            step_id=new_id("step_"),
            action="",
            description=f"[Needs clarification] {hint}",
            requires_manual=True,
        )
        result.workflow.steps.append(step)
        result.parse_result.issues.append(
            ParseIssue(0, step.description, "error",
                       "The model could not express this step in a supported "
                       "action - configure it manually.")
        )

    for error in validate_workflow(result.workflow):
        if not any(error in c for c in result.clarifications):
            result.clarifications.append(error)
    result.source_mode = "ollama"
    return result, errors

