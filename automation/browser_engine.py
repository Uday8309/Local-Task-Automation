"""Playwright browser automation engine.

A reusable, separate engine that executes browser actions declared in a
workflow. It launches a visible Chromium window by default, locates elements
by accessible roles / labels / placeholders (never by pixel coordinates),
handles timeouts, and cleans up all browser resources when done.

The engine never extracts cookies, passwords or session tokens, and never
bypasses authentication, CAPTCHAs or MFA.
"""

from __future__ import annotations

import re
import threading
import time
from pathlib import Path
from typing import Any, Dict, Optional

from .settings_store import Settings
from .validator import validate_url


class BrowserEngineError(Exception):
    """Raised when a browser action fails (timeout, missing element, ...)."""


class EngineStopped(Exception):
    """Raised inside the engine when the user requested cancellation."""


_ROLE_RE = re.compile(r"^role=(?P<role>\w+)(?:\[name=(?P<name>.+)\])?$", re.DOTALL)


class BrowserEngine:
    """Executes the browser actions of a workflow with Playwright."""

    def __init__(self, settings: Settings, stop_event: threading.Event,
                 execution_id: str = "exec") -> None:
        """Create an engine bound to the given settings and stop flag."""
        self.settings = settings
        self.stop_event = stop_event
        self.execution_id = execution_id
        self._playwright = None
        self._context = None
        self._page = None
        self._pending_download: Dict[str, Any] = {}
        self.extracted: Dict[str, str] = {}
        self.screenshots: list[str] = []
        self.default_timeout_ms = int(settings.timeout_seconds * 1000)

    # ------------------------------------------------------------------
    # Lifecycle
    # ------------------------------------------------------------------
    def start(self) -> None:
        """Launch the browser with a managed persistent profile."""
        from playwright.sync_api import sync_playwright

        engine_name = (self.settings.browser_engine or "chromium").lower()
        if engine_name not in ("chromium", "firefox", "webkit"):
            engine_name = "chromium"
        self._playwright = sync_playwright().start()
        browser_type = getattr(self._playwright, engine_name)
        profile = self.settings.profile_path
        profile.mkdir(parents=True, exist_ok=True)
        download_dir = self.settings.download_path
        download_dir.mkdir(parents=True, exist_ok=True)
        self._context = browser_type.launch_persistent_context(
            str(profile),
            headless=bool(self.settings.headless),
            accept_downloads=True,
            viewport={"width": 1280, "height": 900},
        )
        if self._context.pages:
            self._page = self._context.pages[0]
        else:
            self._page = self._context.new_page()
        self._page.on("download", self._on_download)
        self._page.set_default_timeout(self.default_timeout_ms)

    def _on_download(self, download: Any) -> None:
        """Remember the most recent download triggered on the page."""
        self._pending_download = {"download": download, "at": time.time()}

    def close(self) -> None:
        """Close the browser and Playwright resources (never raises)."""
        for closer in (self._context, self._playwright):
            if closer is None:
                continue
            try:
                if closer is self._context:
                    closer.close()
                else:
                    closer.stop()
            except Exception:  # noqa: BLE001 - cleanup must not raise
                pass
        self._context = None
        self._playwright = None
        self._page = None

    @property
    def page(self):
        """The current page, or raise when the engine is not running."""
        if self._page is None:
            raise BrowserEngineError("Browser is not running.")
        return self._page

    def _check_stop(self) -> None:
        """Abort early when the user pressed Stop."""
        if self.stop_event.is_set():
            raise EngineStopped("Execution stopped by user.")

    # ------------------------------------------------------------------
    # Locator resolution
    # ------------------------------------------------------------------
    def locator(self, target: str):
        """Resolve a locator string to a Playwright Locator.

        Supported syntax: ``role=button[name="Save"]``, ``text=Download``,
        ``label=Email``, ``placeholder=Search``, ``testid=submit``,
        ``name=username``, ``css=#main`` (or a bare CSS selector).
        """
        target = (target or "").strip()
        if not target:
            raise BrowserEngineError("Empty target selector.")
        page = self.page

        if target.startswith("role="):
            match = _ROLE_RE.match(target)
            if not match:
                raise BrowserEngineError(f"Invalid role selector: {target}")
            role = match.group("role")
            name = match.group("name") or ""
            if name:
                name = name.strip().strip("\"'")
                return page.get_by_role(role, name=name)
            return page.get_by_role(role)

        for prefix, getter in (
            ("text=", "get_by_text"),
            ("label=", "get_by_label"),
            ("placeholder=", "get_by_placeholder"),
            ("testid=", "get_by_test_id"),
            ("name=", "get_by_name"),
        ):
            if target.startswith(prefix):
                value = target[len(prefix):].strip().strip("\"'")
                if not value:
                    raise BrowserEngineError(f"Selector '{prefix}' has no value.")
                return getattr(page, getter)(value)

        css = target[4:] if target.startswith("css=") else target
        return page.locator(css)

    # ------------------------------------------------------------------
    # Browser actions (one per workflow action)
    # ------------------------------------------------------------------
    def open_url(self, url: str, timeout_ms: int) -> str:
        """Navigate to an http(s) URL and wait for the page to load."""
        self._check_stop()
        ok, reason = validate_url(url)
        if not ok:
            raise BrowserEngineError(reason)
        try:
            self.page.goto(url, timeout=timeout_ms, wait_until="domcontentloaded")
        except Exception as exc:  # noqa: BLE001 - converted to engine error
            raise BrowserEngineError(f"Failed to open {url}: {_short(exc)}") from exc
        return self.page.url

    def click(self, target: str, timeout_ms: int) -> None:
        """Click an element located by role/label/selector."""
        self._check_stop()
        loc = self.locator(target)
        try:
            loc.first.click(timeout=timeout_ms)
        except Exception as exc:  # noqa: BLE001
            raise BrowserEngineError(f"Cannot click '{target}': {_short(exc)}") from exc

    def fill(self, target: str, value: str, timeout_ms: int) -> None:
        """Fill a form field. The value is never written to the logs."""
        self._check_stop()
        loc = self.locator(target)
        try:
            loc.first.fill(value, timeout=timeout_ms)
        except Exception as exc:  # noqa: BLE001
            raise BrowserEngineError(f"Cannot fill '{target}': {_short(exc)}") from exc

    def select_option(self, target: str, value: str, timeout_ms: int) -> None:
        """Select an option in a <select> element by value or label."""
        self._check_stop()
        loc = self.locator(target)
        try:
            loc.first.select_option(value, timeout=timeout_ms)
        except Exception as exc:  # noqa: BLE001
            # Fall back to selecting by visible label text.
            try:
                loc.first.select_option(label=value, timeout=timeout_ms)
                return
            except Exception:  # noqa: BLE001
                raise BrowserEngineError(
                    f"Cannot select '{value}' in '{target}': {_short(exc)}"
                ) from exc

    def check(self, target: str, timeout_ms: int, mark: bool = True) -> None:
        """Check or uncheck a checkbox."""
        self._check_stop()
        loc = self.locator(target)
        try:
            if mark:
                loc.first.check(timeout=timeout_ms)
            else:
                loc.first.uncheck(timeout=timeout_ms)
        except Exception as exc:  # noqa: BLE001
            raise BrowserEngineError(f"Cannot toggle '{target}': {_short(exc)}") from exc

    def wait_for_element(self, target: str, timeout_ms: int) -> None:
        """Wait until an element becomes attached/visible."""
        self._check_stop()
        loc = self.locator(target)
        try:
            loc.first.wait_for(state="visible", timeout=timeout_ms)
        except Exception as exc:  # noqa: BLE001
            raise BrowserEngineError(
                f"Element '{target}' did not appear within timeout: {_short(exc)}"
            ) from exc


    def wait_for_download(self, destination: str, timeout_ms: int) -> str:
        """Wait for a download to finish and save it to the target folder.

        *destination* is a folder (preferred) or an explicit file path.
        An empty destination falls back to the configured download folder.
        """
        self._check_stop()
        deadline = time.time() + timeout_ms / 1000
        record = None
        while time.time() < deadline:
            self._check_stop()
            if self._pending_download.get("download") is not None:
                record = self._pending_download
                break
            try:
                # NOTE: page.wait_for_timeout pumps the Playwright sync event
                # loop, so the 'download' callback can actually fire here.
                # time.sleep() would block event dispatch entirely.
                self.page.wait_for_timeout(250)
            except Exception:  # noqa: BLE001 - page may be closing
                time.sleep(0.25)
        if record is None:
            raise BrowserEngineError(
                "No download was detected before the timeout. "
                "Check that the previous click actually triggers a download."
            )
        download = record["download"]
        self._pending_download = {}
        try:
            failure = download.failure()
            if failure:
                raise BrowserEngineError(f"Download failed: {failure}")
        except BrowserEngineError:
            raise
        except Exception:  # noqa: BLE001 - failure() may raise on cancel
            pass

        target = (destination or "").strip().strip("\"'")
        base = Path(self.settings.download_path)
        if not target:
            out = base
        else:
            candidate = Path(target).expanduser()
            out = candidate if candidate.is_absolute() else base / target
        # Treat the destination as an explicit file path only when it ends
        # with an extension that starts with a letter - dotted folder names
        # like "reports.2026" must stay folders (regression from audit E-5).
        is_file = bool(re.search(r"\.[A-Za-z][A-Za-z0-9]{0,9}$", target or ""))
        if is_file:
            out.parent.mkdir(parents=True, exist_ok=True)
            final_path = out
        else:
            out.mkdir(parents=True, exist_ok=True)
            final_path = out / download.suggested_filename
        try:
            download.save_as(str(final_path))
        except Exception as exc:  # noqa: BLE001
            raise BrowserEngineError(f"Could not save download: {_short(exc)}") from exc
        if not final_path.exists():
            raise BrowserEngineError(f"Download verification failed: {final_path} not found.")
        return str(final_path)

    def take_screenshot(self, name: str = "") -> str:
        """Capture a screenshot of the current page and return its path."""
        self._check_stop()
        folder = self.settings.screenshots_dir
        folder.mkdir(parents=True, exist_ok=True)
        stamp = time.strftime("%Y%m%d_%H%M%S")
        clean = re.sub(r"[^A-Za-z0-9_.-]", "_", name or "shot")[:40]
        path = folder / f"{self.execution_id}_{stamp}_{clean}.png"
        try:
            self.page.screenshot(path=str(path), full_page=False)
        except Exception as exc:  # noqa: BLE001
            raise BrowserEngineError(f"Screenshot failed: {_short(exc)}") from exc
        self.screenshots.append(str(path))
        return str(path)

    def verify_text(self, text: str, timeout_ms: int) -> None:
        """Verify that the page shows the given text."""
        self._check_stop()
        if not text:
            raise BrowserEngineError("verify_text has no text to check.")
        deadline = time.time() + timeout_ms / 1000
        last_error = ""
        while time.time() < deadline:
            self._check_stop()
            try:
                if self.page.get_by_text(text, exact=False).first.is_visible():
                    return
            except Exception as exc:  # noqa: BLE001
                last_error = _short(exc)
            try:
                body = self.page.inner_text("body")
                if text.lower() in body.lower():
                    return
            except Exception as exc:  # noqa: BLE001
                last_error = _short(exc)
            time.sleep(0.5)
        raise BrowserEngineError(
            f"Text '{text}' was not found on the page within the timeout. {last_error}"
        )

    def verify_url(self, fragment: str, timeout_ms: int) -> None:
        """Verify that the current URL equals or contains *fragment*."""
        self._check_stop()
        if not fragment:
            raise BrowserEngineError("verify_url has no URL fragment to check.")
        deadline = time.time() + timeout_ms / 1000
        while time.time() < deadline:
            self._check_stop()
            current = self.page.url
            if fragment in current:
                return
            time.sleep(0.5)
        raise BrowserEngineError(
            f"URL mismatch: expected '{fragment}', current URL is '{self.page.url}'."
        )

    def extract_text(self, target: str, name: str = "", timeout_ms: int = 5000) -> str:
        """Extract visible text from an element and remember it by name."""
        self._check_stop()
        loc = self.locator(target)
        try:
            loc.first.wait_for(state="visible", timeout=timeout_ms)
            text = loc.first.inner_text(timeout=timeout_ms).strip()
        except Exception as exc:  # noqa: BLE001
            raise BrowserEngineError(f"Cannot extract from '{target}': {_short(exc)}") from exc
        key = name or target
        self.extracted[key] = text
        return text


def _short(exc: object, limit: int = 300) -> str:
    """Return a short, single-line error message."""
    message = str(exc).splitlines()[0] if str(exc) else exc.__class__.__name__
    return message[:limit]

