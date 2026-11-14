"""Tests for the CSV processing engine.

Covers the generic, documentation-driven CSV actions (read, filter, select
columns, summary, write), the quote-stripping fix in ``_parse_ops``, and the
safety model (path containment, input-overwrite protection, overwrite gating).

All tests use temporary directories and generated sample data only.
"""

from __future__ import annotations

import os
from pathlib import Path

import pytest

from automation.csv_engine import CsvEngine, CsvEngineError


SAMPLE = (
    "Product,Quantity,Price\n"
    "Notebook,2,50\n"
    "Pen,5,10\n"
    "Folder,3,20\n"
)


@pytest.fixture()
def engine(allowed_dir: Path) -> CsvEngine:
    return CsvEngine(allowed_roots=[allowed_dir], default_root=allowed_dir)


@pytest.fixture()
def sample_csv(allowed_dir: Path) -> Path:
    path = allowed_dir / "sales.csv"
    path.write_text(SAMPLE, encoding="utf-8")
    return path


# ---------------------------------------------------------------------------
# _parse_ops quote handling (regression: surrounding quotes must be stripped)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "text,expected_value",
    [
        ('eq(Product, "Notebook")', "Notebook"),   # double-quoted
        ("eq(Product, 'Notebook')", "Notebook"),   # single-quoted
        ("eq(Product, Notebook)", "Notebook"),     # unquoted
        ('eq(Product, "Pen")', "Pen"),
        ("eq(Product, 42)", "42"),                 # unquoted numeric-looking
        ('eq(Product, "a b c")', "a b c"),         # quotes + inner spaces
    ],
)
def test_parse_ops_strips_surrounding_quotes(engine, text, expected_value):
    parsed = engine._parse_ops(text)
    assert parsed["op"] == "filter_rows"
    assert parsed["field"] == "Product"
    assert parsed["_value"] == expected_value


def test_parse_ops_rejects_unknown_format(engine):
    with pytest.raises(CsvEngineError):
        engine._parse_ops("nonsense")


# ---------------------------------------------------------------------------
# read_csv
# ---------------------------------------------------------------------------


def test_read_csv_returns_rows(engine, sample_csv):
    result = engine.read_csv(str(sample_csv))
    assert result.action == "read_csv"
    assert result.row_count == 3
    assert result.columns == ["Product", "Quantity", "Price"]


def test_read_csv_missing_file_fails(engine, allowed_dir):
    with pytest.raises(CsvEngineError):
        engine.read_csv(str(allowed_dir / "absent.csv"))


def test_read_csv_malformed_no_header_fails(engine, allowed_dir):
    bad = allowed_dir / "empty.csv"
    bad.write_text("", encoding="utf-8")
    with pytest.raises(CsvEngineError):
        engine.read_csv(str(bad))


# ---------------------------------------------------------------------------
# filter_rows
# ---------------------------------------------------------------------------


def test_filter_rows_equality(engine, sample_csv):
    result = engine.filter_rows(str(sample_csv), 'eq(Product, "Pen")')
    assert result.row_count == 1
    assert result.summary["count"] == 1


def test_filter_rows_missing_column_fails(engine, sample_csv):
    with pytest.raises(CsvEngineError):
        engine.filter_rows(str(sample_csv), 'eq(Nope, "x")')


# ---------------------------------------------------------------------------
# select_columns
# ---------------------------------------------------------------------------


def test_select_columns(engine, sample_csv):
    result = engine.select_columns(str(sample_csv), "select_columns(Product, Price)")
    assert result.columns == ["Product", "Price"]


def test_select_columns_missing_fails(engine, sample_csv):
    with pytest.raises(CsvEngineError):
        engine.select_columns(str(sample_csv), "select_columns(Product, Nope)")


# ---------------------------------------------------------------------------
# calculate_summary
# ---------------------------------------------------------------------------


def test_summary_sum(engine, sample_csv):
    result = engine.calculate_summary(str(sample_csv), "sum(Price)")
    assert result.summary["sum"] == pytest.approx(80.0)


def test_summary_avg(engine, sample_csv):
    result = engine.calculate_summary(str(sample_csv), "avg(Quantity)")
    assert result.summary["average"] == pytest.approx(10 / 3)


def test_summary_count(engine, sample_csv):
    result = engine.calculate_summary(str(sample_csv), "count")
    assert result.summary["count"] == 3


def test_summary_missing_column_fails(engine, sample_csv):
    with pytest.raises(CsvEngineError):
        engine.calculate_summary(str(sample_csv), "sum(Nope)")


def test_summary_non_numeric_fails(engine, allowed_dir):
    path = allowed_dir / "bad.csv"
    path.write_text("Name,Amount\nA,ten\n", encoding="utf-8")
    with pytest.raises(CsvEngineError):
        engine.calculate_summary(str(path), "sum(Amount)")


# ---------------------------------------------------------------------------
# write_csv
# ---------------------------------------------------------------------------


def test_write_csv_output_matches_input(engine, allowed_dir):
    out = allowed_dir / "out.csv"
    rows = [
        {"Product": "Notebook", "Quantity": "2", "Price": "50"},
        {"Product": "Pen", "Quantity": "5", "Price": "10"},
    ]
    result = engine.write_csv(rows, str(out))
    assert result.action == "write_csv"
    assert out.exists()
    assert out.read_text(encoding="utf-8").splitlines()[0] == "Product,Quantity,Price"


