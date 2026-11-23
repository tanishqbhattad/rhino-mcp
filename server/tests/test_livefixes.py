"""2026-11-24 live findings: offline wire, MCP and actual pure C# regressions."""
import base64
import json
import os
from pathlib import Path
import shutil
import subprocess
from unittest.mock import AsyncMock
from xml.sax.saxutils import escape

from mcp.client import Client
from mcp.server.mcpserver import MCPServer
import pytest

from rhino_architect import server as S
from rhino_architect.errors import ERROR_CODES
from rhino_architect.protocol import RhinoProtocol
from rhino_architect.results import normalize_result, record_adjustment, result_tool

ROOT = Path(__file__).resolve().parents[2]
JPEG = b"\xff\xd8\xff\xe0preview"
B64 = base64.b64encode(JPEG).decode("ascii")


def transport(monkeypatch, raw):
    conn = RhinoProtocol()
    conn._ensure_connected = AsyncMock()
    conn._roundtrip = AsyncMock(return_value=raw)
    monkeypatch.setattr(S, "get_connection", AsyncMock(return_value=conn))
    return conn


@pytest.mark.parametrize("era", ["legacy", "2026-07-28"])
@pytest.mark.parametrize("enabled", [False, True])
@pytest.mark.parametrize("tool", ["create_object", "delete_objects", "batch"])
async def test_auto_thumbnails_cross_mcp_as_images_only(monkeypatch, era, enabled, tool):
    if enabled:
        monkeypatch.setenv("RHINO_AUTO_THUMBNAIL", "1")
    else:
        monkeypatch.delenv("RHINO_AUTO_THUMBNAIL", raising=False)
    monkeypatch.setattr(S, "_CONFIRM_DELETE_OVER", 0)
    raw = {"status": "ok", "thumbnail_base64": B64, "object_ids": ["created"]}
    args = {"params": {"type": "box"}} if tool == "create_object" else {"params": {"object_ids": ["created"]}}
    expected_images = 1
    if tool == "batch":
        args = {"params": {"commands": [{"type": "create_object", "params": {"type": "box"}}] * 9}}
        raw.update(atomic=True, thumbnail_plan_base64=B64, thumbnail_front_base64=B64,
                   results=[{"status": "ok", "thumbnail_base64": B64}])
        expected_images = 4
    conn = transport(monkeypatch, raw)
    async with Client(S.mcp, mode=era) as client:
        response = await client.call_tool(tool, args)
    assert not response.is_error
    texts = [item.text for item in response.content if item.type == "text"]
    assert texts and "thumbnail" not in "".join(texts) and B64 not in "".join(texts)
    assert B64 not in json.dumps(response.structured_content)
    images = [item for item in response.content if item.type == "image"]
    assert len(images) == (expected_images if enabled else 0)
    assert all(item.mime_type == "image/jpeg" and base64.b64decode(item.data) == JPEG for item in images)
    payload = conn._roundtrip.call_args.args[0]
    assert (payload if tool == "batch" else payload["params"])["auto_thumbnail"] is enabled


@pytest.mark.parametrize("value", ["0", "true", "yes", ""])
def test_auto_thumbnail_requires_exact_opt_in(monkeypatch, value):
    monkeypatch.setenv("RHINO_AUTO_THUMBNAIL", value)
    assert not S._auto_thumbnails_enabled()
    assert S._auto_thumbnail_content({"nested": [{"thumbnail_base64": B64}]}) == {"nested": [{}]}


@pytest.mark.parametrize("enabled", [False, True])
async def test_explicit_capture_unchanged(monkeypatch, enabled):
    monkeypatch.setenv("RHINO_AUTO_THUMBNAIL", "1" if enabled else "0")
    transport(monkeypatch, {"status": "ok", "image_base64": B64, "format": "jpeg"})
    async with Client(S.mcp, mode="legacy") as client:
        response = await client.call_tool("capture_viewport", {"params": {}})
    assert not response.is_error
    images = [item for item in response.content if item.type == "image"]
    assert len(images) == 1 and base64.b64decode(images[0].data) == JPEG


