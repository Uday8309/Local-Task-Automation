"""Local settings store.

Settings live in YAML inside the application data directory. The data
directory defaults to ``<project>/.app_data`` and can be overridden with the
``LTA_DATA_DIR`` environment variable. Defaults come from
``config/settings.yaml``.
"""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, List

import yaml

PROJECT_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_CONFIG = PROJECT_ROOT / "config" / "settings.yaml"


def get_data_dir() -> Path:
    """Return the application data directory, creating it if needed."""
    env = os.environ.get("LTA_DATA_DIR", "").strip()
    path = Path(env).expanduser() if env else PROJECT_ROOT / ".app_data"
    path.mkdir(parents=True, exist_ok=True)
    return path


@dataclass
class Settings:
    """Runtime configuration for the application."""

    # Browser
    browser_engine: str = "chromium"
    headless: bool = False
    user_data_dir: str = ""

    # Timezone for schedules and displayed times: "local" or an IANA name.
    timezone: str = "local"

    # Execution
    timeout_seconds: int = 30
    workflow_timeout_seconds: int = 600
    retry_count: int = 2
    download_dir: str = ""

    # Logging
    save_logs: bool = True
    capture_screenshots: bool = True
    log_level: str = "INFO"

    # Optional Ollama (never required)
    ollama_enabled: bool = False
    ollama_endpoint: str = "http://localhost:11434"
    ollama_model: str = "llama3.2"

    # Security
    max_upload_bytes: int = 1_048_576
    allowed_upload_types: List[str] = field(
        default_factory=lambda: [".txt", ".md", ".markdown", ".yaml", ".yml"]
    )
    allowed_directories: List[str] = field(default_factory=list)

    def to_dict(self) -> Dict[str, Any]:
        """Serialize settings to a plain dictionary."""
        return {
            "app": {
                "timezone": self.timezone,
            },
            "browser": {
                "engine": self.browser_engine,
                "headless": self.headless,
                "user_data_dir": self.user_data_dir,
            },
            "execution": {
                "timeout_seconds": self.timeout_seconds,
                "workflow_timeout_seconds": self.workflow_timeout_seconds,
                "retry_count": self.retry_count,
                "download_dir": self.download_dir,
            },
            "logging": {
                "save_logs": self.save_logs,
                "capture_screenshots": self.capture_screenshots,
                "log_level": self.log_level,
            },
            "ollama": {
                "enabled": self.ollama_enabled,
                "endpoint": self.ollama_endpoint,
                "model": self.ollama_model,
            },
            "security": {
                "max_upload_bytes": self.max_upload_bytes,
                "allowed_upload_types": self.allowed_upload_types,
                "allowed_directories": self.allowed_directories,
            },
        }

    # -- derived paths ----------------------------------------------------
    @property
    def data_dir(self) -> Path:
        """Application data directory."""
        return get_data_dir()

    @property
    def download_path(self) -> Path:
        """Resolved download directory."""
        if self.download_dir:
            return Path(self.download_dir).expanduser()
        return self.data_dir / "downloads"

    @property
    def profile_path(self) -> Path:
        """Resolved browser profile directory."""
        if self.user_data_dir:
            return Path(self.user_data_dir).expanduser()
        return self.data_dir / "browser_profile"

    @property
    def logs_dir(self) -> Path:
        """Directory for execution logs."""
        return self.data_dir / "logs"

    @property
    def screenshots_dir(self) -> Path:
        """Directory for screenshots."""
        return self.data_dir / "screenshots"

    @property
    def workflows_dir(self) -> Path:
        """Directory for workflow YAML files."""
        return self.data_dir / "workflows"

    @property
    def db_path(self) -> Path:
        """SQLite database path."""
        return self.data_dir / "automation.db"

    def resolved_allowed_directories(self) -> List[Path]:
        """Directories where file operations are permitted."""
        roots = [self.download_path, self.data_dir]
        for extra in self.allowed_directories:
            if extra:
                roots.append(Path(extra).expanduser())
        resolved: List[Path] = []
        for r in roots:
            try:
                resolved.append(r.resolve())
            except OSError:
                resolved.append(r)
        return resolved

    def ensure_dirs(self) -> None:
        """Create all managed directories."""
        for path in (
            self.data_dir,
            self.download_path,
            self.logs_dir,
            self.screenshots_dir,
            self.workflows_dir,
            self.profile_path,
        ):
            path.mkdir(parents=True, exist_ok=True)


def _deep_merge(base: Dict[str, Any], override: Dict[str, Any]) -> Dict[str, Any]:
    """Merge override into base recursively and return a new dict."""
    merged = dict(base)
    for key, value in (override or {}).items():
        if isinstance(value, dict) and isinstance(merged.get(key), dict):
            merged[key] = _deep_merge(merged[key], value)
        else:
            merged[key] = value
    return merged



def _from_dict(data: Dict[str, Any]) -> Settings:
    """Build Settings from a nested dictionary."""
    app_cfg = data.get("app") or {}
    browser = data.get("browser") or {}
    execution = data.get("execution") or {}
    logging_cfg = data.get("logging") or {}
    ollama = data.get("ollama") or {}
    security = data.get("security") or {}
    retry = execution.get("retry_count")
    return Settings(
        timezone=str(app_cfg.get("timezone") or "local"),
        browser_engine=str(browser.get("engine") or "chromium"),
        headless=bool(browser.get("headless", False)),
        user_data_dir=str(browser.get("user_data_dir") or ""),
        timeout_seconds=int(execution.get("timeout_seconds") or 30),
        workflow_timeout_seconds=int(execution.get("workflow_timeout_seconds") or 600),
        retry_count=int(retry if retry is not None else 2),
        download_dir=str(execution.get("download_dir") or ""),
        save_logs=bool(logging_cfg.get("save_logs", True)),
        capture_screenshots=bool(logging_cfg.get("capture_screenshots", True)),
        log_level=str(logging_cfg.get("log_level") or "INFO"),
        ollama_enabled=bool(ollama.get("enabled", False)),
        ollama_endpoint=str(ollama.get("endpoint") or "http://localhost:11434"),
        ollama_model=str(ollama.get("model") or "llama3.2"),
        max_upload_bytes=int(security.get("max_upload_bytes") or 1_048_576),
        allowed_upload_types=list(
            security.get("allowed_upload_types")
            or [".txt", ".md", ".markdown", ".yaml", ".yml"]
        ),
        allowed_directories=list(security.get("allowed_directories") or []),
    )


def load_settings() -> Settings:
    """Load settings: built-in defaults <- config/settings.yaml <- data dir."""
    defaults: Dict[str, Any] = {}
    if DEFAULT_CONFIG.exists():
        defaults = yaml.safe_load(DEFAULT_CONFIG.read_text(encoding="utf-8")) or {}
    user_path = get_data_dir() / "settings.yaml"
    user_cfg: Dict[str, Any] = {}
    if user_path.exists():
        user_cfg = yaml.safe_load(user_path.read_text(encoding="utf-8")) or {}
    settings = _from_dict(_deep_merge(defaults, user_cfg))
    settings.ensure_dirs()
    return settings


def save_settings(settings: Settings) -> Path:
    """Persist settings to the data directory and return the file path."""
    settings.ensure_dirs()
    path = get_data_dir() / "settings.yaml"
    path.write_text(
        yaml.safe_dump(settings.to_dict(), sort_keys=False, allow_unicode=True),
        encoding="utf-8",
    )
    return path

