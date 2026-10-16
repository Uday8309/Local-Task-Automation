"""Windows desktop automation engine (Phase 4).

A separate, deliberately conservative engine that executes the desktop
actions declared in a workflow (pointer moves, clicks, typing, allowlisted
key presses, bounded waits, screenshots and window verification).

Safety design:

* PyAutoGUI is imported lazily and its built-in fail-safe (slam the mouse
  into the top-left corner to abort) is **never disabled**. Hitting the
  fail-safe raises ``pyautogui.FailSafeException`` which this engine
  reports as a normal stop.
* Every action checks the shared ``stop_event`` first, so the UI Stop
  button (or the fail-safe) aborts the run between actions; waits are
  interruptible and bounded.
* Keyboard input is restricted to an explicit key allowlist; arbitrary key
  codes, Win/Meta modifiers and system combos (Ctrl+Alt+Delete, Alt+F4...)
  are rejected by the validator *and* re-checked here.
* The engine never runs shell commands, PowerShell or arbitrary Python,
  and never touches password managers or secure desktops.
* Coordinates are validated against the real screen size at execution
  time: if the configured position falls outside the current display
  (e.g. after a resolution or scaling change) the run stops and asks the
  user to review the workflow instead of clicking blindly.
"""

from __future__ import annotations

import threading
import time
from pathlib import Path
from typing import Any, List, Tuple

from .settings_store import Settings

# Upper bounds enforced by the validator AND re-checked here.
MAX_WAIT_SECONDS = 30
MAX_TYPE_LENGTH = 2000
MAX_COORDINATE = 10000  # sanity bound; the live screen size is checked too.

# Keys a desktop step may press (single keys or as the final key of a
# modifier combination). Case-insensitive.
ALLOWED_KEYS = (
    "enter", "tab", "esc", "escape", "space", "backspace", "delete",
    "up", "down", "left", "right", "home", "end", "pageup", "pagedown",
    "insert", "plus", "minus",
    *[f"f{i}" for i in range(1, 13)],
    *list("abcdefghijklmnopqrstuvwxyz0123456789"),
)

# Modifiers allowed in a key combination (never Win/Meta: system shortcuts
# and the Run dialog are deliberately out of reach).
ALLOWED_MODIFIERS = ("ctrl", "alt", "shift")

# Explicitly denied combinations, even if every part is allowlisted.
DENIED_COMBINATIONS = (
    "ctrl+alt+delete",   # secure attention sequence / Task Manager
    "alt+f4",            # closing applications is a destructive action
    "ctrl+shift+esc",    # Task Manager
    "alt+space",         # window system menu
    "ctrl+alt+home",
)


class DesktopEngineError(Exception):
    """Raised when a desktop action fails (out of bounds, rejected key...)."""


class DesktopStopped(Exception):
    """Raised inside the engine when the user requested cancellation."""


def parse_coordinates(target: str) -> Tuple[int, int]:
    """Parse a ``"x,y"`` coordinate string. Raises DesktopEngineError."""
    raw = (target or "").strip()
    if not raw:
        raise DesktopEngineError("Coordinate step has no 'x,y' target.")
    parts = raw.replace(" ", "").split(",")
    if len(parts) != 2:
        raise DesktopEngineError(
            f"Coordinate target must look like 'x,y' (got '{target}').")
    try:
        x, y = int(parts[0]), int(parts[1])
    except ValueError:
        raise DesktopEngineError(
            f"Coordinates must be whole numbers (got '{target}').") from None
    if not (0 <= x <= MAX_COORDINATE and 0 <= y <= MAX_COORDINATE):
        raise DesktopEngineError(
            f"Coordinates ({x},{y}) are outside the allowed range "
            f"0..{MAX_COORDINATE}.")
    return x, y


def validate_key_combination(value: str) -> Tuple[bool, str]:
    """Validate a key / key combination against the allowlist.

    Accepted forms: ``enter``, ``a``, ``ctrl+c``, ``shift+f10``.
    Returns (ok, reason).
    """
    raw = (value or "").strip().lower()
    if not raw:
        return False, "desktop_press requires a key (e.g. 'enter' or 'ctrl+c')."
    if " " in raw:
        return False, "Key combination must not contain spaces (use '+')."
    parts = raw.split("+")
    if len(parts) > 3:
        return False, "Key combination has too many parts."
    *modifiers, key = parts
    if not key:
        return False, "Key combination ends with '+' - no key given."
    if len(set(modifiers)) != len(modifiers):
        return False, "Key combination repeats a modifier."
    for mod in modifiers:
        if mod not in ALLOWED_MODIFIERS:
            return False, (
                f"Modifier '{mod}' is not allowed "
                f"(allowed: {', '.join(ALLOWED_MODIFIERS)}).")
    if key not in ALLOWED_KEYS:
        return False, f"Key '{key}' is not in the key allowlist."
    normalized = "+".join([*modifiers, key])
    if normalized in DENIED_COMBINATIONS:
        return False, f"Key combination '{normalized}' is blocked for safety."
    return True, ""


def split_key_combination(value: str) -> List[str]:
    """Return a validated combination as ['ctrl', 'c'] for pyautogui."""
    return (value or "").strip().lower().split("+")


