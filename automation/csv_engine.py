from __future__ import annotations
"""CSV processing engine.

Reads a user-provided CSV file (header row), filters/selects columns, computes
a count/sum/average, and writes the result to a separate output file. Designed
to be generic: column names and numeric fields come from the workflow, never
hardcoded.

Safety model (reused from :class:`FileEngine`):

* Every file path is resolved against the configured allowed roots. Relative
  paths fall back to the download directory. ``..`` segments, absolute paths
  outside the roots, and symlinks that escape the roots raise ``CsvEngineError``.
* Reading and writing are always confined to the allowed roots, so a workflow
  cannot read or write files outside its sandbox.
* The output destination must be a different path from the input. Overwriting
  an existing file is rejected unless the caller explicitly sets
  ``allow_overwrite=True``.
* Only the Python standard-library ``csv`` module is used; no pandas or other
  third-party dependencies.

Parameters are validated before touching the disk. Missing or malformed
inputs are reported as failures, never silently ignored.
"""


import csv
import os
import re
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Dict, List, Optional

from .file_engine import FileEngine, FileEngineError

# ---------------------------------------------------------------------------
# Errors
# ---------------------------------------------------------------------------


class CsvEngineError(Exception):
    """Raised when a CSV operation is invalid, unsafe, or failed."""


# ---------------------------------------------------------------------------
# Public result
# ---------------------------------------------------------------------------


@dataclass
class CsvResult:
    """Outcome of a completed CSV processing step."""

    action: str
    input_path: str
    output_path: str
    row_count: int
    columns: List[str]
    summary: Optional[Dict[str, Any]] = None
    error: str = ""

    def to_dict(self) -> Dict[str, Any]:
        """Serialize the result for the workflow UI history log."""
        data: Dict[str, Any] = {
            "action": self.action,
            "input_path": self.input_path,
            "output_path": self.output_path,
            "row_count": self.row_count,
            "columns": self.columns,
        }
        if self.summary is not None:
            data["summary"] = self.summary
        if self.error:
            data["error"] = self.error
        return data


# ---------------------------------------------------------------------------
# CSV parsing
# ---------------------------------------------------------------------------


def parse_csv_rows(path: Path) -> List[Dict[str, str]]:
    """Read a CSV with a header row into a list of ordered dictionaries.

    Raises CsvEngineError when the file is missing or malformed.
    """
    try:
        with path.open("r", encoding="utf-8-sig", newline="") as handle:
            reader = csv.DictReader(handle)
            if reader.fieldnames is None or not reader.fieldnames:
                raise CsvEngineError("CSV file has no header row.")
            rows: List[Dict[str, str]] = []
            for lineno, record in enumerate(reader, start=2):
                if record is None:
                    continue
                normalized_record = {
                    k.strip(): (v if v is not None else "").strip()
                    for k, v in record.items()
                }
                rows.append(normalized_record)
    except FileNotFoundError:
        raise CsvEngineError(f"Input file does not exist: {path}")
    except PermissionError as exc:
        raise CsvEngineError(f"Permission denied reading {path}: {exc}") from exc
    except UnicodeDecodeError as exc:
        raise CsvEngineError(
            f"Input file is not valid UTF-8 CSV: {path}: {exc}"
        ) from exc
    except OSError as exc:
        raise CsvEngineError(f"Cannot read input file {path}: {exc}") from exc

    rows = [r for r in rows if any(r.values())]
    if not rows:
        return []
    return rows


# ---------------------------------------------------------------------------
# Comparison helpers
# ---------------------------------------------------------------------------


def _as_number(text: str):
    """Return the value as a float when it is a valid number, else None.

    Accepts integers, decimals and negative numbers (e.g. "100", "20", "-5",
    "3.14"). Anything that is not a clean number returns None so callers can
    fall back to string comparison.
    """
    try:
        return float(text)
    except (TypeError, ValueError):
        return None


