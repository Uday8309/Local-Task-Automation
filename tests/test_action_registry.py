"""Conformance: registry mirrors models/validator/runner; builder consumes it.

Step 3 - the visual builder generates ACTION_CATALOG from the registry.
Fails loudly when a new action is added in one place but not the others.
"""
from automation import actions, builder
from automation.models import (
    ALLOWED_ACTIONS, BROWSER_ACTIONS, CSV_ACTIONS, DESKTOP_ACTIONS,
    FILE_ACTIONS, Step, Workflow,
)
from automation.validator import validate_step, validate_workflow


def test_registry_covers_all_allowed_actions():
    assert set(actions.all_names()) == set(ALLOWED_ACTIONS)
    assert len(actions.all_names()) == 31


def test_registry_engine_groups_match_models():
    assert set(actions.ENGINE_GROUPS["browser"]) == set(BROWSER_ACTIONS)
    assert set(actions.ENGINE_GROUPS["file"]) == set(FILE_ACTIONS)
    assert set(actions.ENGINE_GROUPS["csv"]) == set(CSV_ACTIONS)
    assert set(actions.ENGINE_GROUPS["desktop"]) == set(DESKTOP_ACTIONS)


def test_registry_required_fields_match_validator():
    # Every required field the registry declares must also be demanded
    # by validate_step (empty value on a valid base step -> error).
    base = {"open_url": {"url": "https://example.com"},
            "click": {"target": "role=button"},
            "fill": {"target": "role=textbox", "value": "x"},
            "select_option": {"target": "role=combobox", "value": "x"},
            "check": {"target": "role=checkbox"},
            "uncheck": {"target": "role=checkbox"},
            "wait_for_element": {"target": "role=button"},
            "wait_for_download": {},
            "take_screenshot": {},
            "verify_text": {"value": "hi"},
            "verify_url": {"value": "example"},
            "extract_text": {"target": "role=heading", "value": "out"},
            "create_folder": {"target": "d"},
            "list_files": {"target": "d"},
            "copy_file": {"target": "a", "value": "b"},
            "move_file": {"target": "a", "value": "b"},
            "rename_file": {"target": "a", "value": "b"},
            "verify_file_exists": {"target": "f"},
            "read_csv": {"target": "d.csv"},
            "filter_rows": {"target": "d.csv", "value": "tbd"},
            "select_columns": {"target": "d.csv", "value": "tbd"},
            "calculate_summary": {"target": "d.csv", "value": "tbd"},
            "write_csv": {"target": "a.csv", "value": "b.csv"},
            "desktop_move": {"target": "10,10"},
            "desktop_click": {"target": "10,10"},
            "desktop_double_click": {"target": "10,10"},
            "desktop_type": {"value": "hello"},
            "desktop_press": {"value": "enter"},
            "desktop_wait": {"value": "1"},
            "desktop_screenshot": {},
            "desktop_verify_window": {"target": "Note"},
            }
    for name in actions.all_names():
        kwargs = dict(base[name])
        kwargs["step_id"] = "s1"
        kwargs["action"] = name
        # blank each registry-required field -> validator must complain
        for f in actions.required_fields(name):
            bad = dict(kwargs)
            bad[f] = ""
            errs = validate_step(Step(**bad))
            assert errs, f"{name}: clearing {f} should fail validation"


def test_registry_builder_catalog_shapes_match():
    for name in actions.all_names():
        fields = builder.ACTION_CATALOG[name]
        names = [f["name"] for f in fields]
        spec = actions.get_spec(name)
        if spec.target_required:
            assert "target" in names, name
        if spec.value_required:
            assert "value" in names, name
        if spec.url_required:
            assert "url" in names, name
        if spec.target_optional:
            assert "target" in names, name
        if spec.url_optional:
            assert "url" in names, name


