"""Local file operations engine.

All operations are restricted to explicitly permitted directories (the
configured download directory, the application data directory, and any
additional directories the user adds in Settings). Any path that escapes
those roots - including through ``..`` or symlinks - is rejected.
"""

from __future__ import annotations

import shutil
from pathlib import Path
from typing import List

from .validator import sanitize_path_string


class FileEngineError(Exception):
    """Raised when a file operation is invalid or not permitted."""


class FileEngine:
    """Executes the local file actions of a workflow, safely."""

    def __init__(self, allowed_roots: List[Path], default_root: Path) -> None:
        """Create an engine permitted to operate inside *allowed_roots*."""
        self.allowed_roots = [Path(r).resolve() for r in allowed_roots]
        self.default_root = Path(default_root).resolve()

    # ------------------------------------------------------------------
    # Path resolution / safety
    # ------------------------------------------------------------------
    def resolve(self, raw_path: str, must_exist: bool = False) -> Path:
        """Resolve *raw_path* inside the allowed roots.

        Relative paths are interpreted against the default root (the
        download directory). Raises FileEngineError when the resulting
        path escapes every allowed root.
        """
        text = sanitize_path_string(raw_path)
        if not text:
            raise FileEngineError("Empty path.")
        candidate = Path(text).expanduser()
        if not candidate.is_absolute():
            candidate = self.default_root / candidate
        try:
            resolved = candidate.resolve()
        except OSError as exc:
            raise FileEngineError(f"Cannot resolve path: {exc}") from exc

        permitted = any(
            resolved == root or resolved.is_relative_to(root)
            for root in self.allowed_roots
        )
        if not permitted:
            raise FileEngineError(
                f"Path '{text}' is outside the permitted directories. "
                "Add the folder in Settings if you trust it."
            )
        if must_exist and not resolved.exists():
            raise FileEngineError(f"Path does not exist: {resolved}")
        return resolved

    # ------------------------------------------------------------------
    # Actions
    # ------------------------------------------------------------------
    def create_folder(self, path: str) -> Path:
        """Create a folder (and parents) inside the permitted roots."""
        folder = self.resolve(path)
        folder.mkdir(parents=True, exist_ok=True)
        return folder

    def list_files(self, path: str) -> List[str]:
        """List files (non-recursive) inside a permitted folder."""
        folder = self.resolve(path, must_exist=True)
        if not folder.is_dir():
            raise FileEngineError(f"Not a folder: {folder}")
        return sorted(p.name for p in folder.iterdir())

    def copy_file(self, source: str, destination: str) -> Path:
        """Copy a file inside the permitted roots."""
        src = self.resolve(source, must_exist=True)
        if not src.is_file():
            raise FileEngineError(f"Not a file: {src}")
        dst = self.resolve(destination)
        dst.parent.mkdir(parents=True, exist_ok=True)
        if dst.is_dir():
            dst = dst / src.name
        shutil.copy2(src, dst)
        return dst

    def move_file(self, source: str, destination: str) -> Path:
        """Move a file inside the permitted roots."""
        src = self.resolve(source, must_exist=True)
        if not src.is_file():
            raise FileEngineError(f"Not a file: {src}")
        dst = self.resolve(destination)
        dst.parent.mkdir(parents=True, exist_ok=True)
        if dst.is_dir():
            dst = dst / src.name
        shutil.move(str(src), str(dst))
        return dst

    def rename_file(self, source: str, new_name: str) -> Path:
        """Rename a file (destination must stay inside permitted roots)."""
        src = self.resolve(source, must_exist=True)
        if not src.is_file():
            raise FileEngineError(f"Not a file: {src}")
        new_text = sanitize_path_string(new_name)
        target = Path(new_text)
        if target.is_absolute() or ".." in target.parts:
            dst = self.resolve(new_text)
        else:
            dst = self.resolve(str(src.parent / target.name))
        if dst.exists():
            raise FileEngineError(f"Destination already exists: {dst}")
        src.rename(dst)
        return dst

    def verify_file_exists(self, path: str) -> bool:
        """Return True when the file or folder exists inside permitted roots."""
        try:
            return self.resolve(path).exists()
        except FileEngineError:
            raise
