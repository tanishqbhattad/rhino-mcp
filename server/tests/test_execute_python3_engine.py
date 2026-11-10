"""Engine negotiation and result contracts, without a running Rhino."""

import asyncio
from pathlib import Path
from unittest.mock import AsyncMock

import pytest
from pydantic import ValidationError

from rhino_architect import server as S
from rhino_architect.protocol import RhinoConnectionError, RhinoProtocol, RhinoResponse


SHARED = {"status", "engine", "stdout", "stderr", "traceback", "error_code", "output_truncated"}


@pytest.fixture
def engines(monkeypatch, tmp_path):
    conn = RhinoProtocol()
    conn.send_command = AsyncMock(return_value=RhinoResponse(
        status="ok", result={"stdout": "42\n", "stderr": "", "elapsed_ms": 12.3},
        scene_version=7,
    ))
    monkeypatch.setattr(S, "get_connection", AsyncMock(return_value=conn))
    monkeypatch.setattr(S, "_developer_mode_required", AsyncMock(return_value=(
        None, {"rhino_version": "8.18.0", "mode": "developer"},
    )))
    monkeypatch.setattr(S, "_find_rhinocode", lambda: "rhinocode.exe")
    monkeypatch.setattr(S, "_exec_simple", AsyncMock(return_value={"status": "ok", "started": True}))
    monkeypatch.setattr(S, "_run_process", AsyncMock(return_value={
        "returncode": 0, "stdout": "handoff", "stderr": "",
    }))
    monkeypatch.setattr(S, "_await_result_file", AsyncMock(return_value={
        "ok": True, "stdout": "42\n", "stderr": "",
    }))
    work = tmp_path / "runner"
    work.mkdir()
    monkeypatch.setattr(S.tempfile, "mkdtemp", lambda **kw: str(work))
    return conn, work


@pytest.mark.parametrize("feature", [False, True])
@pytest.mark.parametrize("engine", ["auto", "inprocess", "rhinocode"])
async def test_routing(engine, feature, engines):
    conn, work = engines
    conn._server_features = {"py3_inproc"} if feature else set()
    result = await S.execute_python3(S.Python3Input(code="print(42)", engine=engine))
    assert SHARED <= result.keys()
    if engine == "inprocess" and not feature:
        assert result["error_code"] == "PY3_INPROC_UNAVAILABLE"
        assert 'engine="rhinocode"' in result["retry_hint"]
        assert "Update" in result["retry_hint"]
        conn.send_command.assert_not_awaited()
        S._run_process.assert_not_awaited()
    elif feature and engine != "rhinocode":
        assert result["engine"] == "CPython 3 (in-process)"
        conn.send_command.assert_awaited_once_with(
            "run_python3", {"code": "print(42)", "keep_script": False},
            timeout=45, on_progress=None,
        )
        S._exec_simple.assert_not_awaited()
        S._run_process.assert_not_awaited()
        assert result["scene_version"] == 7
    else:
        assert result["engine"] == "RhinoCode CPython 3"
        conn.send_command.assert_not_awaited()
        S._exec_simple.assert_awaited_once_with("start_script_server", {})
        S._run_process.assert_awaited_once_with(["rhinocode.exe", "script", str(work / "run.py")], 30)
        assert not work.exists()
        assert result["rhinocode"] == "rhinocode.exe" and result["returncode"] == 0
    if result["status"] == "ok":
        assert result["stdout"] == "42\n" and result["stderr"] == ""
        assert result["traceback"] is None and result["error_code"] is None
        assert result["output_truncated"] is False


@pytest.mark.parametrize("engine", ["auto", "inprocess"])
async def test_missing_result_keeps_diagnostics_and_never_retries(engine, engines):
    conn, _ = engines
    conn._server_features = {"py3_inproc"}
    diagnostics = {"command_window": ["Script Editor failed"], "run_error": "details"}
    conn.send_command.return_value = RhinoResponse(
        status="error", message="No result file", result={
            "error_code": "PY3_NO_RESULT", "diagnostics": diagnostics, "elapsed_ms": 8,
        },
    )
    result = await S.execute_python3(S.Python3Input(code="mutate()", engine=engine))
    assert result["status"] == "error" and result["error_code"] == "PY3_NO_RESULT"
    assert result["diagnostics"] == diagnostics and result["message"] == "No result file"
    assert "partly run" in result["retry_hint"] and 'engine="rhinocode"' in result["retry_hint"]
    assert SHARED <= result.keys()
    conn.send_command.assert_awaited_once()
    S._run_process.assert_not_awaited()
    S._exec_simple.assert_not_awaited()