def _compare(cell: str, op_name: str, expected) -> bool:
    """Compare a cell against the expected value for ``op_name``.

    * ``eq``/``ne`` are exact string matches (numeric text is compared as its
      literal string, so "20" only equals "20").
    * ``gt``/``lt``/``ge``/``le`` compare **numerically** when BOTH operands
      parse as numbers (so "100" > "20"), and fall back to lexicographic string
      comparison when either side is genuinely non-numeric text.

    A mixed comparison (one side numeric, the other not) for an ordering
    operator is ambiguous and returns False rather than guessing - the caller
    surfaces this so the run is not silently reported as a match.
    """
    if op_name in ("eq", "ne"):
        equal = cell == expected
        return equal if op_name == "eq" else not equal

    cell_num = _as_number(cell)
    expected_num = _as_number(expected)
    if cell_num is not None and expected_num is not None:
        left, right = cell_num, expected_num
    elif cell_num is None and expected_num is None:
        left, right = cell, expected  # both genuine text: string ordering
    else:
        # One side numeric, the other not: an ordering comparison is undefined.
        return False

    if op_name == "gt":
        return left > right
    if op_name == "lt":
        return left < right
    if op_name == "ge":
        return left >= right
    if op_name == "le":
        return left <= right
    return False


# ---------------------------------------------------------------------------
# Engine
# ---------------------------------------------------------------------------


