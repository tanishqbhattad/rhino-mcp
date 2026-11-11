"""Pin the review fixes against plugin consumers without running Rhino."""
import ast
from pathlib import Path
import re

import pytest

from rhino_architect.errors import ERROR_CODES
from rhino_architect.results import normalize_result
import rhino_architect.server as S

ROOT = Path(__file__).resolve().parents[2]


def cs(name="CommandHandler.cs"):
    return (ROOT / "plugin" / name).read_text(encoding="utf-8-sig")


def method(signature, name="CommandHandler.cs"):
    source = cs(name)
    start = source.index(signature)
    return source[start:source.index("\n        }", start) + 10]


def test_err_preserves_the_supplied_code_without_reading_message_text():
    body = method("static JObject Err(")
    assert '["error_code"] = code' in body
    assert '["message"] = m' in body
    # Only the signature may assign a default; the body must never rewrite code.
    assert not re.search(r"\bcode\s*=(?!=)", body[body.index("{"):])
    assert not re.search(r"\bm\s*\.", body)
    context = method("private void AddErrorContext(")
    assert not re.search(r'\["error_code"\]\s*=(?!=)', context)
    classifier = method("static string ClassifyErrorCode(")
    assert ".Message" not in classifier and "IndexOf" not in classifier
    assert "PythonErrorMarkers" not in cs()
    assert 'commandName == "Script" ? "SCRIPT_ERROR"' in cs()


def test_not_found_err_calls_have_explicit_resource_codes():
    count = 0
    for path in (ROOT / "plugin").glob("*.cs"):
        source = path.read_text(encoding="utf-8-sig")
        for match in re.finditer(r'\bErr\((\$?"(?:\\.|[^"\\])*")\s*([,)])', source):
            message, separator = match.groups()
            if "not found" not in message.lower():
                continue
            count += 1
            assert separator == ",", (path.name, message)
            code = re.match(r'\s*"([A-Z_]+)"', source[match.end():])
            assert code and code[1] != "COMMAND_FAILED", (path.name, message)
            expected = next((value for word, value in (
                ("checkpoint", "CHECKPOINT_NOT_FOUND"), ("group", "GROUP_NOT_FOUND"),
                ("display mode", "DISPLAY_MODE_NOT_FOUND"), ("layer", "LAYER_NOT_FOUND"),
                ("file", "FILE_NOT_FOUND"), ("key", "KEY_NOT_FOUND"),
            ) if word in message.lower()), "OBJECT_NOT_FOUND")
            assert code[1] == expected, (message, code[1])
    assert count >= 20  # Keep the scan from silently matching no call sites.


@pytest.mark.parametrize("name,resource,code", [
    ("MaterialManager.cs", "Layer", "LAYER_NOT_FOUND"),
    ("MaterialManager.cs", "Material", "MATERIAL_NOT_FOUND"),
    ("DisplayModeManager.cs", "Display mode", "DISPLAY_MODE_NOT_FOUND"),
    ("SectionManager.cs", "Layer", "LAYER_NOT_FOUND"),
])
def test_manager_missing_resources_set_explicit_codes(name, resource, code):
    lines = [line for line in cs(name).splitlines()
             if resource in line and "not found" in line and "return" in line]
    assert lines
    assert all(f'"{code}"' in line for line in lines)


def test_missing_ids_are_enriched_only_after_the_command_runs():
    core = method("private JObject DispatchCore(")
    assert "FindId" not in core and "Guid" not in core and "p.Properties()" not in core
    assert "ReadOnlyCommands.Contains" not in core
    assert '_commands.TryGetValue(type, out var h) ? h(p)' in core
    dispatch = method("public JObject Dispatch(")
    assert dispatch.index("DispatchCore(cmd)") < dispatch.index("AddErrorContext(result, supplied)")
    context = method("private void AddErrorContext(")
    objects = context[context.index('if (code == "OBJECT_NOT_FOUND")'):]
    assert 'Doc.Objects.FindId(guid) == null' in objects
    assert '["missing_ids"] = new JArray(missing)' in objects
    assert '["found_count"] = explicitIds.Count - missing.Count' in objects
    assert 'prop.Name == "object_id_a"' in objects and 'prop.Name == "object_id_b"' in objects
    delete = method("JObject DeleteObjects(")
    assert 'ids.Count(sid => Doc.Objects.Delete(new Guid(sid), true))' in delete
    assert '"OBJECT_NOT_FOUND"' not in delete


def test_registry_describes_events_instead_of_reformatting_codes():
    for code, entry in ERROR_CODES.items():
        meaning = entry["meaning"]
        assert meaning.casefold().rstrip(".") != code.replace("_", " ").casefold()
        assert meaning.endswith(".") and len(meaning.split()) >= 6, code
        assert entry["fix"].endswith(".") and len(entry["fix"].split()) >= 6, code