async def test_inprocess_timeout_and_progress(engines):
    conn, _ = engines
    conn._server_features = {"py3_inproc"}
    ctx = type("Context", (), {"report_progress": AsyncMock()})()
    await S.execute_python3(S.Python3Input(code="print(42)", keep_script=True, timeout_seconds=300), ctx)
    args, kwargs = conn.send_command.call_args
    assert args == ("run_python3", {"code": "print(42)", "keep_script": True})
    assert kwargs["timeout"] >= 300
    kwargs["on_progress"]({"percent": 50, "message": "running"})
    await asyncio.sleep(0)
    ctx.report_progress.assert_awaited_once_with(50.0, 100.0, "running")


@pytest.mark.parametrize("engine", ["inprocess", "rhinocode"])
async def test_errors_and_caps_share_shape(engine, engines):
    conn, _ = engines
    conn._server_features = {"py3_inproc"}
    record = {"stdout": "partial", "stderr": "e" * 50_010,
              "traceback": "SystemExit: 3", "exit_code": 3}
    conn.send_command.return_value = RhinoResponse(
        status="error", result={**record, "error_code": "PY3_SCRIPT_ERROR"},
    )
    S._await_result_file.return_value = {**record, "ok": False}
    result = await S.execute_python3(S.Python3Input(code="raise SystemExit(3)", engine=engine))
    assert SHARED <= result.keys()
    assert result["status"] == "error" and result["error_code"] == "PY3_SCRIPT_ERROR"
    assert result["traceback"] == "SystemExit: 3" and result["exit_code"] == 3
    assert result["stdout"] == "partial" and result["output_truncated"] is True
    assert result["stderr"] == S._cap_output(record["stderr"])[0]
    if engine == "inprocess":
        S._run_process.assert_not_awaited()


async def test_cli_pipe_handoff_and_kept_script_unchanged(engines):
    conn, work = engines
    result = await S.execute_python3(S.Python3Input(
        code="print(42)", rhino_id="pipe-id", timeout_seconds=12, keep_script=True,
    ))
    S._run_process.assert_awaited_once_with(
        ["rhinocode.exe", "--rhino", "pipe-id", "script", str(work / "run.py")], 12,
    )
    assert result["script_path"] == str(work / "script.py")
    assert (work / "script.py").read_text() == "print(42)\n"
    assert "result.json" in (work / "run.py").read_text()
    conn.send_command.assert_not_awaited()


@pytest.mark.parametrize("failure", ["handoff", "timeout"])
async def test_cli_failures_keep_shape_and_do_not_use_plugin(failure, engines):
    conn, work = engines
    if failure == "handoff":
        S._run_process.return_value = {"returncode": 1, "stdout": "out", "stderr": "err"}
    else:
        S._await_result_file.return_value = None
    result = await S.execute_python3(S.Python3Input(code="print(42)"))
    assert SHARED <= result.keys() and result["status"] == "error"
    assert result["error_code"] == ("RHINOCODE_FAILED" if failure == "handoff" else "PY3_TIMEOUT")
    assert work.exists() == (failure == "timeout")
    conn.send_command.assert_not_awaited()


async def test_connection_error_never_falls_back(engines):
    conn, _ = engines
    conn._server_features = {"py3_inproc"}
    conn.send_command.side_effect = RhinoConnectionError("possibly delivered")
    result = await S.execute_python3(S.Python3Input(code="mutate()"))
    assert result["error_code"] == "RHINO_NOT_CONNECTED"
    assert result["engine"] == "CPython 3 (in-process)"
    S._run_process.assert_not_awaited()


async def test_inprocess_does_not_require_cli_minimum_version(engines):
    conn, _ = engines
    conn._server_features = {"py3_inproc"}
    S._developer_mode_required.return_value = (None, {"rhino_version": "8.9.0"})
    result = await S.execute_python3(S.Python3Input(code="print(42)"))
    assert result["status"] == "ok"


def test_feature_lookup_and_plugin_advertisement():
    conn = RhinoProtocol()
    assert not conn.supports("py3_inproc")
    conn._server_features = {"py3_inproc"}
    assert conn.supports("py3_inproc") and not conn.supports("unknown")
    source = (Path(__file__).resolve().parents[2] / "plugin" / "AIBridgeServer.cs").read_text()
    features = source.split("FEATURES =", 1)[1].split("};", 1)[0]
    assert '"py3_inproc"' in features


def test_engine_input_contract():
    assert S.Python3Input(code="pass").engine == "auto"
    with pytest.raises(ValidationError):
        S.Python3Input(code="pass", engine="unknown")