def test_builder_catalog_generated_from_registry():
    """Every catalog entry must be derivable from the registry spec."""
    for name in actions.all_names():
        spec = actions.get_spec(name)
        fields = {f["name"]: f for f in builder.ACTION_CATALOG[name]}
        # Required-ness follows the spec, except the two documented
        # builder-strictness cases (rename_file, extract_text value).
        for slot in ("target", "value", "url"):
            if slot not in fields:
                continue
            if name in ("rename_file", "extract_text") and slot == "value":
                assert fields[slot]["required"] is True
                continue
            if slot == "target" and spec.target_or_value:
                # Either-or pair: shown jointly-optional (see verify-window test).
                assert fields[slot]["required"] is False, name
            elif slot == "value" and spec.target_or_value:
                assert fields[slot]["required"] is False, name
            elif slot == "target":
                assert fields[slot]["required"] == bool(
                    spec.target_required), name
            elif slot == "value":
                assert fields[slot]["required"] == bool(
                    spec.value_required), name
            else:
                assert fields[slot]["required"] == bool(
                    spec.url_required), name


def test_runner_dispatch_covers_registry():
    import inspect
    import automation.runner as runner_mod
    src = ""
    for meth in ("_dispatch", "_dispatch_csv"):
        fn = getattr(runner_mod.WorkflowRunner, meth, None)
        assert fn is not None, f"missing {meth}"
        src += inspect.getsource(fn)
    missing = [n for n in actions.all_names() if f'"{n}"' not in src]
    assert not missing, f"no dispatch branch for {missing}"


def test_desktop_verify_window_target_or_value():
    """Validator accepts target OR value; builder shows both (improvement).

    The old hand-written catalog hid the value option entirely. The
    registry-driven builder exposes both fields as jointly-optional:
    each is optional alone, but the pair jointly satisfies validation.
    """
    from automation.models import Step
    spec = actions.get_spec("desktop_verify_window")
    assert spec.target_or_value is True
    assert not spec.target_required and not spec.value_required
    fields = {f["name"]: f for f in
              builder.ACTION_CATALOG["desktop_verify_window"]}
    assert set(fields) == {"target", "value"}
    assert fields["target"]["required"] is False
    assert fields["value"]["required"] is False
    # Semantic check against the real validator:
    ok_target = validate_step(Step(step_id="s1", action="desktop_verify_window",
                                   target="Notepad"))
    ok_value = validate_step(Step(step_id="s1", action="desktop_verify_window",
                                  value="Notepad"))
    neither = validate_step(Step(step_id="s1", action="desktop_verify_window"))
    assert ok_target == [] and ok_value == []
    assert any("window title fragment" in e for e in neither)


def test_desktop_screenshot_optional_target_and_builder_strictness():
    """desktop_screenshot target is optional; rename/extract document strictness."""
    from automation.models import Step
    spec = actions.get_spec("desktop_screenshot")
    assert spec.target_optional is True and not spec.target_required
    fields = {f["name"]: f for f in builder.ACTION_CATALOG["desktop_screenshot"]}
    assert fields["target"]["required"] is False
    assert validate_step(Step(step_id="s1", action="desktop_screenshot",
                              target="shot one")) == []
    assert validate_step(Step(step_id="s1", action="desktop_screenshot")) == []
    # Builder-strictness: editor demands a value the validator does not.
    for name in ("rename_file", "extract_text"):
        fields = {f["name"]: f for f in builder.ACTION_CATALOG[name]}
        assert fields["value"]["required"] is True, name
    rename = Step(step_id="s1", action="rename_file", target="a")
    extract = Step(step_id="s1", action="extract_text", target="role=heading")
    assert validate_step(rename) == []
    assert validate_step(extract) == []
    assert rename.sensitive is True
    assert extract.sensitive is False


def test_all_five_csv_actions_explicit():
    for name in ["read_csv", "filter_rows", "select_columns",
                 "calculate_summary", "write_csv"]:
        spec = actions.get_spec(name)
        assert spec is not None and spec.engine == "csv"
        assert spec.target_required
    assert actions.get_spec("filter_rows").url_optional
    assert actions.get_spec("select_columns").url_optional