def test_python_result_registry_follows_the_inprocess_failure_path():
    producer = method("JObject RunPython3(")
    assert '"PY3_NO_RESULT"' in producer and '!File.Exists(resultPath)' in producer
    meaning = ERROR_CODES["PY3_NO_RESULT"]["meaning"]
    fix = ERROR_CODES["PY3_NO_RESULT"]["fix"]
    assert "in-process" in meaning and "result file" in meaning
    assert "diagnostics.command_window" in fix and "partial work" in fix
    assert 'engine="rhinocode"' in fix and "without automatically rerunning" in fix
    assert "result_path" in ERROR_CODES["PY3_TIMEOUT"]["fix"]
    assert 'engine="inprocess"' in ERROR_CODES["RHINOCODE_NOT_FOUND"]["fix"]


@pytest.mark.parametrize("code", ["CHECKPOINT_NOT_FOUND", "GROUP_NOT_FOUND", "MATERIAL_NOT_FOUND", "FILE_NOT_FOUND", "ASSET_NOT_FOUND"])
def test_new_resource_codes_have_specific_recovery(code):
    result = normalize_result(dict(status="error", error_code=code, message="missing"))
    assert result["error"] == dict(code=code, message="missing", fix=ERROR_CODES[code]["fix"])
    assert "query_scene" not in result["error"]["fix"]


def plugin_choices(tool):
    signature, pattern = {
        "create_object": ("JObject CreateObject(", r'case "([A-Z_]+)"'),
        "transform_objects": ("JObject TransformObjects(", r'case "([a-z_]+)"'),
        "boolean_operation": ("JObject BooleanOp(", r'"([a-z_]+)"\s*=>'),
    }[tool]
    return {value.lower() for value in re.findall(pattern, method(signature))}


@pytest.mark.parametrize("tool", ["create_object", "transform_objects", "boolean_operation"])
def test_closed_server_enum_sets_equal_plugin_switches(tool):
    tree = ast.parse((ROOT / "server/src/rhino_architect/server.py").read_text(encoding="utf-8"))
    fn = next(node for node in tree.body if isinstance(node, ast.AsyncFunctionDef) and node.name == tool)
    choice = next(node for node in ast.walk(fn) if isinstance(node, ast.Call)
                  and isinstance(node.func, ast.Attribute) and node.func.attr == "choice")
    choices = choice.args[2]
    server = (set(ast.literal_eval(choices.func.value).split()) if isinstance(choices, ast.Call)
              else set(ast.literal_eval(choices)))
    assert server == plugin_choices(tool)


def test_every_remaining_choice_check_has_plugin_set_coverage():
    tree = ast.parse((ROOT / "server/src/rhino_architect/server.py").read_text(encoding="utf-8"))
    checked = {fn.name for fn in tree.body if isinstance(fn, ast.AsyncFunctionDef)
               for node in ast.walk(fn) if isinstance(node, ast.Call)
               and isinstance(node.func, ast.Attribute) and isinstance(node.func.value, ast.Name)
               and node.func.value.id == "V" and node.func.attr == "choice"}
    assert checked == {"create_object", "transform_objects", "boolean_operation"}


@pytest.mark.parametrize("tool", ["create_object", "transform_objects", "boolean_operation"])
@pytest.mark.parametrize("case", [str.lower, str.upper, str.title], ids=["lower", "upper", "mixed"])
async def test_every_closed_plugin_enum_and_alias_reaches_transport(monkeypatch, tool, case):
    calls = []

    async def fake(command, params):
        calls.append((command, params))
        return {"status": "ok"}

    monkeypatch.setattr(S, "_exec_simple", fake)
    # The geometry payload uses the names read by CreateObject, including the
    # ellipse radii and surface degree pair which preflight used to reject.
    points = [[0, 0, 0], [1, 0, 0], [0, 1, 0], [1, 1, 0]]
    geometry = dict(radius=1, height=1, angle=90, radius_x=2, radius_y=1,
                    start=points[0], end=points[1], points=points, boundary=points,
                    count=[2, 2])
    for value in sorted(plugin_choices(tool)):
        value = case(value)
        if tool == "create_object":
            gp = {**geometry, "degree": [1, 1] if value.lower() == "surface" else 1}
            params = S.CreateObjectInput(type=value, params=gp)
        elif tool == "transform_objects":
            params = S.TransformObjectsInput(object_ids=["a"], operations=[{"type": value}])
        else:
            params = S.BooleanInput(operation=value, object_id_a="a", object_id_b="b")
        assert (await getattr(S, tool)(params))["status"] == "ok", (tool, value)
    assert len(calls) == len(plugin_choices(tool))


@pytest.mark.parametrize("operation", [{"op": "TRANSLATE"}, {"type": None, "op": "ALIGN_GRID"},
                                       {"type": None, "op": None}, {}])
async def test_transform_op_alias_and_null_defaults_match_plugin(monkeypatch, operation):
    async def fake(command, params):
        assert params["operations"] == [operation]
        return {}

    monkeypatch.setattr(S, "_exec_simple", fake)
    assert (await S.transform_objects(S.TransformObjectsInput(object_ids=["a"], operations=[operation])))["status"] == "ok"


