"""Local file operations engine.

All operations are restricted to explicitly permitted directories (the
configured download directory, the application data directory, and any
additional directories the user adds in Settings). Any path that escapes
those roots - including through ``..`` or symlinks - is rejected.
"""

from __future__ import annotations

import errno
import os
import shutil
import stat
import tempfile
from pathlib import Path
from typing import List

from .validator import sanitize_path_string


class FileEngineError(Exception):
    """Raised when a file operation is invalid or not permitted."""


class FileEngine:
    """Executes local file actions for WorkflowRunner.

    Root confinement is enforced here; workflow approval is enforced by
    WorkflowRunner before dispatch. The engine is not a user-facing execution
    path and intentionally does not duplicate approval state.
    """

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

    def resolve_write_target(self, raw_path: str) -> Path:
        """Resolve an allowed output and reject unsafe existing file aliases.

        Canonical path checks keep symbolic links and reparse points confined
        to allowed roots. Existing regular-file targets must also have exactly
        one hard link. Unknown or unsupported metadata fails closed.
        """
        text = sanitize_path_string(raw_path)
        if not text:
            raise FileEngineError("Empty path.")
        candidate = Path(text).expanduser()
        if not candidate.is_absolute():
            candidate = self.default_root / candidate
        resolved = self.resolve(text)

        try:
            entry_info = candidate.lstat()
        except FileNotFoundError:
            return resolved
        except OSError as exc:
            raise FileEngineError(
                f"Cannot inspect destination metadata for '{text}': {exc}"
            ) from exc

        if self._is_symbolic_or_reparse(entry_info):
            # This is a path alias, not a hard link. The canonical-root check
            # above handles escapes; refusing final-component aliases keeps a
            # write from unexpectedly targeting another in-root name.
            raise FileEngineError(
                "Destination is a symbolic link or reparse point; "
                f"refusing to write: {candidate}"
            )

        try:
            info = resolved.stat()
        except FileNotFoundError:
            # Write to the canonical target path, not through a dangling link.
            return resolved
        except OSError as exc:
            raise FileEngineError(
                f"Cannot inspect destination metadata for '{text}': {exc}"
            ) from exc

        if stat.S_ISDIR(info.st_mode):
            return resolved
        if not stat.S_ISREG(info.st_mode):
            raise FileEngineError(
                f"Destination is not a regular file: {resolved}"
            )
        self._require_single_link_file(resolved, info)
        return resolved

    @staticmethod
    def _is_symbolic_or_reparse(info) -> bool:
        """Identify a path alias separately from a regular-file hard link."""
        reparse_flag = getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400)
        attributes = getattr(info, "st_file_attributes", 0)
        return stat.S_ISLNK(info.st_mode) or bool(attributes & reparse_flag)

    @staticmethod
    def _require_single_link_file(path: Path, info) -> None:
        """Reject hard-linked or unverifiable existing file destinations."""
        link_count = getattr(info, "st_nlink", None)
        if not isinstance(link_count, int) or link_count < 1:
            raise FileEngineError(
                "Cannot verify hard-link count for existing destination; "
                f"refusing to write: {path}"
            )
        if link_count > 1:
            raise FileEngineError(
                "Destination has multiple hard links; refusing to write: "
                f"{path}"
            )

    def _copy_to_destination_atomically(self, source: Path,
                                        destination: Path) -> Path:
        """Copy into a new sibling file, then replace the destination entry."""
        destination = self.resolve_write_target(str(destination))
        fd, staging_name = tempfile.mkstemp(
            prefix=".lta-copy-", dir=str(destination.parent)
        )
        staging = Path(staging_name)
        try:
            # Write through the handle returned by mkstemp instead of
            # reopening its pathname, which could be replaced concurrently.
            with os.fdopen(fd, "wb") as output, source.open("rb") as input_file:
                shutil.copyfileobj(input_file, output)
            shutil.copystat(source, staging)
            # Recheck immediately before replacement. os.replace replaces a
            # hard-link directory entry rather than writing through its inode.
            destination = self.resolve_write_target(str(destination))
            os.replace(staging, destination)
            return destination
        except FileEngineError:
            raise
        except OSError as exc:
            raise FileEngineError(f"Could not write destination: {exc}") from exc
        finally:
            try:
                staging.unlink()
            except FileNotFoundError:
                pass
            except OSError:
                # Preserve the primary result; do not delete an unverified path.
                pass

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
        dst = self.resolve_write_target(destination)
        dst.parent.mkdir(parents=True, exist_ok=True)
        if dst.is_dir():
            dst = dst / src.name
        dst = self.resolve_write_target(str(dst))
        if src == dst:
            raise FileEngineError("Source and destination are the same file.")
        return self._copy_to_destination_atomically(src, dst)

    def move_file(self, source: str, destination: str) -> Path:
        """Move a file inside the permitted roots."""
        src = self.resolve(source, must_exist=True)
        if not src.is_file():
            raise FileEngineError(f"Not a file: {src}")
        dst = self.resolve_write_target(destination)
        dst.parent.mkdir(parents=True, exist_ok=True)
        if dst.is_dir():
            dst = dst / src.name
        dst = self.resolve_write_target(str(dst))
        if src == dst:
            return dst
        try:
            os.replace(src, dst)
            return dst
        except OSError as exc:
            if exc.errno != errno.EXDEV and getattr(exc, "winerror", None) != 17:
                raise FileEngineError(f"Could not move file: {exc}") from exc
        dst = self._copy_to_destination_atomically(src, dst)
        try:
            src.unlink()
        except OSError as exc:
            raise FileEngineError(
                f"Destination was written but source could not be removed: {exc}"
            ) from exc
        return dst

    def rename_file(self, source: str, new_name: str) -> Path:
        """Rename a file (destination must stay inside permitted roots)."""
        src = self.resolve(source, must_exist=True)
        if not src.is_file():
            raise FileEngineError(f"Not a file: {src}")
        new_text = sanitize_path_string(new_name)
        target = Path(new_text)
        if target.is_absolute() or ".." in target.parts:
            dst = self.resolve_write_target(new_text)
        else:
            dst = self.resolve_write_target(str(src.parent / target.name))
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
