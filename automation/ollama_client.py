"""Optional Ollama integration (never required).

Uses only the Python standard library against the configured Ollama HTTP API.
The configured endpoint may be local or remote; request content is sent there.
If the endpoint is unavailable, model-assisted creation can fall back to the
deterministic interpreter.
"""

from __future__ import annotations

import json
import urllib.error
import urllib.request
from typing import Tuple


def check_connection(endpoint: str, model: str = "") -> Tuple[bool, str]:
    """Return (reachable, message) for the configured Ollama endpoint."""
    endpoint = (endpoint or "").rstrip("/")
    if not endpoint:
        return False, "No Ollama endpoint configured."
    try:
        with urllib.request.urlopen(f"{endpoint}/api/tags", timeout=3) as resp:
            data = json.loads(resp.read().decode("utf-8"))
    except (urllib.error.URLError, OSError, ValueError) as exc:
        return False, f"Ollama is not reachable at {endpoint}: {exc}"
    names = [m.get("name", "") for m in data.get("models", [])]
    if model and names and not any(n.startswith(model) for n in names):
        return True, f"Ollama is running, but model '{model}' is not installed. Installed: {', '.join(names) or 'none'}."
    return True, f"Ollama is reachable at {endpoint}."


_SYSTEM_FOR_WORKFLOW_LINES = (
    "You are a task-automation assistant for a local desktop app. "
    "Convert the task below into simple instruction lines, one per line, "
    "using ONLY this vocabulary:\n"
    "- 'Open the website <http(s) URL>'\n"
    "- 'Click <the button/link named X>'\n"
    "- 'Enter \"<value>\" into the <field name>'\n"
    "- 'Select <option> from the <field name>'\n"
    "- 'Check the <checkbox name>' / 'Uncheck the <checkbox name>'\n"
    "- 'Wait for the <element>'\n"
    "- 'Wait for download' then 'Save the report to <folder>'\n"
    "- 'Take a screenshot'\n"
    "- 'Verify that the page contains <text>'\n"
    "- 'Verify file exists <full file path>'\n"
    "- 'Create folder <path>'\n"
    "RULES: never write code, commands, passwords or credentials. "
    "Never invent URLs, selectors or file names. "
    "If a step cannot be expressed as one of the lines above, write "
    "'MANUAL: <what the user must configure>'. "
    "Output ONLY the lines, nothing else."
)


def propose_workflow_lines(endpoint: str, model: str, task: str,
                           context: str = "") -> str:
    """Ask the configured model endpoint for canonical instruction lines.

    Raises when Ollama is unavailable or returns nothing usable. The caller
    feeds the returned lines through the deterministic parser + validator,
    so model hallucinations become flagged manual steps instead of actions.
    The request contains the task text and context passed by the caller.
    """
    endpoint = (endpoint or "").rstrip("/")
    body = task.strip()
    if context.strip():
        body = f"{body}\n\nKnown context (never invent alternatives):\n{context.strip()}"
    payload = json.dumps(
        {
            "model": model,
            "system": _SYSTEM_FOR_WORKFLOW_LINES,
            "prompt": f"Task:\n{body}\n\nInstruction lines:",
            "stream": False,
        }
    ).encode("utf-8")
    req = urllib.request.Request(
        f"{endpoint}/api/generate",
        data=payload,
        headers={"Content-Type": "application/json"},
    )
    with urllib.request.urlopen(req, timeout=120) as resp:
        text = json.loads(resp.read().decode("utf-8")).get("response", "")
    if not (text or "").strip():
        raise ValueError("Ollama returned an empty response.")
    return text


def suggest_steps(endpoint: str, model: str, documentation: str) -> str:
    """Ask the configured model endpoint to suggest steps (not executed).

    Raises when Ollama is unavailable; callers must treat the output as a
    suggestion for the user to review, never as executable instructions. The
    request contains the supplied documentation text.
    """
    endpoint = (endpoint or "").rstrip("/")
    payload = json.dumps(
        {
            "model": model,
            "prompt": (
                "You convert task documentation into a numbered list of "
                "browser/file automation steps. Do not write code.\n\n"
                f"Documentation:\n{documentation}"
            ),
            "stream": False,
        }
    ).encode("utf-8")
    req = urllib.request.Request(
        f"{endpoint}/api/generate",
        data=payload,
        headers={"Content-Type": "application/json"},
    )
    with urllib.request.urlopen(req, timeout=60) as resp:
        return json.loads(resp.read().decode("utf-8")).get("response", "")
