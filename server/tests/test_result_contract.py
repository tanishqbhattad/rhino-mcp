"""Result boundary, semantic refusals and plugin source contracts without Rhino."""
import asyncio
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
from types import SimpleNamespace

from mcp.client import Client
from mcp.server.mcpserver import Image, MCPServer
import pytest

from rhino_architect.errors import ERROR_CODES
from rhino_architect.results import normalize_result, record_adjustment, result_tool, ResultTool
import rhino_architect.server as S

ROOT = Path(__file__).resolve().parents[2]


def cs(name):
    return (ROOT / "plugin" / name).read_text(encoding="utf-8-sig")


@pytest.mark.parametrize("status", ["ok", "error", "cancelled", "needs_confirmation", "warning", "running"])
def test_status_and_legacy_fields_survive(status):
    result = normalize_result({"status": status, "message": "old message", "scene_version": 17,
                               "object_ids": ["id"], "retry_hint": "specific retry"})
    assert result["status"] == status
    assert result["scene_version"] == 17 and result["object_ids"] == ["id"]
    assert result["message"] == "old message" and result["retry_hint"] == "specific retry"
    if status == "error":
        assert result["error"] == dict(code="COMMAND_FAILED", message="old message", fix="specific retry")
        assert result["error_code"] == "COMMAND_FAILED"


@pytest.mark.parametrize("value", [{}, {"warnings": [], "adjusted": []}, {"warnings": None, "adjusted": None}])
def test_empty_advisories_omitted(value):
    assert normalize_result(value) == {"status": "ok"}


def test_advisories_merge_deduplicate_and_do_not_mutate_input():
    adjustment = dict(param="roughness", requested=3, used=1, reason="clamped")
    source = {"warnings": ["plugin", "plugin"], "adjusted": [adjustment]}
    result = normalize_result(source, warnings=["server", "plugin"], adjusted=[adjustment])
    assert result["warnings"] == ["plugin", "server"]
    assert result["adjusted"] == [adjustment]
    assert "status" not in source


def test_warning_strings_and_missing_status_values():
    assert normalize_result({"status": None, "warnings": "one"}) == {"status": "ok", "warnings": ["one"]}


@pytest.mark.parametrize("value", [Image(data=b"png", format="png"), [Image(data=b"png", format="png")],
                                   [{"status": "error", "message": "opaque metadata"}]])
def test_images_and_content_lists_are_untouched(value):
    assert normalize_result(value, warnings=["extra"], adjusted=[{}]) is value


def test_error_fix_precedence_and_alternatives():
    source = dict(status="error", error_code="LAYER_NOT_FOUND", message="missing", retry_hint="generic",
                  error={"fix": "choose Building::Walls", "problems": [1]}, alternatives=["Building::Walls"])
    result = normalize_result(source)
    assert result["error"]["fix"] == "choose Building::Walls"
    assert result["error"]["problems"] == [1] and result["alternatives"] == source["alternatives"]
    del source["error"]
    source["diagnostics"] = {"suggestion": "close the solid first"}
    assert normalize_result(source)["error"]["fix"] == "close the solid first"
    del source["diagnostics"]
    assert normalize_result(source)["error"]["fix"] == "generic"
    del source["retry_hint"]
    assert normalize_result(source)["error"]["fix"] == ERROR_CODES["LAYER_NOT_FOUND"]["fix"]


def test_legacy_local_error_without_status_is_an_error():
    result = normalize_result({"error": "PDF dependency missing", "fix": "Install pymupdf"})
    assert result["status"] == "error" and result["error_code"] == "COMMAND_FAILED"
    assert result["message"] == "PDF dependency missing"
    assert result["error"]["fix"] == "Install pymupdf"


def test_batch_children_get_contract_without_leaking_adjustments_to_parent():
    adjustment = dict(param="width", requested=10, used=5, reason="cap")
    result = normalize_result({"results": [{"adjusted": [adjustment]}, {"status": "error"}]})
    assert "adjusted" not in result
    assert result["results"][0]["adjusted"] == [adjustment]
    assert result["results"][1]["error"]["code"] == "COMMAND_FAILED"