@pytest.mark.parametrize("requested,used,reported", [
    ("box", "BOX", False), (" box ", "BOX", False), (" \tBOX\n", "box", False),
    ("box", "sphere", True), ("a b", "ab", True), (2, 1, True), ("1", 1, True),
])
async def test_server_adjustment_ignores_only_string_canonicalization(requested, used, reported):
    mcp = MCPServer(name="adjustments")

    @result_tool(mcp)
    async def sample():
        assert record_adjustment("value", requested, used, "canonical") == used
        return {}

    result = await sample()
    assert bool(result.get("adjusted")) is reported


@pytest.mark.parametrize("atomic,count,failed_index,rollback_error", [
    (False, 1, 0, False), (False, 3, 1, False), (True, 3, 1, False), (True, 3, 1, True),
])
async def test_batch_failure_retains_child_and_points_to_its_fix(monkeypatch, atomic, count, failed_index, rollback_error):
    child = {"status": "error", "error_code": "UNKNOWN_COMMAND", "message": "Unknown command: create_objekt",
             "retry_hint": "Use create_object.", "index": failed_index, "alternatives": ["create_object"]}
    raw = child if count == 1 else {
        "status": "error", "error_code": "BATCH_ROLLED_BACK" if atomic else "BATCH_FAILED",
        "atomic": atomic, "rolled_back": atomic and not rollback_error, "failed_index": failed_index,
        "results": [{"status": "ok", "index": 0}, child], "message": "Batch failed",
        **({"rollback_error": "Undo failed"} if rollback_error else {}),
    }
    transport(monkeypatch, raw)
    async with Client(S.mcp, mode="legacy") as client:
        response = await client.call_tool("batch", {"params": {
            "commands": [{"type": "create_objekt"}] * count, "atomic": atomic,
        }})
    result = response.structured_content or json.loads(response.content[0].text)
    assert result["error_code"] == ("BATCH_ROLLED_BACK" if atomic else "BATCH_FAILED")
    failed = result["results"][failed_index]
    assert failed["message"] == failed["error"]["message"] == "Unknown command: create_objekt"
    assert failed["error"]["code"] == "UNKNOWN_COMMAND"
    assert failed["alternatives"] == ["create_object"]
    assert failed["error"]["fix"] == "Use create_object."
    assert f"results[{failed_index}] (UNKNOWN_COMMAND): Use create_object." in result["error"]["fix"]
    if rollback_error:
        assert "rollback failed" in result["error"]["fix"]


def test_non_batch_results_keep_their_error_classification():
    result = normalize_result({"status": "error", "error_code": "ASSERTION_FAILED",
                               "results": [{"status": "error", "message": "dimension mismatch"}]})
    assert result["error_code"] == "ASSERTION_FAILED"


@pytest.mark.parametrize("inprocess,version,cli,mode,available", [
    (True, "8.18", None, "developer", True), (True, "8.9", None, "developer", True),
    (True, "8.18", "rhinocode", "safe", False), (False, "8.18", "rhinocode", "developer", True),
    (False, "8.18", None, "developer", False), (False, "8.9", "rhinocode", "developer", False),
])
async def test_ping_reports_auto_python_engine(monkeypatch, inprocess, version, cli, mode, available):
    conn = transport(monkeypatch, {})
    conn._server_features = {"py3_inproc"} if inprocess else set()
    conn.ping = AsyncMock(return_value={"status": "ok", "rhino_version": version, "mode": mode})
    monkeypatch.setattr(S, "_find_rhinocode", lambda: cli)
    result = await S.ping()
    engine = result["script_engines"]["python3"]
    assert engine["engine"] == ("CPython 3 (in-process)" if inprocess else "RhinoCode CPython 3")
    assert engine["available"] is available


async def test_layer_creation_warning_survives_transport(monkeypatch):
    warning = "Created new layer 'Layr 01'; did you mean 'Layer 01'?"
    transport(monkeypatch, {"status": "ok", "warnings": [warning], "alternatives": ["Layer 01"]})
    result = await S.create_object(S.CreateObjectInput(type="box", layer="Layr 01"))
    assert result["warnings"] == [warning] and result["alternatives"] == ["Layer 01"]


