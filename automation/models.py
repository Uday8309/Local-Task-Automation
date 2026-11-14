"""Data models for workflows, parsing results and execution records.

The workflow schema is intentionally explicit and hand written (no extra
dependencies) so that workflows stay readable, validated and portable:

    workflow: workflow_id, name, description, version, steps, timeout,
              expected_outcome
    step:     step_id, action, target, value, url, description, timeout,
              retry_count, expected_result (+ requires_manual, sensitive)
"""

from __future__ import annotations

import datetime as _dt
import uuid
from dataclasses import dataclass, field
from typing import Any, Dict, List

import yaml

# Actions understood by the engines. Anything else is rejected by the
# validator - documentation never becomes arbitrary code.
BROWSER_ACTIONS = (
    "open_url",
    "click",
    "fill",
    "select_option",
    "check",
    "uncheck",
    "wait_for_element",
    "wait_for_download",
    "take_screenshot",
    "verify_text",
    "verify_url",
    "extract_text",
)

FILE_ACTIONS = (
    "create_folder",
    "list_files",
    "copy_file",
    "move_file",
    "rename_file",
    "verify_file_exists",
)

# File/CSV actions executed by the local automation engines.
# Names are intentionally domain-neutral so workflows stay portable.
CSV_ACTIONS = (
    "read_csv",
    "filter_rows",
    "select_columns",
    "calculate_summary",
    "write_csv",
)

# Desktop (mouse/keyboard) actions executed by automation/desktop_engine.py.
# Coordinates live in ``target`` as "x,y"; text/keys/wait-seconds in ``value``.
DESKTOP_ACTIONS = (
    "desktop_move",           # move pointer to "x,y"
    "desktop_click",          # click at "x,y"
    "desktop_double_click",   # double-click at "x,y"
    "desktop_type",           # type a non-sensitive text value
    "desktop_press",          # press an allowlisted key / key combination
    "desktop_wait",           # wait a bounded number of seconds (value)
    "desktop_screenshot",     # capture a screenshot
    "desktop_verify_window",  # verify a window with the given title exists
)

# Desktop steps that move the pointer, click or type are NOT idempotent and
# must never be retried automatically.
DESKTOP_NON_RETRYABLE = (
    "desktop_move",
    "desktop_click",
    "desktop_double_click",
    "desktop_type",
    "desktop_press",
)

ALLOWED_ACTIONS = BROWSER_ACTIONS + FILE_ACTIONS + CSV_ACTIONS + DESKTOP_ACTIONS

# Locator prefixes supported by the browser engine.
LOCATOR_PREFIXES = ("role=", "text=", "label=", "placeholder=", "testid=", "css=", "name=")

# Execution statuses.
STATUS_PENDING = "pending"
STATUS_RUNNING = "running"
STATUS_SUCCESS = "success"
STATUS_FAILED = "failed"
STATUS_STOPPED = "stopped"
STATUS_AWAITING_APPROVAL = "awaiting_approval"
STATUS_REJECTED = "rejected"
STATUS_INTERRUPTED = "interrupted"

TERMINAL_STATUSES = (
    STATUS_SUCCESS, STATUS_FAILED, STATUS_STOPPED, STATUS_REJECTED,
    STATUS_INTERRUPTED,
)

# Actions that require explicit user approval when flagged as sensitive.
SENSITIVE_KEYWORDS = (
    "pay",
    "payment",
    "purchase",
    "buy",
    "order",
    "send",
    "submit",
    "publish",
    "post",
    "delete",
    "remove",
    "transfer",
    "confirm order",
    "checkout",
    "sign",
    "agree",
    "accept",
)


def new_id(prefix: str = "") -> str:
    """Return a short unique identifier."""
    return f"{prefix}{uuid.uuid4().hex[:12]}"


def now_iso() -> str:
    """Return the current UTC time in ISO-8601 format."""
    return _dt.datetime.now(_dt.timezone.utc).isoformat(timespec="seconds")


@dataclass
class Step:
    """A single executable workflow step."""

    step_id: str
    action: str
    target: str = ""
    value: str = ""
    url: str = ""
    description: str = ""
    timeout: int = 30
    retry_count: int = 2
    expected_result: str = ""
    requires_manual: bool = False
    sensitive: bool = False

    def to_dict(self) -> Dict[str, Any]:
        """Serialize the step to a plain dictionary."""
        return {
            "step_id": self.step_id,
            "action": self.action,
            "target": self.target,
            "value": self.value,
            "url": self.url,
            "description": self.description,
            "timeout": self.timeout,
            "retry_count": self.retry_count,
            "expected_result": self.expected_result,
            "requires_manual": self.requires_manual,
            "sensitive": self.sensitive,
        }

    @classmethod
    def from_dict(cls, data: Dict[str, Any]) -> "Step":
        """Build a step from a dictionary, ignoring unknown keys."""
        return cls(
            step_id=str(data.get("step_id") or new_id("step_")),
            action=str(data.get("action") or "").strip(),
            target=str(data.get("target") or ""),
            value=str(data.get("value") or ""),
            url=str(data.get("url") or ""),
            description=str(data.get("description") or ""),
            timeout=int(data.get("timeout") or 30),
            retry_count=int(
                data.get("retry_count") if data.get("retry_count") is not None else 2
            ),
            expected_result=str(data.get("expected_result") or ""),
            requires_manual=bool(data.get("requires_manual", False)),
            sensitive=bool(data.get("sensitive", False)),
        )