async def test_all_registered_tools_use_the_one_boundary():
    # Validate FULL, including functions that return local dictionaries. Check the
    # actual registered function, not decorator spelling or just advertised tools.
    script = """
import rhino_architect.server as S
from rhino_architect.results import ResultTool
assert len(S.mcp._tool_manager._tools) == 129
for name, tool in S.mcp._tool_manager._tools.items():
    assert isinstance(tool, ResultTool), name
    assert tool.fn.__wrapped__, name
    assert tool.fn.__code__.co_filename.endswith('results.py'), name
print('129 wrapped')
"""
    proc = subprocess.run([sys.executable, "-c", script], cwd=ROOT / "server", capture_output=True,
                          text=True, env={**os.environ, "RHINO_TOOLS": "full", "RHINO_RAB": "0"})
    assert proc.returncode == 0, proc.stderr
    assert "129 wrapped" in proc.stdout


@pytest.mark.parametrize("profile,count", [("lean", 22), ("standard", 71), ("full", 129)])
def test_profile_counts_and_context(profile, count):
    proc = subprocess.run([sys.executable, "-c", "import rhino_architect.server as S; "
                           "print(S._exposed_tool_count()); assert 'get_context' in S.mcp._tool_manager._tools"],
                          cwd=ROOT / "server", capture_output=True, text=True,
                          env={**os.environ, "RHINO_TOOLS": profile, "RHINO_RAB": "0"})
    assert proc.returncode == 0, proc.stderr
    assert int(proc.stdout.strip()) == count


@pytest.mark.parametrize("tool,args", [
    ("create_object", {"params": {"type": "box", "params": {"size_x": 3}}}),
    ("create_layer", {"params": {"name": "Walls"}}),
    ("get_context", {}),
    ("set_state", {"key": "x", "value": 1}),
])
@pytest.mark.parametrize("era", ["legacy", "2026-07-28"])
async def test_real_sdk_sample_normalizes_plugin_dicts(monkeypatch, tool, args, era):
    async def fake(*args, **kwargs):
        return {"status": "error", "message": "missing geometry", "retry_hint": "specific step", "legacy": 9}
    monkeypatch.setattr(S, "_exec_simple", fake)
    async with Client(S.mcp, mode=era) as client:
        result = await client.call_tool(tool, args)
    payload = result.structured_content or json.loads(result.content[0].text)
    assert payload["error"] == dict(code="COMMAND_FAILED", message="missing geometry", fix="specific step")
    assert payload["legacy"] == 9 and payload["retry_hint"] == "specific step"


async def test_server_local_refusal_is_normalized(monkeypatch):
    monkeypatch.setattr(S, "_SAFE_MODE", True)
    result = await S.execute_script(S.ScriptInput(code="print(1)"))
    assert result["error"]["code"] == "COMMAND_BLOCKED_BY_SAFE_MODE"
    assert result["error"]["fix"] and result["blocked_tools"]


async def test_sdk_omitted_defaults_are_not_adjustments(monkeypatch):
    async def fake(*args, **kwargs):
        return {"adjusted": [dict(param="type", requested="box", used="sphere", reason="fallback")], "ids": []}
    monkeypatch.setattr(S, "_exec_simple", fake)
    async with Client(S.mcp, mode="2026-07-28") as client:
        a = await client.call_tool("create_object", {"params": {}})
        b = await client.call_tool("create_object", {"params": {"type": "box"}})
        omitted = a.structured_content or json.loads(a.content[0].text)
        supplied = b.structured_content or json.loads(b.content[0].text)
    assert "adjusted" not in omitted
    assert supplied["adjusted"][0]["param"] == "type"


async def test_server_adjustments_are_isolated_between_concurrent_calls():
    mcp = MCPServer(name="test")

    @result_tool(mcp, name="sample")
    async def sample(name: str):
        record_adjustment("name", name, "first" if name.strip() == "first input" else name, "fallback")
        await asyncio.sleep(0)
        return {"warnings": ["plugin"]}

    a, b = await asyncio.gather(sample("first input"), sample("second"))
    assert a["adjusted"][0]["requested"] == "first input"
    assert "adjusted" not in b
    assert isinstance(mcp._tool_manager._tools["sample"], ResultTool)


