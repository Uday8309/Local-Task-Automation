"""Tests for the local file engine, including directory containment."""

from __future__ import annotations

import os
from pathlib import Path
from types import SimpleNamespace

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


def test_copy_overwrites_single_link_file_inside_allowed_root(
    engine: FileEngine, allowed_dir: Path
):
    source = allowed_dir / "source.txt"
    destination = allowed_dir / "destination.txt"
    source.write_text("new contents", encoding="utf-8")
    destination.write_text("old contents", encoding="utf-8")

    result = engine.copy_file(str(source), str(destination))

    assert result == destination.resolve()
    assert destination.read_text(encoding="utf-8") == "new contents"
    assert not list(allowed_dir.glob(".lta-copy-*"))


def test_copy_to_new_destination_inside_allowed_root(
    engine: FileEngine, allowed_dir: Path
):
    source = allowed_dir / "source.txt"
    destination = allowed_dir / "new" / "destination.txt"
    source.write_text("new contents", encoding="utf-8")

    engine.copy_file(str(source), str(destination))

    assert destination.read_text(encoding="utf-8") == "new contents"


def _create_hard_link_or_skip(source: Path, link: Path) -> None:
    try:
        os.link(source, link)
    except (OSError, NotImplementedError) as exc:
        pytest.skip(f"filesystem cannot create hard links: {exc}")
    try:
        if source.stat().st_nlink < 2:
            pytest.skip("filesystem does not report hard-link counts")
    except (OSError, AttributeError) as exc:
        pytest.skip(f"filesystem hard-link metadata is unavailable: {exc}")


def test_copy_rejects_hard_link_destination_to_outside_file(
    engine: FileEngine, allowed_dir: Path, tmp_path: Path
):
    source = allowed_dir / "source.txt"
    outside = tmp_path / "outside.txt"
    alias = allowed_dir / "outside-alias.txt"
    source.write_text("replacement", encoding="utf-8")
    outside.write_text("original outside contents", encoding="utf-8")
    _create_hard_link_or_skip(outside, alias)

    with pytest.raises(FileEngineError, match="multiple hard links"):
        engine.copy_file(str(source), str(alias))

    assert outside.read_text(encoding="utf-8") == "original outside contents"
    assert alias.read_text(encoding="utf-8") == "original outside contents"


def test_copy_rejects_multiple_hard_links_within_allowed_root(
    engine: FileEngine, allowed_dir: Path
):
    source = allowed_dir / "source.txt"
    original = allowed_dir / "original.txt"
    alias = allowed_dir / "alias.txt"
    source.write_text("replacement", encoding="utf-8")
    original.write_text("original contents", encoding="utf-8")
    _create_hard_link_or_skip(original, alias)

    with pytest.raises(FileEngineError, match="multiple hard links"):
        engine.copy_file(str(source), str(alias))

    assert original.read_text(encoding="utf-8") == "original contents"
    assert alias.read_text(encoding="utf-8") == "original contents"


def test_copy_rejects_symbolic_link_destination_separately_from_hard_links(
    engine: FileEngine, allowed_dir: Path
):
    source = allowed_dir / "source.txt"
    target = allowed_dir / "target.txt"
    alias = allowed_dir / "alias.txt"
    source.write_text("replacement", encoding="utf-8")
    target.write_text("original", encoding="utf-8")
    try:
        alias.symlink_to(target)
    except (OSError, NotImplementedError) as exc:
        pytest.skip(f"filesystem cannot create file symlinks: {exc}")

    with pytest.raises(FileEngineError, match="symbolic link or reparse point"):
        engine.copy_file(str(source), str(alias))

    assert alias.is_symlink()
    assert target.read_text(encoding="utf-8") == "original"


def test_unverifiable_hard_link_metadata_is_rejected():
    with pytest.raises(FileEngineError, match="Cannot verify hard-link count"):
        FileEngine._require_single_link_file(
            Path("destination.txt"), SimpleNamespace(st_nlink=None)
        )


def test_move_rejects_hard_link_destination_without_changing_either_path(
    engine: FileEngine, allowed_dir: Path, tmp_path: Path
):
    source = allowed_dir / "source.txt"
    outside = tmp_path / "outside-move.txt"
    alias = allowed_dir / "outside-move-alias.txt"
    source.write_text("move source", encoding="utf-8")
    outside.write_text("original outside", encoding="utf-8")
    _create_hard_link_or_skip(outside, alias)

    with pytest.raises(FileEngineError, match="multiple hard links"):
        engine.move_file(str(source), str(alias))

    assert source.read_text(encoding="utf-8") == "move source"
    assert outside.read_text(encoding="utf-8") == "original outside"
    assert alias.read_text(encoding="utf-8") == "original outside"


def test_rename_rejects_existing_hard_link_destination(
    engine: FileEngine, allowed_dir: Path
):
    source = allowed_dir / "source.txt"
    outside = allowed_dir / "outside-original.txt"
    alias = allowed_dir / "outside-alias.txt"
    source.write_text("rename source", encoding="utf-8")
    outside.write_text("outside contents", encoding="utf-8")
    _create_hard_link_or_skip(outside, alias)

    with pytest.raises(FileEngineError, match="multiple hard links"):
        engine.rename_file(str(source), alias.name)

    assert source.read_text(encoding="utf-8") == "rename source"
    assert outside.read_text(encoding="utf-8") == "outside contents"


def test_verify_outside_path_raises(engine: FileEngine):
    with pytest.raises(FileEngineError):
        engine.verify_file_exists("../secret.txt")