@dataclass
class Workflow:
    """A validated, saveable automation workflow."""

    workflow_id: str
    name: str
    description: str = ""
    version: int = 1
    steps: List[Step] = field(default_factory=list)
    timeout: int = 600
    expected_outcome: str = ""
    created_at: str = field(default_factory=now_iso)
    updated_at: str = field(default_factory=now_iso)

    def to_dict(self) -> Dict[str, Any]:
        """Serialize the workflow to a plain dictionary."""
        return {
            "workflow_id": self.workflow_id,
            "name": self.name,
            "description": self.description,
            "version": self.version,
            "steps": [s.to_dict() for s in self.steps],
            "timeout": self.timeout,
            "expected_outcome": self.expected_outcome,
            "created_at": self.created_at,
            "updated_at": self.updated_at,
        }

    @classmethod
    def from_dict(cls, data: Dict[str, Any]) -> "Workflow":
        """Build a workflow from a plain dictionary."""
        return cls(
            workflow_id=str(data.get("workflow_id") or new_id("wf_")),
            name=str(data.get("name") or "").strip(),
            description=str(data.get("description") or ""),
            version=int(data.get("version") or 1),
            steps=[Step.from_dict(s) for s in (data.get("steps") or [])],
            timeout=int(data.get("timeout") or 600),
            expected_outcome=str(data.get("expected_outcome") or ""),
            created_at=str(data.get("created_at") or now_iso()),
            updated_at=str(data.get("updated_at") or now_iso()),
        )

    def to_yaml(self) -> str:
        """Serialize the workflow to a YAML document."""
        return yaml.safe_dump(self.to_dict(), sort_keys=False, allow_unicode=True, width=100)

    @classmethod
    def from_yaml(cls, text: str) -> "Workflow":
        """Build a workflow from a YAML document."""
        data = yaml.safe_load(text) or {}
        if not isinstance(data, dict):
            raise ValueError("Workflow YAML must contain a mapping at the document root.")
        return cls.from_dict(data)

    @property
    def manual_steps(self) -> List[Step]:
        """Steps that still need manual configuration before execution."""
        return [s for s in self.steps if s.requires_manual]

    @property
    def sensitive_steps(self) -> List[Step]:
        """Steps that require explicit user approval before running."""
        return [s for s in self.steps if s.sensitive]

    @property
    def desktop_steps(self) -> List[Step]:
        """Steps that drive the Windows desktop (mouse/keyboard)."""
        return [s for s in self.steps if s.action in DESKTOP_ACTIONS]



@dataclass
class ParseIssue:
    """A problem found while parsing documentation."""

    line_number: int
    text: str
    severity: str  # "error" | "warning" | "info"
    message: str

    def to_dict(self) -> Dict[str, Any]:
        """Serialize the issue to a plain dictionary."""
        return {
            "line_number": self.line_number,
            "text": self.text,
            "severity": self.severity,
            "message": self.message,
        }


@dataclass
class ParseResult:
    """Outcome of parsing documentation into a workflow."""

    workflow: Workflow
    issues: List[ParseIssue] = field(default_factory=list)
    instructions: List[Dict[str, Any]] = field(default_factory=list)

    @property
    def has_blocking_issues(self) -> bool:
        """True when at least one line could not be interpreted confidently."""
        return any(i.severity == "error" for i in self.issues)


@dataclass
class StepResult:
    """Record of one executed step."""

    step_id: str
    action: str
    description: str
    status: str = STATUS_PENDING
    started_at: str = ""
    finished_at: str = ""
    error: str = ""
    screenshot_path: str = ""

    def to_dict(self) -> Dict[str, Any]:
        """Serialize the step result to a plain dictionary."""
        return {
            "step_id": self.step_id,
            "action": self.action,
            "description": self.description,
            "status": self.status,
            "started_at": self.started_at,
            "finished_at": self.finished_at,
            "error": self.error,
            "screenshot_path": self.screenshot_path,
        }


@dataclass
class ExecutionRecord:
    """Record of one workflow execution."""

    execution_id: str
    workflow_id: str
    workflow_name: str
    status: str = STATUS_PENDING
    started_at: str = ""
    finished_at: str = ""
    error: str = ""
    total_steps: int = 0
    summary: str = ""

    def to_dict(self) -> Dict[str, Any]:
        """Serialize the execution record to a plain dictionary."""
        return {
            "execution_id": self.execution_id,
            "workflow_id": self.workflow_id,
            "workflow_name": self.workflow_name,
            "status": self.status,
            "started_at": self.started_at,
            "finished_at": self.finished_at,
            "error": self.error,
            "total_steps": self.total_steps,
            "summary": self.summary,
        }