@pytest.mark.parametrize("tool,args,expected", [
    ("create_object", {"params": S.CreateObjectInput(type="bad", params={"width": -1, "radius": 0, "start": [1]})},
     {"type", "params.width", "params.radius", "params.start"}),
    ("modify_object", {"params": S.ModifyObjectInput(translation=[1], new_color=[-1, 300, 2])},
     {"object_id", "translation", "new_color"}),
    ("transform_objects", {"params": S.TransformObjectsInput(object_ids=[""], operations=[{"type": "bad", "axis": [0, 0, 0], "scale_factor": 0}])},
     {"object_ids", "operations[0].type", "operations[0].axis", "operations[0].scale_factor"}),
    ("extrude_curve", {"params": S.ExtrudeCurveInput(curve_id="", direction=[0, 0, 0])}, {"curve_id", "direction"}),
    ("loft_surface", {"params": S.LoftInput(curve_ids=[], loft_type=99)}, {"curve_ids"}),
    ("boolean_operation", {"params": S.BooleanInput(operation="bad", object_id_a="", object_id_b="")},
     {"operation", "object_id_a", "object_id_b"}),
    ("create_layer", {"params": S.LayerInput(name="", color=[500])}, {"name", "color"}),
    ("create_layer_tree", {"layers": [{"path": "A::::B", "color": [256]}, {"path": ""}]},
     {"layers[0].path", "layers[0].color", "layers[1].path"}),
    ("revolve_profile", {"params": S.RevolveProfileInput(points=[], axis_start=[0, 0, 0], axis_end=[0, 0, 0], angle_degrees=-1)},
     {"points", "axis_end", "angle_degrees"}),
    ("set_camera", {"params": S.SetCameraInput(location=[0], lens_length=-1, projection="bad")},
     {"location", "lens_length", "target"}),
    ("create_section", {"start_x": 1, "view_side": "bad"}, {"start_y", "end_x", "end_y"}),
    ("place_openings_on_facade", {"params": S.PlaceOpeningsInput(wall_ids=[""], head=1, sill=2, margin=-1)},
     {"wall_ids", "head", "margin"}),
])
async def test_all_semantic_problems_returned_before_any_plugin_call(monkeypatch, tool, args, expected):
    async def forbidden(*args, **kwargs):
        pytest.fail("semantic refusal must make zero plugin calls")
    monkeypatch.setattr(S, "_exec_simple", forbidden)
    result = await getattr(S, tool)(**args)
    assert result["status"] == "error" and result["error_code"] == "INVALID_ARGUMENTS"
    assert {p["param"] for p in result["error"]["problems"]} == expected
    assert all(p["problem"] and p["fix"] for p in result["error"]["problems"])
    assert result["error"]["fix"]


async def test_camera_explicit_mode_reports_ignored_supplied_values(monkeypatch):
    async def fake(command, params):
        assert "location" not in params and "target" not in params
        return {"status": "ok"}
    monkeypatch.setattr(S, "_exec_simple", fake)
    result = await S.set_camera(S.SetCameraInput(location=[2, 2, 2], target=[0, 0, 0],
                                                box_min=[0, 0, 0], box_max=[1, 1, 1], fit="bbox"))
    assert {a["param"] for a in result["adjusted"]} == {"location", "target"}
    assert all(a["used"] is None for a in result["adjusted"])


async def test_planar_camera_box_is_valid(monkeypatch):
    async def fake(*args, **kwargs):
        return {"camera_set": True}
    monkeypatch.setattr(S, "_exec_simple", fake)
    result = await S.set_camera(S.SetCameraInput(box_min=[0, 0, 0], box_max=[10, 10, 0]))
    assert result["status"] == "ok" and result["camera_set"]


async def test_material_resolution_fallback_is_reported():
    from rhino_architect.material_downloader import _pick_download_entry
    mcp = MCPServer(name="test")

    @result_tool(mcp, name="pick")
    async def pick(resolution):
        return _pick_download_entry([{"attribute": "1K-JPG"}], resolution)

    result = await pick("4K")
    assert result["attribute"] == "1K-JPG"
    assert result["adjusted"][0]["requested"] == "4K" and result["adjusted"][0]["used"] == "1K"
    assert "adjusted" not in await pick("1K")


