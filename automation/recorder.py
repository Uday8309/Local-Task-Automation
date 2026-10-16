"""Teach by Demonstration: browser action recording (capture core).

Architecture decisions (documented per the enhancement spec):

* Approach: supported Playwright APIs only - ``BrowserContext.add_init_script``
  injects DOM event listeners and ``BrowserContext.expose_binding`` ships the
  events back to Python. Page events (``framenavigated``, ``download``,
  ``page``, ``close``) cover navigation, downloads, popups and browser
  closure. No CDP or undocumented browser internals are used.
* Isolation: the teaching browser is a dedicated persistent context with its
  own profile directory, its own ``sync_playwright`` instance and its own
  background thread - completely separate from the workflow runner's browser.
* No keystroke capture: values are read only from committed ``change`` events
  inside the dedicated teaching browser; nothing is recorded outside it.
* Secrets: password/OTP/payment fields are never sent by the injected script
  (defence in depth: the Python side masks again). Non-sensitive input values
  are stored only when the user explicitly permits it.
* The captured actions are never executed while recording - capture only
  observes events.
"""

from __future__ import annotations

import threading
import time
from collections import deque
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Deque, Dict, List, Optional, Tuple

from .models import new_id
from .settings_store import Settings
from .validator import validate_url

# ---------------------------------------------------------------------------
# Session statuses
# ---------------------------------------------------------------------------
STATUS_IDLE = "idle"
STATUS_STARTING = "starting"
STATUS_RECORDING = "recording"
STATUS_PAUSED = "paused"
STATUS_STOPPED = "stopped"
STATUS_BROWSER_CLOSED = "browser_closed"
STATUS_ERROR = "error"

ACTIVE_STATUSES = (STATUS_STARTING, STATUS_RECORDING, STATUS_PAUSED)

# Kinds of captured actions.
CAPTURED_KINDS = (
    "navigate", "click", "fill", "select", "check", "uncheck", "submit", "download",
)

# How long after an interactive event an automatic navigation is considered
# "caused by" that event (and therefore not recorded separately).
NAV_GRACE_SECONDS = 2.0


@dataclass
class CapturedAction:
    """One observed browser action with its locator metadata."""

    action_id: str
    kind: str                      # one of CAPTURED_KINDS
    page_url: str = ""
    timestamp: str = ""            # ISO-8601 capture time
    # Element metadata ("" when not available - never invented).
    role: str = ""
    accessible_name: str = ""
    label: str = ""
    placeholder: str = ""
    name_attr: str = ""
    element_id: str = ""
    testid: str = ""
    input_type: str = ""
    tag: str = ""
    text: str = ""
    value: str = ""                # non-sensitive only, and only if permitted
    checked: Optional[bool] = None
    sensitive: bool = False        # masked/excluded field
    value_recorded: bool = True    # False when value withheld (policy)
    target_blank: bool = False     # link opens a new tab
    selector_count: int = 1        # how many elements matched the id/label/...
    has_submitter: Optional[bool] = None  # submit events: button known?
    annotation: str = ""           # user-provided note
    warning: str = ""              # capture-time warning (unsupported/ambiguous)

    def to_dict(self) -> Dict[str, Any]:
        """Serialize for the UI and for tests."""
        return {
            "action_id": self.action_id,
            "kind": self.kind,
            "page_url": self.page_url,
            "timestamp": self.timestamp,
            "role": self.role,
            "accessible_name": self.accessible_name,
            "label": self.label,
            "placeholder": self.placeholder,
            "name_attr": self.name_attr,
            "element_id": self.element_id,
            "testid": self.testid,
            "input_type": self.input_type,
            "tag": self.tag,
            "text": self.text,
            "value": self.value,
            "checked": self.checked,
            "sensitive": self.sensitive,
            "value_recorded": self.value_recorded,
            "target_blank": self.target_blank,
            "selector_count": self.selector_count,
            "has_submitter": self.has_submitter,
            "annotation": self.annotation,
            "warning": self.warning,
        }

    @classmethod
    def from_dict(cls, data: Dict[str, Any]) -> "CapturedAction":
        """Rebuild a captured action from a dictionary."""
        known = {f for f in cls.__dataclass_fields__}
        return cls(**{k: v for k, v in data.items() if k in known})