@pytest.fixture(scope="module")
def actual_plugin_helpers(tmp_path_factory):
    """Compile and run the shipped pure helpers with .NET, without loading Rhino."""
    dotnet = shutil.which("dotnet")
    dll = Path.home() / ".nuget/packages/newtonsoft.json/13.0.3/lib/net6.0/Newtonsoft.Json.dll"
    if not dotnet or not dll.exists():
        pytest.skip("Plugin .NET SDK and Newtonsoft package required")
    work = tmp_path_factory.mktemp("pure_livefixes")
    config = work / "NuGet.Config"
    config.write_text('<configuration><packageSources><clear /></packageSources></configuration>', encoding="utf-8")
    sources = "".join(f'<Compile Include="{escape(str(ROOT / "plugin" / name))}" />'
                      for name in ("AdjustmentCollector.cs", "ResultSuggestions.cs"))
    (work / "Helpers.csproj").write_text(
        '<Project Sdk="Microsoft.NET.Sdk"><PropertyGroup><OutputType>Exe</OutputType>'
        '<TargetFramework>net8.0</TargetFramework></PropertyGroup><ItemGroup>'
        + sources + '<Reference Include="Newtonsoft.Json"><HintPath>' + escape(str(dll))
        + '</HintPath></Reference></ItemGroup></Project>', encoding="utf-8")
    (work / "Program.cs").write_text(r'''
using System;
using Newtonsoft.Json.Linq;
using RhinoAIBridge;
class Program {
    static void Main() {
        var output = new JObject();
        using (var c = AdjustmentCollector.Begin(JObject.Parse("{\"type\":\" box \"}"))) {
            AdjustmentCollector.Record("type", new JValue(" box "), "BOX", "canonical");
            output["canonical"] = c.Complete(new JObject());
        }
        using (var c = AdjustmentCollector.Begin(JObject.Parse("{\"size\":2,\"value\":\"1\"}"))) {
            AdjustmentCollector.Record("size", 2, 1, "clamp");
            AdjustmentCollector.Record("value", "1", 1, "coerce");
            output["changed"] = c.Complete(new JObject());
        }
        var choices = new[] { "Layer 01", "Building::Walls", "Trees", "SITE" };
        output["typo"] = ResultSuggestions.CloseLayers("Layr 01", choices);
        output["numbered"] = ResultSuggestions.CloseLayers("Layer 02", choices);
        output["unrelated"] = ResultSuggestions.CloseLayers("Furniture", choices);
        output["nested"] = ResultSuggestions.CloseLayers("Building::Wals", choices);
        using (var parent = AdjustmentCollector.Begin(new JObject())) {
            using (var child = AdjustmentCollector.Begin(new JObject())) {
                AdjustmentCollector.Warn("Created new layer 'Layr 01'; did you mean 'Layer 01'?", (JArray)output["typo"]);
                output["warning"] = child.Complete(new JObject());
            }
            output["parent"] = parent.Complete(new JObject());
        }
        Console.WriteLine(output.ToString(Newtonsoft.Json.Formatting.None));
    }
}
''', encoding="utf-8")
    # NuGet also consults the user-level config for a project with no packages.
    # Isolate that config so these pure tests work in the restricted worktree.
    env = {**os.environ, "APPDATA": str(work)}
    restore = subprocess.run([dotnet, "restore", str(work / "Helpers.csproj"), "--configfile", str(config),
                              "--verbosity", "quiet"], capture_output=True, text=True, timeout=60, env=env)
    assert restore.returncode == 0, restore.stdout + restore.stderr
    proc = subprocess.run([dotnet, "run", "--project", str(work / "Helpers.csproj"), "--no-restore",
                           "--verbosity", "quiet"], capture_output=True, text=True, timeout=60, env=env)
    assert proc.returncode == 0, proc.stdout + proc.stderr
    return json.loads(proc.stdout.splitlines()[-1])


def test_actual_plugin_adjustment_canonicalization(actual_plugin_helpers):
    assert actual_plugin_helpers["canonical"] == {}
    assert [a["param"] for a in actual_plugin_helpers["changed"]["adjusted"]] == ["size", "value"]