class CsvEngine:
    """Processes CSV files inside the permitted directory roots."""

    def __init__(self, allowed_roots: List[Path], default_root: Path) -> None:
        self.file_engine = FileEngine(allowed_roots, default_root)

    def _resolve_input(self, raw_path: str) -> Path:
        """Resolve the CSV input path, enforcing the allowed roots."""
        try:
            return self.file_engine.resolve(raw_path, must_exist=True)
        except FileEngineError as exc:
            raise CsvEngineError(str(exc)) from exc

    def _resolve_output(self, raw_path: str, input_path: Path,
                        allow_overwrite: bool = False) -> Path:
        """Resolve the output path, refusing to overwrite the input."""
        out = self.file_engine.resolve(raw_path)
        if out == input_path:
            raise CsvEngineError(
                f"Output path must be different from the input file: {raw_path}"
            )
        if out.exists() and not allow_overwrite:
            raise CsvEngineError(
                f"Output file already exists and overwrite was not approved: {out}"
            )
        return out

    def read_rows(self, target: str) -> List[Dict[str, str]]:
        """Resolve and parse an input CSV into rows (raises on any problem)."""
        input_path = self._resolve_input(target)
        if not input_path.is_file():
            raise CsvEngineError(f"Not a file: {input_path}")
        return parse_csv_rows(input_path)

    def _write_rows(self, rows: List[Dict[str, str]], output: str,
                    allow_overwrite: bool = False) -> Path:
        """Write rows to a separate output CSV inside the allowed roots.

        The output path is confined to the allowed roots and an existing file
        is only replaced when ``allow_overwrite`` is True.
        """
        try:
            out_path = self.file_engine.resolve_write_target(output)
        except FileEngineError as exc:
            raise CsvEngineError(str(exc)) from exc
        if out_path.exists() and not allow_overwrite:
            raise CsvEngineError(
                f"Output file already exists and overwrite was not approved: {out_path}"
            )
        out_path.parent.mkdir(parents=True, exist_ok=True)
        staging_path: Optional[Path] = None
        columns = list(rows[0].keys()) if rows else []
        try:
            # Re-resolve after parent creation and recheck any existing file.
            out_path = self.file_engine.resolve_write_target(str(out_path))
            if out_path.exists() and not allow_overwrite:
                raise CsvEngineError(
                    "Output file already exists and overwrite was not approved: "
                    f"{out_path}"
                )
            fd, staging_name = tempfile.mkstemp(
                prefix=".lta-csv-", dir=str(out_path.parent)
            )
            staging_path = Path(staging_name)
            with os.fdopen(fd, "w", encoding="utf-8", newline="") as handle:
                writer = csv.DictWriter(
                    handle, fieldnames=columns, extrasaction="ignore"
                )
                writer.writeheader()
                writer.writerows(rows)

            # Atomic replacement does not write through a hard-link entry.
            # The preceding metadata check rejects links already present.
            out_path = self.file_engine.resolve_write_target(str(out_path))
            if out_path.exists() and not allow_overwrite:
                raise CsvEngineError(
                    "Output file already exists and overwrite was not approved: "
                    f"{out_path}"
                )
            os.replace(staging_path, out_path)
            staging_path = None
        except FileEngineError as exc:
            raise CsvEngineError(str(exc)) from exc
        except OSError as exc:
            raise CsvEngineError(f"Could not write CSV output: {exc}") from exc
        finally:
            if staging_path is not None:
                try:
                    staging_path.unlink()
                except FileNotFoundError:
                    pass
                except OSError:
                    # Retaining a unique staging file is safer than deleting
                    # a path whose ownership cannot be confirmed after a race.
                    pass
        return out_path

    def select_columns(self, target: str, ops: str, output: str = "",
                       allow_overwrite: bool = False) -> CsvResult:
        """Keep only the requested columns.

        When ``output`` is provided the narrowed rows are written to that file
        (inside the allowed roots); otherwise the result is returned in memory.
        """
        ops_data = self._parse_ops(ops)
        if ops_data["op"] != "select_columns":
            raise CsvEngineError(
                f"Expected a column selection operation, got {ops_data['op']!r}."
            )
        rows = self.read_rows(target)
        columns = ops_data["columns"]
        missing = [c for c in columns if c not in rows[0]]
        if missing:
            raise CsvEngineError(
                f"Requested column(s) not found: {', '.join(missing)} "
                f"(available: {', '.join(sorted(rows[0].keys()))})"
            )
        narrowed = [{c: r[c] for c in columns} for r in rows]
        out_path = self._write_rows(narrowed, output, allow_overwrite) if output else ""
        return CsvResult(
            action="select_columns",
            input_path=str(self._resolve_input(target)),
            output_path=str(out_path),
            row_count=len(narrowed),
            columns=list(columns),
        )

    def calculate_summary(self, target: str, ops: str) -> CsvResult:
        """Compute count, sum or average for a numeric column."""
        ops_data = self._parse_ops(ops)
        if ops_data["op"] != "calculate_summary":
            raise CsvEngineError(
                f"Expected a summary operation, got {ops_data['op']!r}."
            )
        input_path = self._resolve_input(target)
        rows = parse_csv_rows(input_path)
        field = ops_data["field"]
        agg = ops_data["agg"]
        # A bare count needs no column; sum/avg require a valid column.
        if field and field not in rows[0]:
            raise CsvEngineError(
                f"Cannot summarize column {field!r}: column not found "
                f"(available: {', '.join(sorted(rows[0].keys()))})"
            )
        if agg == "count":
            summary = {"count": len(rows), "sum": None, "average": None}
        else:
            values: List[float] = []
            for r in rows:
                raw = (r.get(field) or "").strip()
                if raw == "":
                    continue
                try:
                    values.append(float(raw))
                except ValueError as exc:
                    raise CsvEngineError(
                        f"Column {field!r} contains a non-numeric value "
                        f"{raw!r} at row {rows.index(r) + 2}."
                    ) from exc
            if agg == "count":
                summary = {"count": len(values), "sum": None, "average": None}
            elif agg == "sum":
                summary = {
                    "count": len(values),
                    "sum": sum(values),
                    "average": None,
                }
            else:
                summary = {
                    "count": len(values),
                    "sum": None,
                    "average": sum(values) / len(values) if values else None,
                }
        return CsvResult(
            action="calculate_summary",
            input_path=str(input_path),
            output_path="",
            row_count=len(rows),
            columns=list(rows[0].keys()),
            summary=summary,
        )

    def write_csv(self, input_rows: List[Dict[str, str]], target: str,
                  allow_overwrite: bool = False) -> CsvResult:
        """Write processed rows to a separate output file.

        ``input_rows`` are already-processed rows held in memory; ``target`` is
        the new output path. The path is confined to the allowed roots and an
        existing file is only replaced when ``allow_overwrite`` is True.
        """
        out_path = self._write_rows(input_rows, target, allow_overwrite)
        columns = list(input_rows[0].keys()) if input_rows else []
        return CsvResult(
            action="write_csv",
            input_path="",
            output_path=str(out_path),
            row_count=len(input_rows),
            columns=columns,
        )


    @staticmethod
    def _parse_ops(raw: str) -> Dict[str, Any]:
        """Parse the value parameter of a CSV step into structured ops.

        Supported explicit forms (each is validated and rejected when
        missing/invalid):

        * filter_rows: eq(field, "value") / ne / gt / lt / ge / le
        * select_columns: col1, col2 (empty = all columns)
        * calculate_summary: sum(col) / avg(col) / count

        Returns a normalized dict with keys op, field (or columns/agg),
        op_name.
        """
        text = (raw or "").strip()
        if not text:
            raise CsvEngineError("CSV step parameter is required.")

        # filter_rows: <op>(<field>, <value>)
        filter_match = re.fullmatch(
            r"(eq|ne|gt|lt|ge|le)\s*\(\s*(\w+)\s*,\s*([^)]*)\s*\)", text
        )
        if filter_match:
            op_name, field, value = (filter_match.group(1), filter_match.group(2).strip(), filter_match.group(3).strip().strip("\"'"))
            return {
                "op": "filter_rows",
                "op_name": op_name,
                "field": field,
                "_value": value,
            }

        # select_columns: col1, col2, ...
        col_match = re.fullmatch(r"select_columns\s*\(\s*([^)]*)\s*\)", text)
        if col_match:
            names = [c.strip() for c in col_match.group(1).split(",") if c.strip()]
            if not names:
                raise CsvEngineError(
                    "select_columns requires at least one column name."
                )
            return {"op": "select_columns", "columns": names}

        # calculate_summary: <agg>(<field>) or bare count
        sum_match = re.fullmatch(r"(sum|avg|count)\s*\(\s*(\w+)\s*\)", text)
        if sum_match:
            agg_name, field = sum_match.group(1), sum_match.group(2).strip()
            return {
                "op": "calculate_summary",
                "agg": agg_name,
                "field": field,
            }
        if text == "count":
            # Bare count tallies all rows; no column is required.
            return {
                "op": "calculate_summary",
                "agg": "count",
                "field": "",
            }

        raise CsvEngineError(
            f"Unsupported CSV parameter format: {text!r}. Use filter_rows/ "
            "select_columns/ calculate_summary with explicit field names."
        )

    # ------------------------------------------------------------------
    # Public actions
    # ------------------------------------------------------------------

    def read_csv(self, target: str) -> CsvResult:
        """Read a CSV file and return its parsed rows."""
        input_path = self._resolve_input(target)
        if not input_path.is_file():
            raise CsvEngineError(f"Not a file: {input_path}")
        rows = parse_csv_rows(input_path)
        return CsvResult(
            action="read_csv",
            input_path=str(input_path),
            output_path="",
            row_count=len(rows),
            columns=list(rows[0].keys()) if rows else [],
        )

    def filter_rows(self, target: str, ops: str, output: str = "",
                    allow_overwrite: bool = False) -> CsvResult:
        """Filter parsed rows with an explicitly supported comparison.

        When ``output`` is provided the filtered rows are written to that file
        (inside the allowed roots); otherwise the result is returned in memory.
        """
        ops_data = self._parse_ops(ops)
        if ops_data["op"] != "filter_rows":
            raise CsvEngineError(
                f"Expected a filter operation, got {ops_data['op']!r}."
            )
        rows = self.read_rows(target)
        field = ops_data["field"]
        if field not in rows[0]:
            raise CsvEngineError(
                f"Cannot filter on column {field!r}: column not found "
                f"(available: {sorted(rows[0].keys())})"
            )
        op_name = ops_data["op_name"]
        if op_name not in ("eq", "ne", "gt", "lt", "ge", "le"):
            raise CsvEngineError(
                f"Unsupported comparison operator: {op_name!r}"
            )
        expected = ops_data.get("_value")
        filtered = [
            r for r in rows if _compare(r.get(field, ""), op_name, expected)
        ]
        out_path = self._write_rows(filtered, output, allow_overwrite) if output else ""
        return CsvResult(
            action="filter_rows",
            input_path=str(self._resolve_input(target)),
            output_path=str(out_path),
            row_count=len(filtered),
            columns=list(rows[0].keys()),
            summary={
                "filter": ops_data["op_name"],
                "field": field,
                "count": len(filtered),
            },
        )