@pytest.mark.parametrize("as_json", [True, False])
async def test_pdf_page_clamp_reports_actual_page_in_json_and_image_metadata(monkeypatch, as_json):
    import rhino_architect.pdf_tracer as P
    rect = SimpleNamespace(width=200, height=100)
    page = SimpleNamespace(rect=rect, get_pixmap=lambda **kwargs: SimpleNamespace(tobytes=lambda fmt: b"png"))

    class Doc:
        def __len__(self):
            return 2

        def __getitem__(self, index):
            assert index == 1
            return page

        def close(self):
            pass

    monkeypatch.setattr(P, "_HAS_FITZ", True)
    monkeypatch.setattr(P, "fitz", SimpleNamespace(open=lambda path: Doc(), Matrix=lambda *args: None), raising=False)
    monkeypatch.setattr(P.os.path, "isfile", lambda path: True)
    result = await (S.preview_pdf_page_json("file.pdf", 99) if as_json else S.preview_pdf_page("file.pdf", 99))
    metadata = result if as_json else result[0]
    assert metadata["adjusted"][0]["param"] == "page_number"
    assert metadata["adjusted"][0]["requested"] == 99 and metadata["adjusted"][0]["used"] == 1
    if as_json:
        assert result["page"] == 1
    else:
        assert isinstance(result[1], Image)


async def test_trace_unit_fallback_is_reported_before_transport(monkeypatch):
    import rhino_architect.pdf_tracer as P

    def fake_trace(**params):
        assert params["model_unit"] == "mm"
        return {"error": "no elements"}

    monkeypatch.setattr(P, "trace_pdf", fake_trace)
    result = await S.trace_pdf("file.pdf", model_unit="unknown")
    assert result["adjusted"][0]["requested"] == "unknown" and result["adjusted"][0]["used"] == "mm"


async def test_review_image_list_contains_server_adjustments(monkeypatch):
    async def fake(*args, **kwargs):
        return {"status": "ok"}
    monkeypatch.setattr(S, "_exec_simple", fake)
    result = await S.capture_review_set(S.ReviewCaptureInput(views=[" PLAN "], target=[0, 0, 0], distance=0))
    assert {a["param"] for a in result[0]["adjusted"]} == {"distance", "views"}


async def test_context_partial_failure_survives_server_boundary(monkeypatch):
    async def fake(command, params):
        assert command == "get_context"
        return {"selection": {"count": 0, "ids": []}, "units": {"model_unit_system": "Meters"},
                "document": {"path": "unsaved"}, "checkpoint": None, "warnings": ["view: No active viewport"]}
    monkeypatch.setattr(S, "_exec_simple", fake)
    result = await S.get_context()
    assert result["status"] == "ok" and result["units"]["model_unit_system"] == "Meters"
    assert result["selection"]["count"] == 0 and result["document"]["path"] == "unsaved"
    assert result["warnings"] == ["view: No active viewport"] and result["checkpoint"] is None


async def test_errors_and_capabilities_resources():
    assert json.loads(await S.errors()) == ERROR_CODES
    caps = json.loads(await S.capabilities())
    assert caps["errors_resource"] == "rhino://errors" and "get_context" in caps["context_tool"]


def test_every_wire_error_code_is_registered():
    # Broad literal scan catches Err(...), switch returns and dynamically forwarded
    # constants too. Explicit exclusions are non-error environment/geometry names.
    non_errors = {"BUILDING_MASS", "RHINO_AIBRIDGE_MODE", "RHINO_AIBRIDGE_SAFE_MODE", "RHINO_CONFIRM_DELETE_OVER",
                  "RHINO_HEARTBEAT_STARTUP_MAX_WAIT", "RHINO_HOST", "RHINO_MAX_AUTO_CHECKPOINTS", "RHINO_PORT",
                  "RHINO_RAB", "RHINO_SAFE_MODE", "RHINO_SLOW_CALL_MS", "RHINO_TIMING", "RHINO_TOOLS",
                  "RHINO_AUTO_THUMBNAIL"}
    paths = list((ROOT / "plugin").glob("*.cs")) + list((ROOT / "server/src").rglob("*.py"))
    for path in paths:
        if path.name == "errors.py":
            continue
        literals = set(re.findall(r'''["']([A-Z][A-Z0-9]+(?:_[A-Z0-9]+)+)["']''', path.read_text(encoding="utf-8-sig")))
        assert not (missing := literals - non_errors - ERROR_CODES.keys()), (path, missing)
    assert all(value["meaning"] and value["fix"] for value in ERROR_CODES.values())