def test_actual_plugin_tight_layer_suggestions_and_warning_scope(actual_plugin_helpers):
    data = actual_plugin_helpers
    assert data["typo"] == ["Layer 01"] and data["nested"] == ["Building::Walls"]
    assert data["numbered"] == data["unrelated"] == []
    assert data["warning"] == {"warnings": ["Created new layer 'Layr 01'; did you mean 'Layer 01'?"],
                               "alternatives": ["Layer 01"]}
    assert data["parent"] == {}


def test_plugin_preview_capture_requires_request_flag():
    source = (ROOT / "plugin/CommandHandler.cs").read_text(encoding="utf-8-sig")
    assert 'p["auto_thumbnail"]?.ToObject<bool>() == true && _batchDepth == 0' in source
    assert 'bool autoThumbnail = cmd["auto_thumbnail"]?.ToObject<bool>() == true' in source
    assert 'if (autoThumbnail && results.Count >= 8)' in source
    assert 'if (autoThumbnail)\n            {\n                var batchThumb = TryCaptureThumbnail();' in source


def test_all_plugin_layer_creation_uses_warning_helper():
    source = (ROOT / "plugin/CommandHandler.cs").read_text(encoding="utf-8-sig")
    assert source.count("Doc.Layers.Add(") == 1
    assert "idx = AddLayerWithSuggestions(l, name)" in source
    assert "parentIdx = AddLayerWithSuggestions(newLayer, fullPath)" in source
    assert "Doc.Layers.Where(x => !x.IsDeleted).Select(x => x.FullPath)" in source


def test_plugin_batch_rollback_failure_keeps_children_at_batch_boundary():
    source = (ROOT / "plugin/CommandHandler.cs").read_text(encoding="utf-8-sig")
    assert '["error_code"] = atomic ? "BATCH_ROLLED_BACK" : "BATCH_FAILED"' in source
    for field in ("results", "failed_index", "atomic", "rolled_back", "rollback_error"):
        assert f'rollbackFailed["{field}"]' in source


def test_deleted_layer_buckets_are_omitted_and_live_paths_are_full():
    snapshot = (ROOT / "plugin/SceneSnapshot.cs").read_text(encoding="utf-8-sig")
    counts = snapshot[snapshot.index("public Dictionary<string, int> CountsByLayerName()"):
                      snapshot.index("public Dictionary<string, int> CountsByType()")]
    assert 'if (_layerNames.TryGetValue(kv.Key, out var path)) d[path] = kv.Value.Count;' in counts
    assert 'layer_' not in counts
    assert snapshot.count('_layerNames[l.Index] = l.FullPath;') == 2
    assert snapshot.count('doc.Layers.Where(x => !x.IsDeleted)') >= 2
    handler = (ROOT / "plugin/CommandHandler.cs").read_text(encoding="utf-8-sig")
    assert 'byLayer.TryGetValue(l.FullPath, out int cnt)' in handler
    assert '.GroupBy(o => Doc.Layers[o.Attributes.LayerIndex].FullPath)' in handler


def test_context_drops_selection_objects_and_keeps_legacy_fields():
    source = (ROOT / "plugin/CommandHandler.cs").read_text(encoding="utf-8-sig")
    context = source[source.index("JObject GetContext("):source.index("JObject GetSelection(")]
    selection = context[:context.index('ResultSuggestions.Section(result, warnings, "view"')]
    assert '["objects"]' not in selection
    for field in ("ids", "object_types", "layers"):
        assert f'["{field}"]' in selection
    for field in ("selected_objects", "layers", "document_name", "active_layer", "total_objects", "unit_system"):
        assert f'"{field}"' in context


def test_connection_fix_preserves_uncertain_mutation_recovery():
    fix = ERROR_CODES["RHINO_NOT_CONNECTED"]["fix"]
    assert "Open Rhino and run AIBridge" in fix
    assert "check the scene or get_operation_result before retrying" in fix


def test_modified_plugin_sources_keep_crlf():
    for name in ("AdjustmentCollector.cs", "CommandHandler.cs", "ResultSuggestions.cs", "SceneSnapshot.cs"):
        assert b"\n" not in (ROOT / "plugin" / name).read_bytes().replace(b"\r\n", b"")