# Injected into every page of the teaching browser before any page script.
# Supported Playwright APIs only (add_init_script + expose_binding).
INIT_SCRIPT = r"""
(() => {
  if (window.__ltaInstalled) return;
  window.__ltaInstalled = true;

  const SENSITIVE_RE = /(password|passwd|passphrase|passcode|pwd|secret|token|otp|one[-_ ]?time|cvv|cvc|card[-_ ]?number|credit[-_ ]?card|iban|ssn|csrf|api[-_ ]?key|bearer|credential)/i;
  const SENSITIVE_AUTOCOMPLETE = /(one-time-code|cc-|new-password|current-password)/i;

  const cssEscape = (s) => (window.CSS && CSS.escape) ? CSS.escape(s) : s.replace(/[^\w-]/g, "\\$&");

  const attr = (el, n) => { try { return (el.getAttribute && el.getAttribute(n)) || ""; } catch (e) { return ""; } };

  const elText = (el, max) => {
    let t = "";
    try { t = (el.innerText || el.textContent || "").replace(/\s+/g, " ").trim(); } catch (e) {}
    return t.slice(0, max || 80);
  };

  function labelFor(el) {
    try {
      if (el.id) {
        const lab = document.querySelector('label[for="' + cssEscape(el.id) + '"]');
        if (lab) return elText(lab, 120);
      }
      const wrapped = el.closest ? el.closest("label") : null;
      if (wrapped) return elText(wrapped, 120);
      const by = attr(el, "aria-labelledby");
      if (by) {
        return by.split(/\s+/).map((id) => {
          const n = document.getElementById(id);
          return n ? elText(n, 120) : "";
        }).filter(Boolean).join(" ");
      }
    } catch (e) {}
    return "";
  }

  function implicitRole(el) {
    const tag = el.tagName;
    const type = (el.getAttribute("type") || "").toLowerCase();
    if (tag === "A" && el.hasAttribute("href")) return "link";
    if (tag === "BUTTON") return "button";
    if (tag === "SELECT") return "combobox";
    if (tag === "TEXTAREA") return "textbox";
    if (tag === "INPUT") {
      if (type === "submit" || type === "button" || type === "image") return "button";
      if (type === "checkbox") return "checkbox";
      if (type === "radio") return "radio";
      if (type === "search") return "searchbox";
      return "textbox";
    }
    if (/^H[1-6]$/.test(tag)) return "heading";
    if (tag === "SUMMARY") return "button";
    if (tag === "OPTION") return "option";
    if (tag === "NAV") return "navigation";
    if (tag === "IMG") return "img";
    return "";
  }

  function accessibleName(el) {
    const aria = attr(el, "aria-label");
    if (aria) return aria;
    const type = (attr(el, "type") || "").toLowerCase();
    if (el.tagName === "INPUT" && (type === "submit" || type === "button" || type === "image")) {
      if (el.value) return el.value;
    }
    const lab = labelFor(el);
    if (lab) return lab;
    const title = attr(el, "title");
    if (title) return title;
    const alt = attr(el, "alt");
    if (alt) return alt;
    const ph = attr(el, "placeholder");
    if (ph) return ph;
    const tag = el.tagName;
    if (tag === "BUTTON" || tag === "A" || tag === "SUMMARY" || attr(el, "role")) return elText(el, 80);
    return "";
  }

  function meta(el) {
    return {
      tag: el.tagName || "",
      role: attr(el, "role") || implicitRole(el),
      accessible_name: accessibleName(el),
      label: labelFor(el),
      placeholder: attr(el, "placeholder"),
      name_attr: attr(el, "name"),
      element_id: el.id || "",
      testid: attr(el, "data-testid") || attr(el, "data-test-id") || attr(el, "testid"),
      input_type: (attr(el, "type") || "").toLowerCase(),
      autocomplete: attr(el, "autocomplete"),
      text: elText(el, 80),
      url: location.href,
      target_blank: el.tagName === "A" && (el.target || "").toLowerCase() === "_blank",
    };
  }

  function isSensitive(m) {
    if (m.input_type === "password") return true;
    if (SENSITIVE_AUTOCOMPLETE.test(m.autocomplete || "")) return true;
    const hay = [m.name_attr, m.element_id, m.label, m.placeholder, m.accessible_name].join(" ");
    return SENSITIVE_RE.test(hay);
  }

  function selectorCount(m) {
    try {
      if (m.element_id) return 1;
      if (m.placeholder) return document.querySelectorAll('[placeholder="' + cssEscape(m.placeholder) + '"]').length;
      if (m.name_attr && (m.tag === "INPUT" || m.tag === "TEXTAREA" || m.tag === "SELECT")) {
        return document.querySelectorAll(m.tag + '[name="' + cssEscape(m.name_attr) + '"]').length;
      }
      if (m.label) {
        let n = 0;
        const labs = document.querySelectorAll("label");
        for (let i = 0; i < labs.length; i++) if (elText(labs[i], 120) === m.label) n++;
        if (n > 0) return n;
      }
    } catch (e) {}
    return 1;
  }

  function send(payload) {
    try {
      payload.selector_count = selectorCount(payload);
      if (typeof window.__ltaRecord === "function") window.__ltaRecord(payload);
    } catch (e) {}
  }

  // --- click (interactive elements only; text inputs come via change) ---
  document.addEventListener("click", (e) => {
    try {
      const start = e.target;
      if (!start || !start.closest) return;
      const el = start.closest('a,button,input,select,textarea,summary,[role],[onclick]');
      if (!el) return;
      const tag = el.tagName;
      if (tag === "SELECT" || tag === "TEXTAREA" || tag === "OPTION") return;
      if (tag === "INPUT") {
        const ty = (el.getAttribute("type") || "text").toLowerCase();
        if (ty !== "submit" && ty !== "button" && ty !== "image") return;
      }
      const m = meta(el);
      m.kind = "click";
      m.ts = Date.now();
      try { el.__ltaClickTs = m.ts; } catch (err) {}
      send(m);
    } catch (err) {}
  }, true);

  // --- change: committed values only, never per-keystroke capture ------
  document.addEventListener("change", (e) => {
    try {
      const el = e.target;
      if (!el || !el.tagName) return;
      const tag = el.tagName;
      const type = (el.getAttribute("type") || "text").toLowerCase();
      const m = meta(el);
      if (tag === "INPUT" && (type === "checkbox" || type === "radio")) {
        if (type === "radio" && !el.checked) return;  // only the checked one
        m.kind = el.checked ? "check" : "uncheck";
        m.checked = el.checked;
        m.ts = Date.now();
        send(m);
        return;
      }
      if (tag === "SELECT") {
        const opt = (el.options && el.selectedIndex >= 0) ? el.options[el.selectedIndex] : null;
        m.kind = "select";
        m.value = el.value || (opt ? opt.text : "");
        m.ts = Date.now();
        send(m);
        return;
      }
      if (tag === "INPUT" || tag === "TEXTAREA") {
        m.kind = "fill";
        if (isSensitive(m)) {
          m.sensitive = true;   // value is NEVER sent from the browser
        } else {
          m.value = el.value;
        }
        m.ts = Date.now();
        send(m);
      }
    } catch (err) {}
  }, true);

  // --- form submission ---------------------------------------------------
  document.addEventListener("submit", (e) => {
    try {
      const sub = e.submitter || null;
      // A click on the submitter was already recorded - avoid duplication.
      if (sub && sub.__ltaClickTs && Date.now() - sub.__ltaClickTs < 900) return;
      const m = meta(sub || e.target);
      m.kind = "submit";
      m.has_submitter = !!sub;
      m.ts = Date.now();
      send(m);
    } catch (err) {}
  }, true);
})();
"""



