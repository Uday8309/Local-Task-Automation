"""Execution logging.

Every execution gets its own log file under ``<data_dir>/logs``. Log lines
are also kept in memory so the Execution Monitor can display them live.
Credentials and sensitive form values must never be logged - the runner
passes only step descriptions and error messages here.
"""

from __future__ import annotations

import logging
import threading
from datetime import datetime
from pathlib import Path
from typing import List, Optional


class ExecutionLogger:
    """Thread-safe logger that writes to a file and keeps lines in memory."""

    def __init__(self, execution_id: str, logs_dir: Path, level: str = "INFO",
                 save_to_file: bool = True) -> None:
        """Create a logger for one execution."""
        self.execution_id = execution_id
        self.logs_dir = Path(logs_dir)
        self.save_to_file = save_to_file
        self._lines: List[str] = []
        self._lock = threading.Lock()
        # Optional callback invoked with each formatted line (live UI feed).
        self.on_line: Optional[callable] = None

        self.logger = logging.getLogger(f"lta.execution.{execution_id}")
        self.logger.setLevel(getattr(logging, level.upper(), logging.INFO))
        self.logger.propagate = False
        self.logger.handlers.clear()

        formatter = logging.Formatter("%(asctime)s [%(levelname)s] %(message)s")
        if save_to_file:
            self.logs_dir.mkdir(parents=True, exist_ok=True)
            stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
            self.log_file = self.logs_dir / f"exec_{stamp}_{execution_id}.log"
            handler = logging.FileHandler(self.log_file, encoding="utf-8")
            handler.setFormatter(formatter)
            self.logger.addHandler(handler)
        else:
            self.log_file = None

        stream_handler = _MemoryHandler(self)
        stream_handler.setFormatter(formatter)
        self.logger.addHandler(stream_handler)

    def _append(self, line: str) -> None:
        """Store a formatted line for the UI."""
        with self._lock:
            self._lines.append(line)
            if len(self._lines) > 2000:
                del self._lines[:500]
        if self.on_line is not None:
            try:
                self.on_line(line)
            except Exception:  # noqa: BLE001 - UI feed must never break logging
                pass

    def info(self, message: str, **context) -> None:
        """Log an info message with optional context fields."""
        self._log(logging.INFO, message, context)

    def warning(self, message: str, **context) -> None:
        """Log a warning message with optional context fields."""
        self._log(logging.WARNING, message, context)

    def error(self, message: str, **context) -> None:
        """Log an error message with optional context fields."""
        self._log(logging.ERROR, message, context)

    def _log(self, level: int, message: str, context: dict) -> None:
        """Format and emit a log record, masking sensitive values."""
        if context:
            safe = {k: _mask_secret(k, v) for k, v in context.items()}
            message = f"{message} | " + " ".join(f"{k}={v}" for k, v in safe.items())
        self.logger.log(level, redact(message))

    def get_lines(self) -> List[str]:
        """Return a copy of the in-memory log lines."""
        with self._lock:
            return list(self._lines)

    def close(self) -> None:
        """Flush and remove every handler, releasing file handles.

        Safe to call more than once (the runner calls it in its finally
        block, so per-run file handles are always released on Windows).
        """
        for handler in list(self.logger.handlers):
            try:
                handler.flush()
                handler.close()
            except Exception:  # noqa: BLE001 - closing must not raise
                pass
            self.logger.removeHandler(handler)


class _MemoryHandler(logging.Handler):
    """Feeds formatted records back into the ExecutionLogger memory buffer."""

    def __init__(self, owner: "ExecutionLogger") -> None:
        super().__init__()
        self.owner = owner

    def emit(self, record: logging.LogRecord) -> None:
        try:
            self.owner._append(self.format(record))
        except Exception:  # noqa: BLE001 - logging must never crash the runner
            pass


_SENSITIVE_KEYS = ("password", "passwd", "secret", "token", "credential", "value")


def _mask_secret(key: str, value: object) -> object:
    """Mask context values whose key looks sensitive."""
    lowered = key.lower()
    if any(s in lowered for s in _SENSITIVE_KEYS) and value not in ("", None):
        return "****"
    return value


def redact(text: str) -> str:
    """Best-effort redaction of password-like content in free text."""
    import re

    return re.sub(
        r"(?i)(password|passwd|secret|token|api[_-]?key)\s*[=:]\s*\S+",
        r"\1=****",
        text,
    )