def test_write_csv_rejects_existing_output_without_approval(engine, allowed_dir):
    out = allowed_dir / "existing.csv"
    out.write_text("old\n", encoding="utf-8")
    rows = [{"Product": "Pen", "Quantity": "5", "Price": "10"}]
    with pytest.raises(CsvEngineError):
        engine.write_csv(rows, str(out))  # allow_overwrite defaults to False


def test_write_csv_overwrite_when_approved(engine, allowed_dir):
    out = allowed_dir / "existing.csv"
    out.write_text("old\n", encoding="utf-8")
    rows = [{"Product": "Pen", "Quantity": "5", "Price": "10"}]
    engine.write_csv(rows, str(out), allow_overwrite=True)
    assert out.read_text(encoding="utf-8").splitlines()[0] == "Product,Quantity,Price"


def test_write_csv_rejects_hard_link_to_outside_file(
    engine, allowed_dir, tmp_path
):
    outside = tmp_path / "outside.csv"
    alias = allowed_dir / "outside-alias.csv"
    outside.write_text("original outside contents\n", encoding="utf-8")
    try:
        os.link(outside, alias)
    except (OSError, NotImplementedError) as exc:
        pytest.skip(f"filesystem cannot create hard links: {exc}")
    try:
        if outside.stat().st_nlink < 2:
            pytest.skip("filesystem does not report hard-link counts")
    except (OSError, AttributeError) as exc:
        pytest.skip(f"filesystem hard-link metadata is unavailable: {exc}")

    rows = [{"Product": "Replacement", "Quantity": "1", "Price": "9"}]
    with pytest.raises(CsvEngineError, match="multiple hard links"):
        engine.write_csv(rows, str(alias), allow_overwrite=True)

    assert outside.read_text(encoding="utf-8") == "original outside contents\n"
    assert alias.read_text(encoding="utf-8") == "original outside contents\n"
    assert not list(allowed_dir.glob(".lta-csv-*"))


def test_write_csv_rejects_existing_output_equal_to_input(engine, sample_csv):
    # sample_csv already exists, so writing to it without approval must be
    # rejected (input-overwrite protection), not silently clobbered.
    rows = [{"Product": "Pen", "Quantity": "5", "Price": "10"}]
    with pytest.raises(CsvEngineError):
        engine.write_csv(rows, str(sample_csv))


# ---------------------------------------------------------------------------
# path safety
# ---------------------------------------------------------------------------


def test_read_csv_rejects_path_traversal(engine):
    with pytest.raises(CsvEngineError):
        engine.read_csv("../../etc/passwd")


def test_write_csv_rejects_path_traversal(engine, tmp_path):
    outside = tmp_path.parent / "escaped.csv"
    rows = [{"a": "1"}]
    with pytest.raises(CsvEngineError):
        engine.write_csv(rows, str(outside))
    assert not outside.exists()



# ---------------------------------------------------------------------------
# Comparison correctness (Phase 4C): numeric ordering vs lexicographic
# ---------------------------------------------------------------------------

from automation.csv_engine import _as_number, _compare  # noqa: E402


@pytest.mark.parametrize(
    "cell,op,expected,result",
    [
        # Numeric ordering must be numeric, not lexicographic ("100" > "20").
        ("100", "gt", "20", True),
        ("20", "gt", "100", False),
        ("100", "ge", "100", True),
        ("50", "le", "100", True),
        ("100", "lt", "20", False),
        # Decimals.
        ("3.14", "gt", "3.0", True),
        ("2.5", "lt", "2.50", False),   # equal numerically -> not less than
        ("2.50", "le", "2.5", True),    # equal numerically -> less-or-equal
        # Negative numbers.
        ("-5", "lt", "0", True),
        ("-10", "gt", "-20", True),
        ("-3", "ge", "-3", True),
        # eq/ne are exact string matches on the literal text.
        ("20", "eq", "20", True),
        ("20", "eq", "20.0", False),
        ("20", "ne", "21", True),
        # Genuine text ordering falls back to string comparison.
        ("banana", "gt", "apple", True),
        ("apple", "lt", "banana", True),
        ("apple", "eq", "apple", True),
        # Mixed numeric/text for an ordering op is ambiguous -> no match.
        ("100", "gt", "abc", False),
        ("abc", "gt", "100", False),
    ],
)
def test_compare_rules(cell, op, expected, result):
    assert _compare(cell, op, expected) is result


def test_as_number_accepts_int_decimal_negative():
    assert _as_number("100") == 100.0
    assert _as_number("-5") == -5.0
    assert _as_number("3.14") == 3.14
    assert _as_number("abc") is None
    assert _as_number("") is None


def test_filter_rows_numeric_ordering(allowed_dir):
    src = allowed_dir / "nums.csv"
    src.write_text("Name,Qty\nA,100\nB,20\nC,9\n", encoding="utf-8")
    eng = CsvEngine(allowed_roots=[allowed_dir], default_root=allowed_dir)
    # Lexicographically "100" < "20" < "9"; numerically 100 > 20 > 9.
    result = eng.filter_rows(str(src), 'gt(Qty, "20")')
    # Only Qty=100 is numerically greater than 20 (20 and 9 are not).
    assert result.row_count == 1
    result_le = eng.filter_rows(str(src), 'le(Qty, "20")')
    assert result_le.row_count == 2  # 20 and 9


def test_filter_rows_text_ordering(allowed_dir):
    src = allowed_dir / "names.csv"
    src.write_text("Name\napple\nbanana\ncherry\n", encoding="utf-8")
    eng = CsvEngine(allowed_roots=[allowed_dir], default_root=allowed_dir)
    result = eng.filter_rows(str(src), 'gt(Name, "banana")')
    assert result.row_count == 1  # only cherry      
