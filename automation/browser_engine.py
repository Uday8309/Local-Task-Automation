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
import logging
import os
import shutil
import tempfile
import threading
import time
from pathlib import Path, PureWindowsPath
from typing import Any, Dict, Optional

from .settings_store import Settings
from .validator import sanitize_path_string, validate_url


class BrowserEngineError(Exception):
    """Raised when a browser action fails (timeout, missing element, ...)."""


class EngineStopped(Exception):
    """Raised inside the engine when the user requested cancellation."""


_ROLE_RE = re.compile(r"^role=(?P<role>\w+)(?:\[name=(?P<name>.+)\])?$", re.DOTALL)


class BrowserEngine:
    """Executes browser actions for WorkflowRunner with Playwright.

    Approval is a workflow concern and is enforced by WorkflowRunner before
    dispatch. This low-level engine is not exposed as an application run path
    and deliberately does not maintain its own approval state.
    """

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
        try:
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
        except Exception:
            self.close()
            raise

    def _on_download(self, download: Any) -> None:
        """Remember the most recent download triggered on the page."""
        self._pending_download = {"download": download, "at": time.time()}

    def close(self) -> None:
        """Close resources once, reporting failures without masking shutdown."""
        context, playwright = self._context, self._playwright
        self._context = None
        self._playwright = None
        self._page = None
        for resource, action, closer in (
            ("browser context", "close", context),
            ("Playwright driver", "stop", playwright),
        ):
            if closer is None:
                continue
            try:
                getattr(closer, action)()
            except Exception:  # noqa: BLE001 - cleanup must not mask result
                logging.getLogger(__name__).exception(
                    "%s cleanup failed for execution %s",
                    resource, self.execution_id,
                )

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

        target = sanitize_path_string(destination)
        if "\x00" in target:
            raise BrowserEngineError(
                "Invalid or unpermitted download destination: null byte in path."
            )
        filename = str(getattr(download, "suggested_filename", "") or "")
        if (
            not filename
            or filename in (".", "..")
            or Path(filename).name != filename
            or PureWindowsPath(filename).name != filename
        ):
            raise BrowserEngineError("Download has an invalid suggested filename.")

        # Treat the destination as an explicit file path only when it ends
        # with an extension that starts with a letter - dotted folder names
        # like "reports.2026" must stay folders (regression from audit E-5).
        is_file = bool(re.search(r"\.[A-Za-z][A-Za-z0-9]{0,9}$", target or ""))

        try:
            allowed_roots = tuple(
                Path(root).expanduser().resolve()
                for root in self.settings.resolved_allowed_directories()
            )
            if not allowed_roots:
                raise BrowserEngineError(
                    "No permitted directories are configured for downloads."
                )

            base = Path(self.settings.download_path).expanduser().resolve()
            candidate = Path(target).expanduser() if target else base
            if not candidate.is_absolute():
                candidate = base / candidate
            resolved = candidate.resolve()
            requested_path = resolved if is_file else resolved / filename
            self._require_allowed_download_path(requested_path, allowed_roots)

            parent = requested_path.parent
            parent.mkdir(parents=True, exist_ok=True)
            # Resolve again after creating parents so existing symlinks and
            # reparse points are accounted for before writing any download.
            parent = parent.resolve()
            self._require_allowed_download_path(parent, allowed_roots)
            final_path = (parent / requested_path.name).resolve()
            self._require_allowed_download_path(final_path, allowed_roots)
            if final_path.exists() and final_path.is_dir():
                raise BrowserEngineError(
                    f"Download destination is a directory: {final_path}"
                )
        except BrowserEngineError:
            raise
        except (OSError, RuntimeError, TypeError, ValueError) as exc:
            raise BrowserEngineError(
                f"Invalid or unpermitted download destination: {_short(exc)}"
            ) from exc

        staging_dir = None
        try:
            # Stage beside the destination, then atomically replace the final
            # file. A failed save never leaves a partial file at final_path.
            staging_dir = Path(tempfile.mkdtemp(
                prefix=".lta-download-", dir=str(parent)
            )).resolve()
            self._require_allowed_download_path(staging_dir, allowed_roots)
            staging_path = staging_dir / final_path.name
            self._require_allowed_download_path(staging_path, allowed_roots)
            download.save_as(str(staging_path))
            if not staging_path.is_file():
                raise BrowserEngineError(
                    f"Download verification failed: {staging_path} not found."
                )

            # Recheck immediately before the final filesystem operation.
            current_parent = final_path.parent.resolve()
            self._require_allowed_download_path(current_parent, allowed_roots)
            if current_parent != parent:
                raise BrowserEngineError(
                    "Download destination changed during the save operation."
                )
            current_final = (current_parent / final_path.name).resolve()
            self._require_allowed_download_path(current_final, allowed_roots)
            os.replace(staging_path, current_final)
            final_path = current_final
        except Exception as exc:  # noqa: BLE001
            if isinstance(exc, BrowserEngineError):
                raise
            raise BrowserEngineError(f"Could not save download: {_short(exc)}") from exc
        finally:
            if staging_dir is not None:
                try:
                    shutil.rmtree(staging_dir)
                except OSError:
                    logging.getLogger(__name__).exception(
                        "Could not remove temporary download directory %s "
                        "for execution %s",
                        staging_dir, self.execution_id,
                    )
        if not final_path.is_file():
            raise BrowserEngineError(
                f"Download verification failed: {final_path} not found."
            )
        return str(final_path)

    @staticmethod
    def _require_allowed_download_path(path: Path, allowed_roots) -> None:
        """Reject a canonical path outside all configured allowed roots."""
        resolved = Path(path).resolve()
        if not any(
            resolved == root or resolved.is_relative_to(root)
            for root in allowed_roots
        ):
            raise BrowserEngineError(
                f"Download destination is outside permitted directories: {resolved}"
            )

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