def _looks_sensitive(payload: Dict[str, Any]) -> bool:
    """Defence-in-depth Python-side sensitivity check (JS already masks)."""
    if str(payload.get("input_type", "")).lower() == "password":
        return True
    if "one-time-code" in str(payload.get("autocomplete", "")).lower():
        return True
    if str(payload.get("autocomplete", "")).lower().startswith("cc-"):
        return True
    import re

    hay = " ".join(
        str(payload.get(k, ""))
        for k in ("name_attr", "element_id", "label", "placeholder", "accessible_name")
    )
    return bool(
        re.search(
            r"(password|passwd|passphrase|passcode|pwd|secret|token|otp|cvv|cvc|"
            r"iban|ssn|csrf|api[-_ ]?key|bearer|credential)",
            hay,
            re.I,
        )
    )


class RecorderService:
    """Owns the teaching browser thread and the captured-action list."""

    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._thread: Optional[threading.Thread] = None
        self._stop_event = threading.Event()
        self._commands: Deque[Tuple] = deque()
        self._paused = False
        self._status = STATUS_IDLE
        self._task_name = ""
        self._task_description = ""
        self._record_values = False
        self._actions: List[CapturedAction] = []
        self._warnings: List[str] = []
        self._error = ""
        self._started_at = ""
        self._last_interactive = 0.0
        self._last_url = ""

    # ------------------------------------------------------------------
    # State
    # ------------------------------------------------------------------
    def snapshot(self) -> Dict[str, Any]:
        """Thread-safe view of the session for the UI and tests."""
        with self._lock:
            return {
                "status": self._status,
                "task_name": self._task_name,
                "task_description": self._task_description,
                "record_values": self._record_values,
                "actions": [a.to_dict() for a in self._actions],
                "count": len(self._actions),
                "warnings": list(self._warnings),
                "error": self._error,
                "started_at": self._started_at,
                "last_url": self._last_url,
            }

    def is_active(self) -> bool:
        """True while a teaching session exists but has not been finished."""
        with self._lock:
            return self._status in ACTIVE_STATUSES

    def has_actions(self) -> bool:
        """True when at least one action has been captured."""
        with self._lock:
            return bool(self._actions)

    # ------------------------------------------------------------------
    # Lifecycle
    # ------------------------------------------------------------------
    def start(self, task_name: str, task_description: str, settings: Settings,
              start_url: str = "", record_values: bool = False) -> None:
        """Launch the dedicated teaching browser and begin recording."""
        with self._lock:
            if self._status in ACTIVE_STATUSES and self._thread and self._thread.is_alive():
                raise ValueError("A teaching session is already running - stop it first.")
            if start_url.strip():
                ok, reason = validate_url(start_url.strip())
                if not ok:
                    raise ValueError(f"Invalid starting URL: {reason}")
            self._stop_event = threading.Event()
            self._commands = deque()
            self._paused = False
            self._status = STATUS_STARTING
            self._task_name = task_name.strip() or "Untitled task"
            self._task_description = task_description.strip()
            self._record_values = bool(record_values)
            self._actions = []
            self._warnings = []
            self._error = ""
            self._started_at = datetime.now().isoformat(timespec="seconds")
            self._last_interactive = 0.0
            self._last_url = start_url.strip()
        self._thread = threading.Thread(
            target=self._run,
            args=(settings, start_url.strip()),
            name="lta-recorder",
            daemon=True,
        )
        self._thread.start()

    def pause(self) -> None:
        """Pause recording (events are dropped until resumed)."""
        with self._lock:
            if self._status != STATUS_RECORDING:
                raise ValueError("No active recording to pause.")
            self._paused = True
            self._status = STATUS_PAUSED

    def resume(self) -> None:
        """Resume a paused recording."""
        with self._lock:
            if self._status != STATUS_PAUSED:
                raise ValueError("Recording is not paused.")
            self._paused = False
            self._status = STATUS_RECORDING

    def stop(self) -> None:
        """Stop recording; captured actions are kept for review."""
        self._stop_event.set()
        thread = self._thread
        if thread and thread.is_alive():
            thread.join(timeout=15)
        with self._lock:
            if self._status in (STATUS_STARTING, STATUS_RECORDING, STATUS_PAUSED):
                self._status = STATUS_STOPPED

    def discard(self) -> None:
        """Stop the session and throw away everything captured."""
        if self._status in ACTIVE_STATUSES:
            self.stop()
        with self._lock:
            self._actions = []
            self._warnings = []
            self._error = ""
            self._status = STATUS_IDLE
            self._task_name = ""
            self._task_description = ""
            self._started_at = ""
            self._last_url = ""
            self._thread = None


    # ------------------------------------------------------------------
    # Background thread: owns the dedicated teaching browser
    # ------------------------------------------------------------------
    def _run(self, settings: Settings, start_url: str) -> None:
        """Launch the teaching browser and pump its events until stopped."""
        from playwright.sync_api import sync_playwright

        context = None
        try:
            with sync_playwright() as pw:
                engine_name = (settings.browser_engine or "chromium").lower()
                if engine_name not in ("chromium", "firefox", "webkit"):
                    engine_name = "chromium"
                browser_type = getattr(pw, engine_name)
                # Isolated profile: never shared with workflow execution.
                profile = settings.data_dir / "teach_profile"
                profile.mkdir(parents=True, exist_ok=True)
                context = browser_type.launch_persistent_context(
                    str(profile),
                    headless=False,  # the user must SEE the teaching browser
                    accept_downloads=True,
                    viewport={"width": 1280, "height": 900},
                )
                context.add_init_script(INIT_SCRIPT)
                context.expose_binding("__ltaRecord", self._on_payload)

                pages = list(context.pages)
                if not pages:
                    pages = [context.new_page()]
                for page in pages:
                    self._watch_page(page)
                # Only pages appearing later are popups -> warn.
                context.on("page", self._on_new_page)
                context.on("close", self._on_context_close)

                with self._lock:
                    if self._status == STATUS_STARTING:
                        self._status = STATUS_RECORDING

                page = pages[0]
                if start_url:
                    page.goto(start_url, timeout=30_000, wait_until="domcontentloaded")
                    self._record_navigate(page.url or start_url, force=True)

                while not self._stop_event.is_set():
                    self._drain_commands(page)
                    page.wait_for_timeout(150)  # pumps events -> callbacks fire

                with self._lock:
                    if self._status in (STATUS_STARTING, STATUS_RECORDING, STATUS_PAUSED):
                        self._status = STATUS_STOPPED
        except Exception as exc:  # noqa: BLE001 - recovered, never crashes the app
            with self._lock:
                if self._status in (STATUS_STARTING, STATUS_RECORDING, STATUS_PAUSED):
                    if self._stop_event.is_set():
                        self._status = STATUS_STOPPED
                    else:
                        self._status = STATUS_ERROR
                        self._error = str(exc)
                        self._warnings.append(f"Recording stopped unexpectedly: {exc}")
        finally:
            if context is not None:
                try:
                    context.close()
                except Exception:  # noqa: BLE001 - already gone
                    pass

    def _drain_commands(self, page) -> None:
        """Execute queued commands inside the teaching browser.

        Used by automated tests and smoke scripts to act as the "user's
        hands" in the teaching browser; normal capture never executes
        anything itself.
        """
        while self._commands:
            command = self._commands.popleft()
            try:
                kind = command[0]
                if kind == "goto":
                    page.goto(command[1], timeout=30_000, wait_until="domcontentloaded")
                elif kind == "click":
                    page.locator(command[1]).first.click(timeout=5_000)
                elif kind == "fill":
                    page.locator(command[1]).first.fill(command[2], timeout=5_000)
                elif kind == "select":
                    page.locator(command[1]).first.select_option(command[2], timeout=5_000)
                elif kind == "check":
                    page.locator(command[1]).first.check(timeout=5_000)
                elif kind == "uncheck":
                    page.locator(command[1]).first.uncheck(timeout=5_000)
                elif kind == "wait":
                    page.wait_for_timeout(int(command[1]))
                else:
                    self._warn(f"Unknown teaching command ignored: {kind}")
            except Exception as exc:  # noqa: BLE001 - keep pumping
                self._warn(f"Teaching command {command[0]} failed: {exc}")

    def enqueue(self, *command: Any) -> None:
        """Queue a command for the teaching browser (tests / smoke)."""
        self._commands.append(tuple(command))


    # ------------------------------------------------------------------
    # Playwright event handlers (run on the recorder thread)
    # ------------------------------------------------------------------
    def _watch_page(self, page) -> None:
        """Attach navigation/download listeners to a page once."""
        if not hasattr(self, "_watched"):
            self._watched = set()
        key = id(page)
        if key in self._watched:
            return
        self._watched.add(key)
        page.on("framenavigated", lambda frame: self._on_frame_navigated(page, frame))
        page.on("download", self._on_download)

    def _on_new_page(self, page) -> None:
        """A popup/new tab appeared - watch it and warn the user."""
        self._warn(
            "A new tab was opened during recording. Workflow playback uses a "
            "single page, so review any step that depends on this tab."
        )
        self._watch_page(page)

    def _on_frame_navigated(self, page, frame) -> None:
        """Record main-frame navigations (unless caused by a recorded click)."""
        try:
            if frame != page.main_frame:
                return
            self._record_navigate(frame.url)
        except Exception:  # noqa: BLE001 - page may be gone
            pass

    def _on_download(self, download) -> None:
        """Record that a download started (metadata only, file discarded)."""
        try:
            name = download.suggested_filename or ""
        except Exception:  # noqa: BLE001
            name = ""
        with self._lock:
            url = self._last_url
        action = CapturedAction(
            action_id=new_id("cap_"),
            kind="download",
            page_url=url,
            timestamp=datetime.now().isoformat(timespec="milliseconds"),
            text=name,
        )
        self._record(action)
        try:
            download.cancel()  # teaching never stores the file itself
        except Exception:  # noqa: BLE001
            pass

    def _on_context_close(self, _context) -> None:
        """The teaching browser was closed by the user."""
        with self._lock:
            if self._status in (STATUS_STARTING, STATUS_RECORDING, STATUS_PAUSED):
                self._status = STATUS_BROWSER_CLOSED
                self._warnings.append(
                    "The teaching browser was closed. Recording ended - review "
                    "what was captured, then convert or discard it."
                )


    # ------------------------------------------------------------------
    # Capture pipeline
    # ------------------------------------------------------------------
    def _warn(self, message: str) -> None:
        """Append a de-duplicated session warning."""
        with self._lock:
            if message not in self._warnings:
                self._warnings.append(message)
                if len(self._warnings) > 50:
                    del self._warnings[:10]

    def _record(self, action: CapturedAction) -> None:
        """Append a captured action when recording is active."""
        with self._lock:
            if self._status == STATUS_PAUSED:
                return  # paused: events are dropped
            if self._status not in (STATUS_STARTING, STATUS_RECORDING):
                return
            if not action.action_id:
                action.action_id = new_id("cap_")
            if not action.timestamp:
                action.timestamp = datetime.now().isoformat(timespec="milliseconds")
            if action.page_url:
                self._last_url = action.page_url
            else:
                action.page_url = self._last_url
            if action.kind in ("click", "submit", "fill", "select", "check", "uncheck"):
                self._last_interactive = time.time()
            self._actions.append(action)

    def _record_navigate(self, url: str, force: bool = False) -> None:
        """Record a navigation unless it was caused by a recorded action."""
        url = (url or "").strip()
        if not url or url.startswith("about:"):
            return
        with self._lock:
            if self._status not in (STATUS_STARTING, STATUS_RECORDING):
                return  # paused / stopped / closed: drop
            # Deduplicate the forced start-URL navigation (the page also
            # fires framenavigated for the same URL).
            if (
                self._actions
                and self._actions[-1].kind == "navigate"
                and self._actions[-1].page_url == url
            ):
                return
            if (
                not force
                and time.time() - self._last_interactive < NAV_GRACE_SECONDS
            ):
                return  # implied by the click/submit we already recorded
        self._record(
            CapturedAction(
                action_id=new_id("cap_"),
                kind="navigate",
                page_url=url,
                timestamp=datetime.now().isoformat(timespec="milliseconds"),
            )
        )

    def _on_payload(self, _source: Any, payload: Any) -> None:
        """Binding callback: one DOM event from the teaching browser."""
        if not isinstance(payload, dict):
            return
        kind = str(payload.get("kind") or "")
        if kind not in CAPTURED_KINDS:
            self._warn(f"Unsupported browser event ignored: {kind or 'unknown'}")
            return

        sensitive = bool(payload.get("sensitive")) or _looks_sensitive(payload)
        raw_value = str(payload.get("value") or "")
        value, value_recorded, note = "", False, ""
        if sensitive:
            note = "Sensitive field - the value is never recorded."
        elif raw_value:
            if self._record_values:
                value, value_recorded = raw_value, True
            else:
                note = ("Value withheld - enable 'record input values' or "
                        "enter it during review.")
        action = CapturedAction(
            action_id=new_id("cap_"),
            kind=kind,
            page_url=str(payload.get("url") or ""),
            timestamp=datetime.now().isoformat(timespec="milliseconds"),
            role=str(payload.get("role") or ""),
            accessible_name=str(payload.get("accessible_name") or ""),
            label=str(payload.get("label") or ""),
            placeholder=str(payload.get("placeholder") or ""),
            name_attr=str(payload.get("name_attr") or ""),
            element_id=str(payload.get("element_id") or ""),
            testid=str(payload.get("testid") or ""),
            input_type=str(payload.get("input_type") or ""),
            tag=str(payload.get("tag") or ""),
            text=str(payload.get("text") or ""),
            value=value,
            checked=payload.get("checked"),
            sensitive=sensitive,
            value_recorded=value_recorded,
            target_blank=bool(payload.get("target_blank")),
            selector_count=int(payload.get("selector_count") or 1),
            has_submitter=(bool(payload.get("has_submitter"))
                           if kind == "submit" else None),
            warning=note,
        )
        if kind == "submit" and not payload.get("has_submitter"):
            action.warning = (
                (action.warning + " ") if action.warning else ""
            ) + ("Form submitted without a submit button (e.g. Enter key) - "
                 "add the triggering click manually.")
        if action.target_blank:
            action.warning = (
                (action.warning + " ") if action.warning else ""
            ) + "Link opens a new tab (target=_blank) - review this step."
        self._record(action)


    # ------------------------------------------------------------------
    # Review edits (from the UI thread)
    # ------------------------------------------------------------------
    def update_action(self, action_id: str, annotation: Optional[str] = None,
                      value: Optional[str] = None,
                      accessible_name: Optional[str] = None) -> None:
        """Edit a captured action's annotation/value/accessible name."""
        with self._lock:
            action = next((a for a in self._actions if a.action_id == action_id), None)
            if action is None:
                raise ValueError("Captured action not found.")
            if value is not None and action.sensitive:
                raise ValueError(
                    "Sensitive values are never recorded and cannot be set here."
                )
            if annotation is not None:
                action.annotation = annotation.strip()
            if value is not None:
                action.value = value
                action.value_recorded = bool(value)
            if accessible_name is not None:
                action.accessible_name = accessible_name.strip()

    def remove_action(self, action_id: str) -> bool:
        """Delete a captured action. Returns True when removed."""
        with self._lock:
            before = len(self._actions)
            self._actions = [a for a in self._actions if a.action_id != action_id]
            return len(self._actions) < before

    def move_action(self, action_id: str, delta: int) -> None:
        """Move a captured action up (-1) or down (+1) in the timeline."""
        with self._lock:
            index = next(
                (i for i, a in enumerate(self._actions) if a.action_id == action_id),
                None,
            )
            if index is None:
                raise ValueError("Captured action not found.")
            target = index + delta
            if target < 0 or target >= len(self._actions):
                raise ValueError("Cannot move action beyond the timeline ends.")
            item = self._actions.pop(index)
            self._actions.insert(target, item)


# Module-level singleton: survives Streamlit script reruns.
RECORDER_SERVICE = RecorderService()

