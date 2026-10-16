"""Tests for the local file engine, including directory containment."""

from __future__ import annotations

from pathlib import Path

import pytest

from automation.file_engine import FileEngine, FileEngineError


@pytest.fixture()
def engine(allowed_dir: Path) -> FileEngine:
    return FileEngine(allowed_roots=[allowed_dir], default_root=allowed_dir)


def test_create_and_list_folder(engine: FileEngine, allowed_dir: Path):
    engine.create_folder("reports")
    assert (allowed_dir / "reports").is_dir()
    (allowed_dir / "reports" / "a.txt").write_text("x")
    assert engine.list_files("reports") == ["a.txt"]


def test_copy_move_rename_verify(engine: FileEngine, allowed_dir: Path):
    src = allowed_dir / "src.txt"
    src.write_text("hello")
    engine.copy_file("src.txt", "copy.txt")
    assert (allowed_dir / "copy.txt").read_text() == "hello"
    engine.move_file("copy.txt", "moved.txt")
    assert not (allowed_dir / "copy.txt").exists()
    assert (allowed_dir / "moved.txt").exists()
    engine.rename_file("moved.txt", "final.txt")
    assert (allowed_dir / "final.txt").exists()
    assert engine.verify_file_exists("final.txt") is True
    assert engine.verify_file_exists("nope.txt") is False


def test_path_outside_allowed_dir_rejected(engine: FileEngine):
    for bad in ("../outside.txt", "../../etc/passwd", "/etc/passwd",
                "C:\\Windows\\System32\\drivers\\etc\\hosts"):
        with pytest.raises(FileEngineError):
            engine.resolve(bad)


def test_missing_file_operations_raise(engine: FileEngine):
    with pytest.raises(FileEngineError):
        engine.copy_file("missing.txt", "dest.txt")
    with pytest.raises(FileEngineError):
        engine.list_files("missing_folder")


def test_empty_path_rejected(engine: FileEngine):
    with pytest.raises(FileEngineError):
        engine.resolve("   ")


def test_absolute_path_inside_allowed_ok(engine: FileEngine, allowed_dir: Path):
    target = allowed_dir / "ok.txt"
    target.write_text("ok")
    resolved = engine.resolve(str(target), must_exist=True)
    assert resolved == target.resolve()


def test_verify_outside_path_raises(engine: FileEngine):
    with pytest.raises(FileEngineError):
        engine.verify_file_exists("../secret.txt")
