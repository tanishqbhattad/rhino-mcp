"""Disconnected tools keep the connection code and registry recovery, without Rhino."""
import asyncio
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

from mcp.client import Client
import pytest

from rhino_architect.errors import ERROR_CODES
from rhino_architect.protocol import RhinoConnectionError, RhinoProtocol, RhinoResponse
import rhino_architect.server as S


FIX = ("Open Rhino and run AIBridge. If a change may have started before the connection dropped, "
       "check the scene or get_operation_result before retrying.")


def assert_disconnected(result):
    assert result["status"] == "error"
    assert result["error_code"] == "RHINO_NOT_CONNECTED"
    assert result["error"] == {
        "code": "RHINO_NOT_CONNECTED", "message": result["message"], "fix": FIX,
    }


@pytest.fixture
def down(monkeypatch):
    failure = RhinoConnectionError("Cannot connect to Rhino at 127.0.0.1:9544.")
    conn = SimpleNamespace(
        ping=AsyncMock(side_effect=failure),
        send_command=AsyncMock(side_effect=failure),
        send_batch=AsyncMock(side_effect=failure),
        cancel=AsyncMock(side_effect=failure),
        last_mutating_request_id="pending-mutation",
    )
    monkeypatch.setattr(S, "_SAFE_MODE", False)
    monkeypatch.setattr(S, "get_connection", AsyncMock(return_value=conn))
    return conn, failure


@pytest.mark.parametrize("phase", ["connect", "send"])
@pytest.mark.parametrize("tool,params", [
    ("ping", None),
    ("query_scene", S.QuerySceneInput()),
    ("batch", S.BatchCommandInput(commands=[{"type": "query_scene", "params": {}}])),
    ("capture_viewport", S.CaptureInput()),
    ("capture_viewport_json", S.CaptureInput()),
    ("get_viewport_image", S.CaptureInput()),
    ("capture_inspection_view", S.InspectionCaptureInput()),
    ("capture_inspection_view_json", S.InspectionCaptureInput()),
    ("capture_elevations", S.CaptureElevationsInput()),
    ("capture_review_set", S.ReviewCaptureInput()),
    ("compare_before_after", S.BeforeAfterInput(commands=[{"type": "query_scene", "params": {}}])),
    ("section_preview", S.SectionPreviewInput()),
    ("execute_python3", S.Python3Input(code="print(42)")),
    ("run_selftest", None),
    ("cancel_operation", None),
])
async def test_disconnected_tools_use_registry_fix(monkeypatch, down, phase, tool, params):
    _, failure = down
    if phase == "connect":
        S.get_connection.side_effect = failure
    result = await getattr(S, tool)(params) if params is not None else await getattr(S, tool)()
    assert_disconnected(result)
    assert ERROR_CODES["RHINO_NOT_CONNECTED"]["fix"] == FIX
    if tool == "ping":
        assert result["client"] == {"known": False}
        assert "AIBridge" in result["hint"]
        assert "Rhino is not connected" in result["message"]


async def test_ping_preserves_client_capabilities_when_disconnected(monkeypatch, down):
    client = {"known": True, "elicitation": False, "sends_progress_token": True}
    monkeypatch.setattr(S, "_client_report", lambda ctx: client)
    result = await S.ping(ctx=object())
    assert_disconnected(result)
    assert result["client"] == client and "hint" in result


async def test_ping_timeout_keeps_its_distinct_code(monkeypatch):
    monkeypatch.setattr(S, "get_connection", AsyncMock(side_effect=asyncio.TimeoutError))
    result = await S.ping()
    assert result["error_code"] == "RHINO_PING_TIMEOUT"
    assert "client" in result and "hint" in result


async def test_python3_disconnect_after_health_probe_keeps_fix_and_no_fallback(monkeypatch, down):
    conn, _ = down
    conn.supports = lambda feature: True
    monkeypatch.setattr(S, "_developer_mode_required", AsyncMock(return_value=(None, {})))
    process = AsyncMock()
    monkeypatch.setattr(S, "_run_process", process)
    result = await S.execute_python3(S.Python3Input(code="print(42)"))
    assert_disconnected(result)
    assert "partly run" in result["retry_hint"]
    process.assert_not_awaited()