def test_plugin_adjustments_are_scoped_per_dispatch_and_restore_parent():
    handler = cs("CommandHandler.cs")
    boundary = handler[handler.index("public JObject Dispatch("):handler.index("private JObject UnknownCommand")]
    assert "using var adjustments = AdjustmentCollector.Begin(supplied)" in boundary
    assert "adjustments.Complete(result)" in boundary
    assert "var r = Dispatch(sub)" in handler
    collector = cs("AdjustmentCollector.cs")
    assert "[ThreadStatic]" in collector and "_parent = _current" in collector
    assert "Dispose() => _current = _parent" in collector and "HasValue(_supplied" in collector
    assert "p?[name] != null" in collector and "JTokenType.Null" in collector
    assert "bool numeric" in collector and "!equal" in collector
    bridge = cs("AIBridgeServer.cs")
    assert bridge.index("UiDispatcher.Invoke(() =>") < bridge.rindex("r = _handler.Dispatch(cmd)")


def test_no_bare_caller_clamps_remain():
    for path in (ROOT / "plugin").glob("*.cs"):
        if path.name == "AdjustmentCollector.cs":
            continue
        assert not re.search(r'Math\.(?:Clamp|Max|Min)\([^;\n]*p\[', path.read_text(encoding="utf-8-sig")), path


@pytest.mark.parametrize("name", ["u_count", "v_count", "max_checks", "max_annotations", "quality", "roughness",
                                  "metallic", "opacity", "samples", "limit", "timeout_seconds"])
def test_plugin_clamp_sites_use_reporting_helper(name):
    assert f'ClampParam(p, "{name}"' in cs("CommandHandler.cs") or f'ClampParam(supplied, "{name}"' in cs("CommandHandler.cs")


def test_context_sections_and_missing_id_diagnostics_have_plugin_contracts():
    handler = cs("CommandHandler.cs")
    context = handler[handler.index("JObject GetContext("):handler.index("JObject GetSelection(")]
    for section in ("selection", "view", "units", "document", "checkpoint"):
        assert f'ResultSuggestions.Section(result, warnings, "{section}"' in context
    assert "selected.Count" in context and "selected.Take(50)" in context
    assert "CountsByType" in context and "GetCameraTarget" in context
    assert "File.GetLastWriteTimeUtc" in context and "GetLastWriteTimeUtc" in context
    suggestions = cs("ResultSuggestions.cs")
    assert "try { result[name] = read(); }" in suggestions
    assert 'catch (Exception e) { warnings.Add(name + ": " + e.Message); }' in suggestions
    assert '["missing_ids"]' in handler and '["found_count"]' in handler


def test_layer_and_batch_suggestions_are_from_live_tables():
    handler = cs("CommandHandler.cs")
    assert "Doc.Layers.Where(l => !l.IsDeleted).Select(l => l.FullPath), layers: true" in handler
    assert 'ResultSuggestions.Closest(type, _commands.Keys.Append("batch"))' in handler
    assert 'ResultSuggestions.Closest(type, knownCommands.Keys.Append("batch"))' in cs("BatchPlanner.cs")
    source = cs("ResultSuggestions.cs")
    assert "Distance(Leaf(requested), Leaf(s))" in source
    assert "StringComparer.OrdinalIgnoreCase" in source and ".Take(5)" in source
    assert "a = (a ?? \"\").ToLowerInvariant()" in source