@pytest.mark.parametrize("tool,values", [
    ("set_view", ["top", "bottom", "front", "right", "left", "back", "perspective", "TOP", "Perspective", "bad", ""]),
    ("set_camera", ["parallel", "perspective", "PARALLEL", "Perspective", "bad", ""]),
    ("create_section", ["left", "right", "LEFT", "Right", "bad", ""]),
    ("loft_surface", [0, 1, 2, 3, -1, 4, 99]),
])
async def test_plugin_fallback_values_reach_transport(monkeypatch, tool, values):
    calls = []

    async def fake(command, params):
        calls.append((command, params))
        return {}

    monkeypatch.setattr(S, "_exec_simple", fake)
    for value in values:
        if tool == "set_view":
            result = await S.set_view(S.ViewInput(view_name=value))
            field = "view_name"
        elif tool == "set_camera":
            result = await S.set_camera(S.SetCameraInput(location=[0, 0, 1], target=[0, 0, 0], projection=value))
            field = "projection"
        elif tool == "create_section":
            result = await S.create_section(view_side=value)
            field = "view_side"
        else:
            result = await S.loft_surface(S.LoftInput(curve_ids=["a", "b"], loft_type=value))
            field = "loft_type"
        assert result["status"] == "ok", (tool, value)
        assert calls[-1][1][field] == value
    assert len(calls) == len(values)


def test_open_enum_consumers_retain_their_plugin_fallbacks():
    view = method("JObject SetView(")
    assert '_ => Rhino.Display.DefinedViewportProjection.Perspective' in view
    camera = method("JObject SetCamera(")
    assert 'if (proj == "parallel")' in camera and 'else if (proj == "perspective")' in camera
    assert '"Used active projection when override was unknown"' in camera
    section = method("public static JObject CreateSection(", "SectionManager.cs")
    assert 'if (viewSide.ToLower() == "right")' in section and "else" in section
    loft = method("JObject Loft(")
    assert 'if (loftType < 0 || loftType > 3)' in loft and '"Unknown loft type replaced by Normal"' in loft


@pytest.mark.parametrize("fit", ["bbox", "camera", "BBOX", "Camera", "bad", ""])
async def test_server_only_fit_accepts_any_value_for_one_framing_mode(monkeypatch, fit):
    async def fake(command, params):
        assert "fit" not in params
        assert "location" in params and "target" in params
        return {}

    monkeypatch.setattr(S, "_exec_simple", fake)
    result = await S.set_camera(S.SetCameraInput(location=[0, 0, 1], target=[0, 0, 0], fit=fit))
    assert result["status"] == "ok"


@pytest.mark.parametrize("fit", ["bbox", "camera", "BBOX", "Camera"])
async def test_fit_case_variants_choose_the_requested_framing_mode(monkeypatch, fit):
    async def fake(command, params):
        assert "fit" not in params
        assert ("box_min" in params) == (fit.lower() == "bbox")
        assert ("location" in params) == (fit.lower() == "camera")
        return {}

    monkeypatch.setattr(S, "_exec_simple", fake)
    result = await S.set_camera(S.SetCameraInput(location=[0, 0, 2], target=[0, 0, 0],
                                                box_min=[0, 0, 0], box_max=[1, 1, 1], fit=fit))
    assert result["status"] == "ok"
    if fit != fit.lower():
        assert dict(param="fit", requested=fit, used=fit.lower(), reason="Canonical framing mode") in result["adjusted"]


async def test_unrecognized_fit_still_requires_a_choice_for_ambiguous_camera(monkeypatch):
    async def forbidden(*args, **kwargs):
        pytest.fail("Ambiguous camera request must not run")

    monkeypatch.setattr(S, "_exec_simple", forbidden)
    result = await S.set_camera(S.SetCameraInput(location=[0, 0, 2], target=[0, 0, 0],
                                                box_min=[0, 0, 0], box_max=[1, 1, 1], fit="bad"))
    assert result["error_code"] == "INVALID_ARGUMENTS"
    assert {item["param"] for item in result["error"]["problems"]} == {"fit"}


def test_pdf_missing_paths_have_file_codes(monkeypatch):
    import rhino_architect.pdf_tracer as P

    monkeypatch.setattr(P, "_HAS_FITZ", True)
    monkeypatch.setattr(P, "_HAS_CV2", True)
    monkeypatch.setattr(P, "_HAS_NUMPY", True)
    monkeypatch.setattr(P.os.path, "isfile", lambda path: False)
    for result in (P.get_pdf_info("missing.pdf"), P.trace_pdf("missing.pdf")):
        normalized = normalize_result(result)
        assert normalized["error_code"] == "FILE_NOT_FOUND"
        assert normalized["error"]["fix"] == ERROR_CODES["FILE_NOT_FOUND"]["fix"]


async def test_missing_download_asset_has_its_own_code(monkeypatch):
    import rhino_architect.material_downloader as M

    monkeypatch.setattr(M, "get_material_info", lambda asset_id: None)
    result = await S.download_material("missing", "Walls")
    assert result["error_code"] == "ASSET_NOT_FOUND"
    assert result["error"]["fix"] == ERROR_CODES["ASSET_NOT_FOUND"]["fix"]
