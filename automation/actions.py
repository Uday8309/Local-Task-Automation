"""Declarative action registry (Step 3: builder consumes this module).

One :class:`ActionSpec` per executable workflow action, derived from the
existing behavior of models (names), validator (required target/value/url)
and runner (dispatch branches). The visual builder generates its catalog
from this registry; the validator and runner remain authoritative and are
NOT migrated. Language patterns (parser regexes, NL phrase tables) are
deliberately OUT of scope.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Dict, List, Optional, Tuple


@dataclass(frozen=True)
class ActionSpec:
    """Immutable per-action contract shared by the pipeline stages."""

    name: str
    engine: str  # "browser" | "file" | "csv" | "desktop"
    target_required: bool = False
    value_required: bool = False
    url_required: bool = False
    url_optional: bool = False  # may carry an optional output path
    # Semantic extras discovered while auditing against the validator:
    target_optional: bool = False  # field shown but optional (e.g. screenshot name)
    target_or_value: bool = False  # either target or value satisfies validation
    help: str = ""
    example_value: str = ""

def _spec(name, engine, target=False, value=False, url=False, url_optional=False,
          target_optional=False, target_or_value=False, help="", example_value=""):
    return ActionSpec(name=name, engine=engine, target_required=target,
                      value_required=value, url_required=url,
                      url_optional=url_optional,
                      target_optional=target_optional,
                      target_or_value=target_or_value,
                      help=help, example_value=example_value)

REGISTRY = (
    _spec("open_url", "browser", url=True, help="Only http:// and https:// are allowed."),
    _spec("click", "browser", target=True),
    _spec("fill", "browser", target=True, value=True),
    _spec("select_option", "browser", target=True, value=True),
    _spec("check", "browser", target=True),
    _spec("uncheck", "browser", target=True),
    _spec("wait_for_element", "browser", target=True),
    _spec("wait_for_download", "browser"),
    _spec("take_screenshot", "browser"),
    _spec("verify_text", "browser", value=True, help="Text that must be visible"),
    _spec("verify_url", "browser", value=True, help="URL fragment"),
    _spec("extract_text", "browser", target=True, help="Optional value shown but not required by validation."),
    _spec("create_folder", "file", target=True),
    _spec("list_files", "file", target=True),
    _spec("copy_file", "file", target=True, value=True),
    _spec("move_file", "file", target=True, value=True),
    _spec("rename_file", "file", target=True,
          help="Builder requires a destination value; validator only requires the target."),
    _spec("verify_file_exists", "file", target=True),
    _spec("read_csv", "csv", target=True, help="Path inside an allowed directory."),
    _spec("filter_rows", "csv", target=True, value=True, url_optional=True,
          help="ops filter", example_value='eq(Product, "Pen")'),
    _spec("select_columns", "csv", target=True, value=True, url_optional=True,
          help="Column names to keep, e.g. select_columns(Product, Price).",
          example_value="select_columns(Product, Price)"),
    _spec("calculate_summary", "csv", target=True, value=True,
          help="sum(column), avg(column) or count.",
          example_value="sum(Price)"),
    _spec("write_csv", "csv", target=True, value=True, help="Must not exist unless the step is approved as sensitive."),
    _spec("desktop_move", "desktop", target=True),
    _spec("desktop_click", "desktop", target=True),
    _spec("desktop_double_click", "desktop", target=True),
    _spec("desktop_type", "desktop", value=True),
    _spec("desktop_press", "desktop", value=True),
    _spec("desktop_wait", "desktop", value=True),
    _spec("desktop_screenshot", "desktop", target_optional=True,
          help="Optional screenshot name shown but not required by validation."),
    _spec("desktop_verify_window", "desktop", target_or_value=True,
          help="Either a window title target or a value satisfies validation."),
)

BY_NAME = {s.name: s for s in REGISTRY}
ENGINE_GROUPS = {}
for _s in REGISTRY:
    ENGINE_GROUPS.setdefault(_s.engine, []).append(_s.name)


def get_spec(name):
    return BY_NAME.get(name)


def required_fields(name):
    spec = BY_NAME.get(name)
    if spec is None:
        return []
    fields = []
    if spec.target_required:
        fields.append("target")
    if spec.value_required:
        fields.append("value")
    if spec.url_required:
        fields.append("url")
    return fields


def all_names():
    return [s.name for s in REGISTRY]