@pytest.fixture(scope="module")
def pure_plugin_results():
    """Execute the real Rhino-free C# helper with Newtonsoft; no Rhino assembly loads."""
    shell = shutil.which("powershell")
    dll = Path.home() / ".nuget/packages/newtonsoft.json/13.0.3/lib/net45/Newtonsoft.Json.dll"
    if shell is None or not dll.exists():
        pytest.skip("Windows PowerShell and the plugin's Newtonsoft NuGet package required")
    def quote(path):
        return "'" + str(path).replace("'", "''") + "'"
    script = f"""
$ErrorActionPreference = 'Stop'
$dll = {quote(dll)}
Add-Type -Path $dll
Add-Type -Path {quote(ROOT / 'plugin/ResultSuggestions.cs')} -ReferencedAssemblies $dll,'System.Core.dll'
[RhinoAIBridge.ResultSuggestions]::Closest('SITE::Wals', [string[]]@('Building::Walls','Other::Trees','SITE::Walls','Site::Floors','Site::Doors','Other::Roof'), $true).ToString([Newtonsoft.Json.Formatting]::None)
[RhinoAIBridge.ResultSuggestions]::Closest('CREATE_OBECT', [string[]]@('create_object','create_layer','delete_objects','set_camera','batch','loft_surface'), $false).ToString([Newtonsoft.Json.Formatting]::None)
$result = [Newtonsoft.Json.Linq.JObject]::new()
$warnings = [Newtonsoft.Json.Linq.JArray]::new()
[RhinoAIBridge.ResultSuggestions]::Section($result, $warnings, 'selection', [System.Func[Newtonsoft.Json.Linq.JToken]]{{ return ,([Newtonsoft.Json.Linq.JValue]::new(4)) }})
[RhinoAIBridge.ResultSuggestions]::Section($result, $warnings, 'view', [System.Func[Newtonsoft.Json.Linq.JToken]]{{ throw 'viewport unavailable' }})
[RhinoAIBridge.ResultSuggestions]::Section($result, $warnings, 'units', [System.Func[Newtonsoft.Json.Linq.JToken]]{{ return ,([Newtonsoft.Json.Linq.JValue]::new('Meters')) }})
$result.Add('warnings', $warnings)
$result.ToString([Newtonsoft.Json.Formatting]::None)
"""
    proc = subprocess.run([shell, "-NoProfile", "-NonInteractive", "-Command", script],
                          capture_output=True, text=True, timeout=30)
    assert proc.returncode == 0, proc.stderr
    return [json.loads(line) for line in proc.stdout.splitlines() if line.strip()]


def test_actual_plugin_layer_suggestions_match_full_path_and_leaf(pure_plugin_results):
    layers = pure_plugin_results[0]
    assert layers[0] == "SITE::Walls"
    assert "Building::Walls" in layers and len(layers) == 5


def test_actual_plugin_batch_suggestions_are_case_insensitive_and_capped(pure_plugin_results):
    commands = pure_plugin_results[1]
    assert commands[0] == "create_object" and len(commands) == 5


def test_actual_plugin_section_failure_does_not_lose_other_sections(pure_plugin_results):
    result = pure_plugin_results[2]
    assert result["selection"] == 4 and result["units"] == "Meters" and "view" not in result
    assert len(result["warnings"]) == 1 and result["warnings"][0].startswith("view:")


def test_run_command_checks_documented_rhinocommon_api():
    source = cs("CommandHandler.cs")
    run = source[source.index("JObject RunCommand("):source.index("private static byte[] Encode(")]
    assert 'Rhino.Commands.Command.IsCommand(first)' in run
    assert 'Rhino.Commands.Command.GetCommandNames(true, false)' in run
    assert run.index('"UNKNOWN_COMMAND"') < run.index("RhinoApp.RunScript")


def test_changed_cs_files_keep_crlf():
    for name in ("AdjustmentCollector.cs", "ResultSuggestions.cs", "CommandHandler.cs", "AIBridgeServer.cs",
                 "BatchPlanner.cs", "MaterialManager.cs", "DisplayModeManager.cs", "SectionManager.cs", "TracingManager.cs"):
        data = (ROOT / "plugin" / name).read_bytes()
        assert b"\n" not in data.replace(b"\r\n", b""), name