class DesktopEngine:
    """Executes the desktop actions of a workflow via PyAutoGUI.

    ``gui`` may be replaced in tests with a fake that mimics the small
    PyAutoGUI surface used here - unit tests never move the real mouse.
    """

    def __init__(self, settings: Settings, stop_event: threading.Event,
                 execution_id: str = "exec", gui: Any = None) -> None:
        self.settings = settings
        self.stop_event = stop_event
        self.execution_id = execution_id
        self._gui = gui
        self.screenshots: List[str] = []

    # ------------------------------------------------------------------
    # Lifecycle
    # ------------------------------------------------------------------
    def start(self) -> None:
        """Load PyAutoGUI if not injected. Fail-safe stays enabled."""
        if self._gui is None:
            import pyautogui  # local import: not needed when a fake is used
            self._gui = pyautogui
        # Deliberately NEVER set FAILSAFE - the corner slam-to-abort is a
        # required safety property (documented in README).
        if getattr(self._gui, "FAILSAFE", True) is False:
            raise DesktopEngineError(
                "Refusing to run: PyAutoGUI fail-safe is disabled.")

    def close(self) -> None:
        """Release resources (the engine holds no persistent handles)."""
        self._gui = None

    @property
    def gui(self) -> Any:
        if self._gui is None:
            raise DesktopEngineError("Desktop engine is not running.")
        return self._gui

    def _check_stop(self) -> None:
        if self.stop_event.is_set():
            raise DesktopStopped("Execution stopped by user.")

    # ------------------------------------------------------------------
    # Screen helpers
    # ------------------------------------------------------------------
    def screen_size(self) -> Tuple[int, int]:
        """Return (width, height) of the primary display."""
        size = self.gui.size()
        return int(size[0]), int(size[1])

    def _resolve(self, target: str) -> Tuple[int, int]:
        """Parse coordinates and verify they fit the live screen."""
        x, y = parse_coordinates(target)
        width, height = self.screen_size()
        if x >= width or y >= height:
            raise DesktopEngineError(
                f"Target ({x},{y}) is outside the current screen "
                f"({width}x{height}). Coordinates are not stable across "
                "resolutions/scaling - review the workflow before rerunning.")
        return x, y

    # ------------------------------------------------------------------
    # Actions
    # ------------------------------------------------------------------
    def move_to(self, target: str, duration: float = 0.25) -> None:
        self._check_stop()
        x, y = self._resolve(target)
        self.gui.moveTo(x, y, duration=min(max(duration, 0.0), 2.0))

    def click(self, target: str, button: str = "left") -> None:
        self._check_stop()
        x, y = self._resolve(target)
        self.gui.click(x=x, y=y, button=button)

    def double_click(self, target: str) -> None:
        self._check_stop()
        x, y = self._resolve(target)
        self.gui.doubleClick(x=x, y=y)

    def type_text(self, text: str) -> None:
        self._check_stop()
        if not text:
            raise DesktopEngineError("desktop_type has no text to type.")
        if len(text) > MAX_TYPE_LENGTH:
            raise DesktopEngineError(
                f"Text is too long ({len(text)} > {MAX_TYPE_LENGTH} chars).")
        self.gui.write(text, interval=0.02)

    def press(self, combination: str) -> None:
        self._check_stop()
        ok, reason = validate_key_combination(combination)
        if not ok:
            raise DesktopEngineError(reason)
        keys = split_key_combination(combination)
        if len(keys) == 1:
            self.gui.press(keys[0])
        else:
            self.gui.hotkey(*keys)

    def wait(self, seconds: float) -> None:
        """Sleep up to *seconds*, waking immediately on Stop."""
        if seconds > MAX_WAIT_SECONDS:
            raise DesktopEngineError(
                f"Wait of {seconds}s exceeds the {MAX_WAIT_SECONDS}s bound.")
        deadline = time.monotonic() + seconds
        while True:
            self._check_stop()
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return
            if self.stop_event.wait(min(remaining, 0.1)):
                raise DesktopStopped("Execution stopped by user.")

    def screenshot(self, name: str = "desktop") -> str:
        """Capture the screen into the settings screenshots directory."""
        self._check_stop()
        safe = ("".join(ch for ch in (name or "desktop")
                        if ch.isalnum() or ch in "-_ ")[:60].strip()
                or "desktop")
        folder = Path(self.settings.screenshots_dir)
        folder.mkdir(parents=True, exist_ok=True)
        stamp = time.strftime("%Y%m%d_%H%M%S")
        path = folder / f"desktop_{safe}_{stamp}.png"
        image = self.gui.screenshot()
        image.save(str(path))
        self.screenshots.append(str(path))
        return str(path)

    def verify_window(self, title_fragment: str) -> bool:
        """True when a visible window whose title contains the fragment exists.

        Uses PyGetWindow when available; when the library cannot answer
        reliably the run stops with a clear error instead of guessing.
        """
        self._check_stop()
        fragment = (title_fragment or "").strip()
        if not fragment:
            raise DesktopEngineError(
                "desktop_verify_window requires a window title fragment.")
        try:
            import pygetwindow
        except Exception as exc:  # noqa: BLE001 - optional dependency
            raise DesktopEngineError(
                "Window verification needs the 'pygetwindow' library, which "
                f"is unavailable in this environment ({exc}). Configure the "
                "step differently or install it.") from exc
        try:
            windows = pygetwindow.getWindowsWithTitle(fragment)
        except Exception as exc:  # noqa: BLE001 - platform dependent
            raise DesktopEngineError(
                f"Could not query windows reliably: {exc}") from exc
        for window in windows:
            try:
                if not window.isMinimized:
                    return True
            except Exception:  # noqa: BLE001 - be conservative
                continue
        return False