async def test_python3_disconnect_at_cli_startup_keeps_connection_code(monkeypatch, down):
    monkeypatch.setattr(S, "_developer_mode_required", AsyncMock(return_value=(None, {"rhino_version": "8.18"})))
    monkeypatch.setattr(S, "_find_rhinocode", lambda: "rhinocode.exe")
    process = AsyncMock()
    monkeypatch.setattr(S, "_run_process", process)
    result = await S.execute_python3(S.Python3Input(code="print(42)", engine="rhinocode"))
    assert_disconnected(result)
    process.assert_not_awaited()


async def test_trace_disconnect_preserves_metadata_and_connection_error(monkeypatch, down):
    import rhino_architect.pdf_tracer as P

    monkeypatch.setattr(P, "trace_pdf", lambda **kwargs: {
        "elements": [{"type": "line"}], "metadata": {"source_file": "synthetic.pdf"},
    })
    result = await S.trace_pdf("synthetic.pdf")
    assert_disconnected(result)
    assert result["trace_metadata"] == {"source_file": "synthetic.pdf"}
    assert_disconnected(result["rhino_result"])


@pytest.mark.parametrize("era", ["legacy", "2026-07-28"])
@pytest.mark.parametrize("tool,args", [
    ("ping", {}),
    ("query_scene", {"params": {"scope": "summary"}}),
    ("batch", {"params": {"commands": [{"type": "query_scene", "params": {}}]}}),
    ("restore_checkpoint", {"name": "saved"}),
    ("delete_objects", {"params": {"object_ids": ["all"]}}),
])
async def test_disconnected_results_cross_real_mcp_boundary(monkeypatch, down, era, tool, args):
    monkeypatch.setattr(S, "_CONFIRM_DELETE_OVER", 25)
    async with Client(S.mcp, mode=era) as client:
        response = await client.call_tool(tool, args)
    result = response.structured_content or json.loads(response.content[0].text)
    assert_disconnected(result)
    if tool == "ping":
        assert "client" in result and "hint" in result


@pytest.mark.parametrize("error", [RhinoConnectionError("connection lost"),
                                   OSError("socket closed"), asyncio.IncompleteReadError(b"", 5)])
async def test_transport_cancel_disconnect_has_code(monkeypatch, error):
    conn = RhinoProtocol()
    conn._server_multiplex = True
    conn.last_mutating_request_id = "pending-mutation"
    monkeypatch.setattr(conn, "_roundtrip", AsyncMock(side_effect=error))
    monkeypatch.setattr(S, "get_connection", AsyncMock(return_value=conn))
    assert (await conn.cancel("pending-mutation"))["error_code"] == "RHINO_NOT_CONNECTED"
    assert_disconnected(await S.cancel_operation())


async def test_review_disconnect_with_explicit_framing_marks_content_failed(down):
    result = await S.capture_review_set(S.ReviewCaptureInput(
        target=[0, 0, 0], box_min=[0, 0, 0], box_max=[1, 1, 1], views=["hero", "plan"],
    ))
    assert isinstance(result, list) and len(result) == 2
    for metadata in result:
        assert_disconnected(metadata)


@pytest.mark.parametrize("phase", ["batch", "after"])
async def test_compare_disconnect_after_before_capture_marks_content_failed(down, phase):
    conn, failure = down
    ok = RhinoResponse(status="ok", result={})
    conn.send_command.side_effect = [ok, failure if phase == "after" else ok]
    conn.send_batch.side_effect = failure if phase == "batch" else None
    conn.send_batch.return_value = ok
    result = await S.compare_before_after(S.BeforeAfterInput(
        commands=[{"type": "query_scene", "params": {}}],
    ))
    assert isinstance(result, list)
    assert_disconnected(result[0])
    if phase == "after":
        assert_disconnected(result[-1])
