# RhinoAIBridge MCP Server
# by tanishqbhattad | https://github.com/tanishqbhattad/rhino-mcp

"""Rhino AI Bridge MCP Server.

Key properties:
  - Lean responses (dicts -> MCPServer -> orjson on wire)
  - scene_version etag surfaced on every response (cache key for the model)
  - Atomic batches + reference resolution ($1.object_ids[0] chaining)
  - Architect intelligence layer (massing, floors, core, facade, schedules)
  - Protocol 5 transport (multiplexed, idempotent retries, cancel, binary frames)
  - Tool profiles: RHINO_TOOLS=lean|standard|full controls how many tools are
    exposed to the MCP client. Pruned tools remain callable via `batch`.

The plugin still understands the full v3/v4 command vocabulary so older flows and
direct-batch sub-ops keep working. The MCP-exposed surface here is the curated subset
that maps cleanly to how architects work.

The single source of truth for the version is pyproject.toml (package metadata).
"""
from __future__ import annotations

import asyncio
import base64
import importlib.metadata
import importlib.util
import logging
import os
import orjson
import re
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path
from typing import Annotated, Any, Literal, Optional

from mcp.server.mcpserver import (
    Context,
    Elicit,
    ElicitationResult,
    Image,
    MCPServer,
    Resolve,
)
from pydantic import BaseModel, ConfigDict, Field

from rhino_architect.results import result_tool, record_adjustment, current_adjustments, normalize_result
from rhino_architect.errors import ERROR_CODES
from rhino_architect import validation as V

from rhino_architect.protocol import (
    RhinoCommandError,
    RhinoConnectionError,
    get_connection,
)

logging.basicConfig(level=logging.INFO, stream=sys.stderr)
logger = logging.getLogger("rhino_ai_bridge")

# Single-sourced version: pyproject.toml -> installed package metadata.
try:
    _VERSION = importlib.metadata.version("rhino-architect")
except importlib.metadata.PackageNotFoundError:  # running from a raw checkout
    _VERSION = "0.0.0-dev"


# Safe mode --------------------------------------------------
# Optional Python-side defense: set RHINO_SAFE_MODE=1 to block destructive commands.
# The Rhino plugin independently enforces the Safe / Standard / Developer mode chosen in Rhino.
# Safe, trusted (default), or developer - controlled by env var.
_SAFE_MODE = os.environ.get("RHINO_SAFE_MODE", "").strip().lower() in ("1", "true", "yes")
_TRUSTED_MODE = not _SAFE_MODE  # default

_SAFE_MODE_BLOCKED = {
    "execute_script", "run_python", "execute_python3", "run_command",
    "delete_objects", "boolean_operation",
}

def _check_safe_mode(tool_name: str) -> dict | None:
    """Return an error dict if safe mode blocks this tool, else None."""
    if _SAFE_MODE and tool_name in _SAFE_MODE_BLOCKED:
        return {
            "status": "error",
            "error_code": "COMMAND_BLOCKED_BY_SAFE_MODE",
            "message": f"Tool '{tool_name}' is blocked in safe mode. "
                       f"Set RHINO_SAFE_MODE=0 or unset the variable to allow it.",
            "safe_mode": True,
            "blocked_tools": sorted(_SAFE_MODE_BLOCKED),
        }
    return None
# Phase 7: Heartbeat watchdog - auto-exit when Rhino closes.
# Runs in a daemon thread (not asyncio) so it works regardless of the MCP event loop.
# Checks every 10s whether the Rhino TCP port is still accepting connections.
# After 2 consecutive failures (~20s), exits the process so the MCP client knows
# the server is gone and can restart it when Rhino reopens.
_HEARTBEAT_INTERVAL = 10   # seconds between checks
_HEARTBEAT_MAX_FAILS = 2   # consecutive failures before exit
_HEARTBEAT_STARTUP_MAX_WAIT = int(os.environ.get("RHINO_HEARTBEAT_STARTUP_MAX_WAIT", "120"))

def _rhino_heartbeat_loop():
    """Background thread: status-only monitor of the Rhino TCP port.

    IMPORTANT: this never terminates the MCP server. Claude Desktop launches the
    server at app startup (usually before Rhino is open) and marks the connector
    as "failed" if the process exits. The protocol layer auto-reconnects when
    Rhino reappears, so tool calls just return a connection error while Rhino is
    down and start working once it is back. We only log reachability changes.
    """
    import time
    host = os.environ.get("RHINO_HOST", "127.0.0.1")
    port = int(os.environ.get("RHINO_PORT", "9544"))
    logger.info("Heartbeat: monitoring Rhino on %s:%d (status only, no auto-exit).", host, port)
    was_reachable = None
    while True:
        try:
            with socket.create_connection((host, port), timeout=3):
                pass
            reachable = True
        except OSError:
            reachable = False
        if reachable != was_reachable:
            logger.info(
                "Heartbeat: Rhino %s.",
                "reachable" if reachable else "not reachable (server staying alive)",
            )
            was_reachable = reachable
        time.sleep(_HEARTBEAT_INTERVAL)

_heartbeat_thread = threading.Thread(target=_rhino_heartbeat_loop, daemon=True)
_heartbeat_thread.start()


# rab helper library --------------------------------------------------
# A small IronPython-2-compatible helper module (rab.py) is deployed next to the
# auth token and auto-imported into every execute_script call, so the model can
# write `rab.wall(...)` instead of 50 lines of rhinoscriptsyntax boilerplate.
# Disable with RHINO_RAB=0.
_RAB_ENABLED = os.environ.get("RHINO_RAB", "1").strip().lower() not in ("0", "false", "no")


def _aibridge_dir() -> Path:
    """Same per-user directory the auth token lives in (mirrors protocol.py)."""
    if sys.platform == "win32":
        base = os.environ.get("LOCALAPPDATA") or str(Path.home())
    else:
        base = str(Path.home() / ".config")
    return Path(base) / "AIBridge"


def _deploy_rab() -> None:
    """Copy the packaged rab.py into the AIBridge dir so IronPython can import it."""
    try:
        src = Path(__file__).with_name("rab.py").read_text(encoding="utf-8")
        dst = _aibridge_dir() / "rab.py"
        dst.parent.mkdir(parents=True, exist_ok=True)
        if not dst.exists() or dst.read_text(encoding="utf-8") != src:
            dst.write_text(src, encoding="utf-8")
            logger.info("rab helper library deployed to %s", dst)
    except Exception as e:
        logger.warning("Could not deploy rab.py: %s", e)


if _RAB_ENABLED:
    _deploy_rab()

# Prepended to every execute_script payload (after the plugin's own rs/sc preamble).
# reload() keeps the in-Rhino copy fresh when the server ships a newer rab.py.
_RAB_BOOTSTRAP = (
    "import sys as _rabsys, os as _rabos\n"
    "_rabdir = _rabos.path.join(_rabos.environ.get('LOCALAPPDATA') or _rabos.path.expanduser('~/.config'), 'AIBridge')\n"
    "if _rabdir not in _rabsys.path:\n"
    "    _rabsys.path.insert(0, _rabdir)\n"
    "try:\n"
    "    import rab\n"
    "    rab = reload(rab)\n"
    "except Exception as _raberr:\n"
    "    rab = None\n"
    "    print('[rab] helper import failed: %s' % _raberr)\n"
)

# SDK v2: everything by keyword (the positional order changed), and version= or the
# server reports an empty version in serverInfo.
mcp = MCPServer(name="RhinoAIBridge", version=_VERSION)

def _tool(**options):
    return result_tool(mcp, result_adapter=_auto_thumbnail_content, **options)


# Helpers --------------------------------------------------
async def _exec(command: str, params: dict[str, Any]) -> dict:
    conn = await get_connection()
    resp = await conn.send_command(command, params)
    if not resp.ok:
        raise RhinoCommandError(resp.message, resp.result)
    return resp.result


# Opt-in per-call timing: RHINO_TIMING=1 adds elapsed_ms to every response.
# Off by default to keep responses token-lean.
_TIMING = os.environ.get("RHINO_TIMING", "").strip().lower() in ("1", "true", "yes")
# Even with timing off, always report calls slower than this (ms). 0 disables.
try:
    _SLOW_CALL_MS = int(os.environ.get("RHINO_SLOW_CALL_MS", "5000"))
except ValueError:
    _SLOW_CALL_MS = 5000


# Confirmations: ask the human before destructive operations ---------------------
# WHY: the server knows the blast radius and the model does not. The model sends
# delete_objects(["all"]) without knowing that resolves to 842 objects including
# hidden ones; restore_checkpoint silently discards everything built since the save.
# A generic ask_user tool would add little - the model can already ask in chat. So
# confirmation is used only where the SERVER has the missing fact, and it quotes it.
#
# Two kinds of client, and both must be protected:
#   1. A client that CAN elicit (either protocol era): the human is asked, quoting the
#      facts. The human's answer is authoritative - a model-supplied confirm=true does
#      NOT skip the question. Declined / cancelled / timed out -> the operation does NOT
#      run. A client that CLAIMED the capability but failed to ask -> also does not run
#      (fail closed: it said it could check with the human, so do not guess).
#   2. A client that CANNOT elicit (the user's own client): the first call of a large
#      delete / any restore does not run. It returns needs_confirmation with the dry-run
#      facts and the model must re-call with confirm=true, which it should only do if
#      that matches what the user asked for. The model is the only channel left to the
#      human, so the model is the back-channel here. (Before v4.17 such clients got NO
#      check at all.)
#
# Era mechanics (SDK v2 serves both from one MCPServer):
#   - 2026-07-28: stateless, no initialize. Elicitation is a Multi Round-Trip Request:
#     the resolver returns Elicit(...), the SDK answers the tools/call with an
#     InputRequiredResult, the client asks its user and retries with input_responses.
#     The resolver body re-runs each round; the SDK remembers the answer in request_state.
#   - <= 2025-11-25: ctx.elicit is a server->client request over the back-channel. We
#     make that call ourselves inside the resolver (not via Elicit) so we keep the
#     timeout and the fail-closed CONFIRMATION_FAILED mapping; letting the SDK do it
#     would turn a client failure into a protocol error instead of a refusal.
#   - A legacy client WITHOUT the elicitation capability must never reach the SDK's
#     resolver machinery: it raises MISSING_REQUIRED_CLIENT_CAPABILITY (a protocol
#     error) for an Elicit marker. We check the capability first and return a plain
#     _Gate instead, so that path is an ordinary tool result.
# This guards the structured tools only. execute_script can still delete anything:
# it is a safety net for the common path, not a security boundary.

try:
    _CONFIRM_DELETE_OVER = int(os.environ.get("RHINO_CONFIRM_DELETE_OVER", "25"))
except ValueError:
    _CONFIRM_DELETE_OVER = 25
# A person may have walked away. Treat silence as "no" rather than hanging the tool.
_CONFIRM_TIMEOUT_S = 300.0


class _Confirmation(BaseModel):
    confirm: bool = Field(description="Tick to go ahead. Leave unticked to cancel.")


class _Gate:
    """What a confirmation resolver decided when it did not hand an Elicit to the SDK.

    action: 'run'    - nothing to confirm, or already confirmed: go ahead
            'refuse' - do not run; `response` (if set) is what to return to the model
    verdict: how the confirmation went ('accepted', 'declined', 'cancelled', 'error',
             'model_confirmed', 'needs_confirmation') or None if nothing was asked
    """

    def __init__(self, action: str, response: Optional[dict] = None, verdict: Optional[str] = None):
        self.action = action
        self.response = response
        self.verdict = verdict


def _client_can_elicit(ctx: Any) -> bool:
    """True when the connected client declared form elicitation (either era).

    ctx.client_capabilities is filled from `initialize` on 2025-11-25 and from the
    per-request _meta on 2026-07-28. A bare `elicitation: {}` counts as form support;
    url-only does not (same rule the SDK's own resolver applies).
    """
    if ctx is None:
        return False
    try:
        caps = ctx.client_capabilities
        e = caps.elicitation if caps is not None else None
        return e is not None and (e.form is not None or e.url is None)
    except Exception:
        return False


def _is_modern_era(ctx: Any) -> bool:
    """True on 2026-07-28+, where elicitation must ride InputRequiredResult."""
    try:
        v = ctx.protocol_version
        return bool(v) and v >= "2026-07-28"   # ISO dates compare correctly as strings
    except Exception:
        return False


async def _confirm_legacy(ctx: Any, message: str) -> str:
    """Ask over the 2025-11-25 back-channel.
    Returns 'accepted', 'declined', 'cancelled' or 'error'."""
    try:
        res = await asyncio.wait_for(ctx.elicit(message=message, schema=_Confirmation),
                                     timeout=_CONFIRM_TIMEOUT_S)
    except asyncio.TimeoutError:
        return "cancelled"
    except Exception:
        logger.warning("Elicitation failed; refusing the destructive operation", exc_info=True)
        return "error"
    if res.action == "accept":
        return "accepted" if getattr(res.data, "confirm", False) else "declined"
    return "declined" if res.action == "decline" else "cancelled"


def _decide(outcome: Any) -> tuple[bool, Optional[str], Optional[dict]]:
    """Normalise what the SDK injected for a resolved parameter.

    Returns (may_run, verdict, response_if_refused). Anything unrecognised refuses:
    this is a safety gate, so surprises fail closed.
    """
    data = getattr(outcome, "data", None)
    if isinstance(data, _Gate):
        return data.action == "run", data.verdict, data.response
    action = getattr(outcome, "action", None)
    if action == "accept" and isinstance(data, _Confirmation):
        return (True, "accepted", None) if data.confirm else (False, "declined", None)
    if action == "decline":
        return False, "declined", None
    return False, "cancelled", None


async def _ask_or_gate(ctx: Any, message: str, *, confirm: bool, needs_confirmation: dict) -> Any:
    """Shared tail of both resolvers: the operation IS risky, so choose how to confirm.

    Returns an Elicit marker (modern era, client can elicit), or a _Gate.
    """
    if _client_can_elicit(ctx):
        if _is_modern_era(ctx):
            return Elicit(message, _Confirmation)          # SDK turns this into MRTR
        verdict = await _confirm_legacy(ctx, message)
        return _Gate("run" if verdict == "accepted" else "refuse", verdict=verdict)
    # The client cannot ask the human. The model is the only channel left.
    if confirm:
        return _Gate("run", verdict="model_confirmed")
    return _Gate("refuse", response=needs_confirmation, verdict="needs_confirmation")


def _needs_confirmation(what: str, facts: dict, consequence: str) -> dict:
    return {
        "status": "needs_confirmation",
        "error_code": "CONFIRMATION_REQUIRED",
        "message": f"Not done yet: {what} needs the user's go-ahead. Nothing has changed.",
        **facts,
        "hint": (f"{consequence} Re-call with confirm=true ONLY if this matches what the user "
                 "asked for. If the user did not ask to remove this much, ask them in chat "
                 "first and do not retry until they answer."),
    }


async def _delete_gate(params: DeleteInput, ctx: Context) -> Any:
    """Resolver for delete_objects: decide whether, and how, to ask."""
    if _CONFIRM_DELETE_OVER <= 0:
        return _Gate("run")
    can_elicit = _client_can_elicit(ctx)
    if params.confirm and not can_elicit:
        # The model vouches for it and no human channel exists: skip the dry run.
        return _Gate("run", verdict="model_confirmed")
    payload = params.model_dump(exclude={"confirm"})
    # Count with the plugin's own dry run: the SAME selector resolution the delete
    # uses, so the number the user sees is the number that would go.
    preview = await _exec_simple("delete_objects", {**payload, "dry_run": True})
    if preview.get("status") != "ok":
        return _Gate("refuse", response=preview)
    n = int(preview.get("count") or 0)
    wipes_scene = any(str(s).strip().lower() == "all" for s in params.object_ids)
    if not (n >= _CONFIRM_DELETE_OVER or (wipes_scene and n > 0)):
        return _Gate("run")
    layers = sorted({str(o.get("layer") or "") for o in preview.get("would_delete") or []} - {""})
    where = (f" on {len(layers)} layer(s): " + ", ".join(layers[:6])
             + (" ..." if len(layers) > 6 else "")) if layers else ""
    scope = "the ENTIRE scene" if wipes_scene else ", ".join(params.object_ids[:3])
    message = f"Delete {n} object(s) - {scope}{where}?"
    facts = {"would_delete_count": n,
             "scope": "entire scene" if wipes_scene else list(params.object_ids),
             "layers": layers}
    return await _ask_or_gate(
        ctx, message, confirm=params.confirm,
        needs_confirmation=_needs_confirmation(
            f"deleting {n} object(s) ({scope}{where})", facts,
            f"This would delete {n} object(s)."))


async def _restore_gate(name: str, confirm: bool, ctx: Context) -> Any:
    """Resolver for restore_checkpoint: a restore always replaces the whole scene."""
    can_elicit = _client_can_elicit(ctx)
    if confirm and not can_elicit:
        return _Gate("run", verdict="model_confirmed")
    summary = await _exec_simple("query_scene", {"scope": "summary"})
    if summary.get("error_code") == "RHINO_NOT_CONNECTED":
        return _Gate("refuse", response=summary)
    n = summary.get("total_objects")
    current = f"the current scene ({n} objects)" if isinstance(n, int) else "the current scene"
    message = (f"Restore checkpoint '{name}'? This replaces {current}; anything built "
               "since that checkpoint is lost unless you save a new checkpoint first.")
    facts = {"checkpoint": name, "current_object_count": n if isinstance(n, int) else None}
    return await _ask_or_gate(
        ctx, message, confirm=confirm,
        needs_confirmation=_needs_confirmation(
            f"restoring checkpoint '{name}' (replaces {current})", facts,
            "Restoring discards everything built since that checkpoint."))


def _client_report(ctx: Any) -> dict:
    """What the CONNECTED MCP client supports, as declared - not inferred.

    Both v4.16 features depend on the client, and both fail invisibly without it:
    - elicitation needs the client to declare the capability (at initialize on
      2025-11-25, in every request's _meta on 2026-07-28). Without it, large deletes
      and restores need an explicit confirm=true re-call from the model.
    - progress needs the client to attach a progress token to each tool call. The SDK's
      report_progress silently returns without one, so the plugin's frames arrive and
      are dropped, and the user sees nothing.
    Found necessary when a live delete in a real client ran with no dialog and
    there was no way to see why.
    """
    out: dict[str, Any] = {}
    if ctx is None:
        return {"known": False}
    try:
        out["mcp_protocol"] = ctx.protocol_version
    except Exception:
        pass
    try:
        # Legacy: from `initialize`. Modern: synthesised from the per-request _meta
        # envelope, and absent when the client sent no clientInfo.
        cp = ctx.session.client_params
        if cp is not None and cp.client_info is not None:
            out["name"] = cp.client_info.name
            out["version"] = cp.client_info.version
    except Exception:
        pass
    out["elicitation"] = _client_can_elicit(ctx)
    try:
        meta = ctx.request_context.meta
        # Legacy requests arrive with the SDK's snake_case key; a raw 2026-07-28 JSON-RPC
        # request carries the wire name. Accept both, never a bare bool (True aliases 1).
        tok = None if meta is None else meta.get("progress_token", meta.get("progressToken"))
        out["sends_progress_token"] = tok is not None and not isinstance(tok, bool)
    except Exception:
        out["sends_progress_token"] = False
    out["meaning"] = (
        ("Delete/restore confirmations WILL be shown to the user. " if out["elicitation"] else
         "No elicitation: large deletes and restores return needs_confirmation first and run "
         "only when re-called with confirm=true. ")
        + ("Long operations will show live progress." if out["sends_progress_token"] else
           "No progress token on this call: live progress will not be visible in this client.")
    )
    return out


def _not_confirmed(verdict: str, what: str) -> dict:
    return {
        "status": "cancelled",
        "error_code": "USER_DECLINED" if verdict in ("declined", "cancelled") else "CONFIRMATION_FAILED",
        "confirmation": verdict,
        "message": (f"Not done: the user did not confirm {what}."
                    if verdict != "error" else
                    f"Not done: the confirmation for {what} could not be shown."),
        "retry_hint": ("Do not retry on your own. Ask the user in chat what they want, and "
                       "narrow the selection if the scope was the concern."),
    }


def _progress_bridge(ctx: Any) -> Any:
    """Adapt plugin progress frames to MCP progress notifications.

    The reader task calls this synchronously, so it must return immediately and must
    not raise: ctx.report_progress is a coroutine, so it is fired off as a task and
    never awaited. Dropping a status update is always preferable to stalling the
    reader (which would delay every other in-flight response) or killing it.
    """
    if ctx is None:
        return None
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        return None

    def on_frame(frame: dict[str, Any]) -> None:
        pct = frame.get("percent")
        msg = frame.get("message") or frame.get("stage")
        if pct is None:
            return
        try:
            # total=100 so clients render a percentage rather than a bare counter.
            loop.create_task(ctx.report_progress(float(pct), 100.0, msg))
        except Exception:
            logger.debug("Could not forward progress frame", exc_info=True)

    return on_frame


def _connection_error(exc: Exception) -> dict:
    # Image-content lists bypass the tool's dict boundary, so normalize here too.
    return normalize_result({
        "status": "error",
        "error_code": "RHINO_NOT_CONNECTED",
        "message": f"Rhino is not connected: {exc}",
        "recoverable": True,
        "retry_hint": ERROR_CODES["RHINO_NOT_CONNECTED"]["fix"],
    })


async def _exec_simple(command: str, params: dict[str, Any], ctx: Any = None) -> dict:
    """Execute a command and return the raw result dict.

    Returns dict, not str: MCPServer serializes once on the way out.
    Phase 2: surfaces scene_version on every response so the model can use it as
    an etag for caching scene queries between turns.
    ctx: when a tool declares a MCPServer Context, progress frames from the plugin are
    forwarded to the client as MCP progress notifications (protocol 5.1). Optional
    everywhere - a plugin without the "progress" feature simply never emits one.
    """
    blocked = _check_safe_mode(command)
    if blocked:
        return blocked
    t0 = time.perf_counter() if _TIMING else 0.0
    t1 = time.perf_counter()
    try:
        conn = await get_connection()
        resp = await conn.send_command(command, {**params, "auto_thumbnail": _auto_thumbnails_enabled()},
                                       on_progress=_progress_bridge(ctx))
        if not resp.ok:
            return {"status": "error", "message": resp.message, **(resp.result or {}),
                    **({"warnings": resp.warnings} if resp.warnings else {})}
        result = dict(resp.result) if resp.result else {}
        if resp.warnings:
            result["warnings"] = resp.warnings
        _reattach_binary_image(result)
        result.setdefault("status", "ok")
        if resp.scene_version is not None and "scene_version" not in result:
            result["scene_version"] = resp.scene_version
        if _TIMING:
            result["elapsed_ms"] = round((time.perf_counter() - t0) * 1000, 1)
        elif _SLOW_CALL_MS and "elapsed_ms" not in result:
            # Always report timing for genuinely slow calls even when RHINO_TIMING is
            # off, so the model learns what is expensive instead of being surprised by
            # a timeout later (field report B).
            elapsed = (time.perf_counter() - t1) * 1000
            if elapsed >= _SLOW_CALL_MS:
                result["elapsed_ms"] = round(elapsed, 1)
                result["slow_call"] = True
        return result
    except RhinoConnectionError as e:
        return _connection_error(e)
    except RhinoCommandError as e:
        return {
            "status": "error",
            "error_code": "COMMAND_FAILED",
            "message": str(e),
            "recoverable": True,
            "retry_hint": "Check Rhino command diagnostics and simplify the inputs.",
        }


def _reattach_binary_image(result: dict) -> dict:
    """Re-encode protocol-5 binary image frames as base64, recursively.

    Raw bytes arrive out-of-band (flag 0x02) to avoid base64 inflation on the wire.
    They MUST be converted before the dict reaches MCPServer, which can only serialize
    JSON types. Batches need the recursive walk: protocol.send_batch shortcuts a
    single non-atomic command to a direct send, so an image can surface either at the
    top level or nested inside results[].
    """
    if not isinstance(result, dict):
        return result
    raw = result.pop("_image_raw", None)
    if raw is not None and "image_base64" not in result:
        result["image_base64"] = base64.b64encode(raw).decode("ascii")
        result.pop("image_binary", None)
        result.pop("image_bytes_length", None)
    subs = result.get("results")
    if isinstance(subs, list):
        for s in subs:
            _reattach_binary_image(s)
    return result


def _as_mcp_image(result: dict, key: str = "image_base64", default_format: str = "png") -> Image | dict:
    """Convert a plugin base64 image response into real MCP image content.

    Error dictionaries pass through unchanged so clients still see useful diagnostics.
    """
    if result.get("status") != "ok":
        return result
    b64 = result.get(key) or result.get("thumbnail_base64")
    if not b64:
        return result
    fmt = str(result.get("format") or default_format).lower()
    if fmt == "jpg":
        fmt = "jpeg"
    return Image(data=base64.b64decode(b64), format=fmt)


def _auto_thumbnails_enabled() -> bool:
    return os.environ.get("RHINO_AUTO_THUMBNAIL") == "1"


def _auto_thumbnail_content(result):
    """Strip legacy thumbnail text everywhere; emit opted-in previews as MCP images."""
    images = []

    def clean(value):
        if isinstance(value, dict):
            meta = {}
            for key, item in value.items():
                if isinstance(key, str) and key.startswith("thumbnail") and key.endswith("_base64"):
                    if item and _auto_thumbnails_enabled():
                        images.append(_as_mcp_image({"status": "ok", "thumbnail_base64": item},
                                                    default_format="jpeg"))
                else:
                    meta[key] = clean(item)
            return meta
        if isinstance(value, list):
            return [clean(item) for item in value]
        return value

    meta = clean(result)
    if not images:
        return meta
    return [*(meta if isinstance(meta, list) else [meta]), *images]


def _image_with_metadata(result: dict, key: str = "image_base64", default_format: str = "png") -> list[Any] | dict:
    """Return McNeel-style content: JSON metadata first, image second."""
    if result.get("status") != "ok":
        return result
    b64 = result.get(key) or result.get("thumbnail_base64")
    if not b64:
        return result
    fmt = str(result.get("format") or default_format).lower()
    if fmt == "jpg":
        fmt = "jpeg"
    meta = dict(result)
    meta.pop("image_base64", None)
    meta.pop("thumbnail_base64", None)
    meta["content"] = {"image": {"format": fmt, "bytes": result.get("bytes")}}
    return [meta, Image(data=base64.b64decode(b64), format=fmt)]


def _named_image_content(name: str, result: dict, key: str = "image_base64", default_format: str = "png") -> list[Any]:
    """Return [metadata, Image] for one named capture, or [error metadata] if capture failed."""
    if result.get("status") != "ok":
        err = dict(result)
        err["capture_name"] = name
        return [err]
    b64 = result.get(key) or result.get("thumbnail_base64")
    if not b64:
        meta = dict(result)
        meta["capture_name"] = name
        meta["content"] = {"image": None}
        return [meta]
    fmt = str(result.get("format") or default_format).lower()
    if fmt == "jpg":
        fmt = "jpeg"
    meta = dict(result)
    meta.pop("image_base64", None)
    meta.pop("thumbnail_base64", None)
    meta["capture_name"] = name
    meta["content"] = {"image": {"format": fmt, "bytes": result.get("bytes")}}
    return [meta, Image(data=base64.b64decode(b64), format=fmt)]


def _compare_base64_images(before_b64: str | None, after_b64: str | None) -> dict[str, Any]:
    """Best-effort image comparison using OpenCV when available."""
    if not before_b64 or not after_b64:
        return {"status": "unavailable", "message": "Missing before/after image data."}
    try:
        import cv2  # type: ignore
        import numpy as np  # type: ignore

        before = cv2.imdecode(np.frombuffer(base64.b64decode(before_b64), np.uint8), cv2.IMREAD_COLOR)
        after = cv2.imdecode(np.frombuffer(base64.b64decode(after_b64), np.uint8), cv2.IMREAD_COLOR)
        if before is None or after is None:
            return {"status": "unavailable", "message": "Could not decode one or both images."}
        if before.shape != after.shape:
            after = cv2.resize(after, (before.shape[1], before.shape[0]))
        diff = cv2.absdiff(before, after)
        gray = cv2.cvtColor(diff, cv2.COLOR_BGR2GRAY)
        mean_delta = float(gray.mean())
        changed_ratio = float((gray > 18).mean())
        _, png = cv2.imencode(".png", cv2.applyColorMap(gray, cv2.COLORMAP_INFERNO))
        return {
            "status": "ok",
            "mean_pixel_delta": round(mean_delta, 3),
            "changed_ratio": round(changed_ratio, 4),
            "diff_base64": base64.b64encode(png.tobytes()).decode("ascii"),
            "format": "png",
            "interpretation": "changed_ratio is the approximate fraction of pixels that changed visibly.",
        }
    except Exception as e:
        return {
            "status": "unavailable",
            "message": f"Image comparison requires numpy/opencv in the MCP environment: {e}",
        }


def _find_rhinocode() -> str | None:
    """Locate Rhino 8's rhinocode CLI."""
    found = shutil.which("rhinocode")
    if found:
        return found
    candidates = [
        Path(os.environ.get("ProgramFiles", r"C:\Program Files")) / "Rhino 8" / "System" / "rhinocode.exe",
        Path(os.environ.get("ProgramFiles", r"C:\Program Files")) / "Rhino 8" / "System" / "rhinocode",
    ]
    for candidate in candidates:
        if candidate.exists():
            return str(candidate)
    return None


# execute_python3 harness ----------------------------------------------------
# WHY THIS EXISTS: `rhinocode script` hands the file to Rhino's script server and
# returns after ~1s - it does NOT wait for the script, and it never relays the
# script's output or its exit status. Measured on Rhino 8.18: print() output is
# lost, a script that raises still yields exit code 0 with empty stderr (so a crashed
# geometry script was reported as status "ok"), and timeout_seconds governed nothing.
#
# So the user's code runs inside this harness, which captures stdout/stderr and any
# exception and writes them to a result file atomically (tmp + os.replace, so a
# half-written file is never read). The server then polls for that file within the
# timeout. This is CPython 3 inside Rhino, not IronPython - rab.py's ASCII/no-f-string
# rules do not apply here, but placeholders are substituted with str.replace rather
# than str.format so the harness's own braces need no escaping.
_PY3_HARNESS = r'''
import io, json, os, sys, traceback
_USER = __USER__
_RESULT = __RESULT__
_out, _err = io.StringIO(), io.StringIO()
_saved = (sys.stdout, sys.stderr)
_rec = {"ok": True, "traceback": None, "exit_code": None}
sys.stdout, sys.stderr = _out, _err
try:
    with open(_USER, encoding="utf-8") as _f:
        _src = _f.read()
    exec(compile(_src, _USER, "exec"), {"__name__": "__main__", "__file__": _USER})
except SystemExit as _e:
    _rec["exit_code"] = _e.code
    if _e.code not in (None, 0):
        _rec["ok"] = False
        _rec["traceback"] = "SystemExit: %r" % (_e.code,)
except BaseException:
    _rec["ok"] = False
    _t, _v, _tb = sys.exc_info()
    # Skip the harness's own exec frame so the traceback starts in the user's file.
    _rec["traceback"] = "".join(traceback.format_exception(_t, _v, _tb.tb_next if _tb else None))
finally:
    # Rhino's script server is long-lived: leaving stdout redirected would swallow
    # output for every later script in the session.
    sys.stdout, sys.stderr = _saved
_rec["stdout"] = _out.getvalue()
_rec["stderr"] = _err.getvalue()
with open(_RESULT + ".tmp", "w", encoding="utf-8") as _f:
    json.dump(_rec, _f)
os.replace(_RESULT + ".tmp", _RESULT)
'''

# Keep responses token-lean: a runaway print loop should not flood the context.
_PY3_OUTPUT_CAP = 50_000


def _py3_harness(user_path: str, result_path: str) -> str:
    return (_PY3_HARNESS
            .replace("__USER__", repr(user_path))
            .replace("__RESULT__", repr(result_path)))


def _cap_output(text: str) -> tuple[str, bool]:
    if len(text) <= _PY3_OUTPUT_CAP:
        return text, False
    return text[:_PY3_OUTPUT_CAP] + f"\n... [truncated {len(text) - _PY3_OUTPUT_CAP} chars]", True


async def _await_result_file(path: str, deadline: float, poll: float = 0.1) -> dict | None:
    """Poll for the harness result until the deadline. None means it never arrived."""
    while True:
        if os.path.exists(path):
            try:
                with open(path, encoding="utf-8") as f:
                    return orjson.loads(f.read())
            except (OSError, ValueError):
                pass  # os.replace makes this near-impossible; retry once more below
        if time.monotonic() >= deadline:
            return None
        await asyncio.sleep(poll)


async def _run_process(args: list[str], timeout_seconds: int) -> dict[str, Any]:
    """Run a subprocess without blocking the MCP event loop."""
    def _run() -> subprocess.CompletedProcess[str]:
        return subprocess.run(args, capture_output=True, text=True, timeout=timeout_seconds)

    try:
        proc = await asyncio.to_thread(_run)
        return {
            "returncode": proc.returncode,
            "stdout": proc.stdout.strip(),
            "stderr": proc.stderr.strip(),
        }
    except subprocess.TimeoutExpired:
        return {
            "returncode": -1,
            "stdout": "",
            "stderr": f"Timed out after {timeout_seconds}s",
        }


async def _developer_mode_required() -> tuple[dict | None, dict]:
    """Block code execution unless the Rhino plugin is currently in Developer mode.

    Returns (error_or_None, ping_data) so callers can reuse the health probe
    instead of paying for a second ping round-trip.
    """
    blocked = _check_safe_mode("execute_python3")
    if blocked:
        return blocked, {}
    ping = await _exec_simple("ping", {})
    if ping.get("status") != "ok":
        return ping, ping
    mode = str(ping.get("mode") or "").lower()
    if mode != "developer":
        return {
            "status": "error",
            "error_code": "MODE_BLOCKED",
            "message": "execute_python3 requires Developer mode in Rhino because it can run arbitrary code.",
            "current_mode": mode or "unknown",
            "retry_hint": "Run AIBridge in Rhino and choose Developer mode, then retry.",
        }, ping
    return None, ping


def _parse_rhino_version(raw: Any) -> tuple[int, int] | None:
    """Parse Rhino version strings like '8.9.24194.18121' into (8, 9)."""
    try:
        parts = str(raw or "").split(".")
        if len(parts) < 2:
            return None
        return int(parts[0]), int(parts[1])
    except (TypeError, ValueError):
        return None


async def _exec_batch(
    commands: list[dict[str, Any]],
    atomic: bool = True,
    stop_on_error: Optional[bool] = None,
    ctx: Any = None,
) -> dict:
    """Phase 3 - execute a batch with optional atomic semantics."""
    for i, command in enumerate(commands):
        tool_name = command.get("type", "") if isinstance(command, dict) else ""
        blocked = _check_safe_mode(tool_name)
        if blocked:
            blocked["batch_index"] = i
            blocked["op_index"] = i + 1
            return blocked
        # Script sub-ops get the same rab bootstrap as the standalone tool.
        if _RAB_ENABLED and tool_name in ("execute_script", "run_python"):
            sub = command.get("params")
            if isinstance(sub, dict):
                code = sub.get("code") or sub.get("script")
                if isinstance(code, str) and not code.startswith(_RAB_BOOTSTRAP):
                    sub.pop("script", None)
                    sub["code"] = _RAB_BOOTSTRAP + code
    try:
        conn = await get_connection()
        resp = await conn.send_batch(
            commands, atomic=atomic, stop_on_error=stop_on_error,
            auto_thumbnail=_auto_thumbnails_enabled(),
            on_progress=_progress_bridge(ctx))
        result = dict(resp.result) if resp.result else {}
        if resp.warnings:
            result["warnings"] = resp.warnings
        # A single non-atomic sub-command is sent as a direct command, so an
        # image-returning op (capture, section_preview) can bring back a binary
        # frame here too. Without this the raw bytes reach MCPServer and blow up
        # serialization with "invalid utf-8 sequence".
        _reattach_binary_image(result)
        result.setdefault("status", resp.status)
        if resp.message:
            result.setdefault("message", resp.message)
        if resp.scene_version is not None and "scene_version" not in result:
            result["scene_version"] = resp.scene_version
        return result
    except RhinoConnectionError as e:
        return _connection_error(e)
    except RhinoCommandError as e:
        return {"status": "error", "error_code": "COMMAND_FAILED", "message": str(e), "recoverable": True}


# Tool annotation hints for the MCP client.
RO = {"readOnlyHint": True, "destructiveHint": False, "idempotentHint": True, "openWorldHint": False}
WR = {"readOnlyHint": False, "destructiveHint": False, "idempotentHint": False, "openWorldHint": False}
WI = {"readOnlyHint": False, "destructiveHint": False, "idempotentHint": True, "openWorldHint": False}
DE = {"readOnlyHint": False, "destructiveHint": True, "idempotentHint": True, "openWorldHint": False}


# Input Models --------------------------------------------------
class Empty(BaseModel):
    model_config = ConfigDict(extra="forbid")


class QuerySceneInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    scope: str = "objects"  # objects | layers | summary | scene
    filter: dict[str, Any] = Field(default_factory=dict)
    detail: str = "summary"  # ids | summary | full
    limit: int = Field(default=80, ge=1, le=500)
    # format: 'rows' (objects as dicts) or 'columnar' (parallel arrays: ids/names/layers/types/bboxes - 40-60% fewer tokens on large listings).
    format: str = Field(
        default="rows",
        description='rows: dicts; columnar: parallel ids/names/layers/types/bboxes.',
    )


class CreateObjectInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    # type: What to create. Architectural: wall, slab/floor, column, opening/window/door, roof, massing/building_mass, core. Primitives: point, line, polyline, circle, arc, ellipse, curve, box, sphere, cone, cylinder, surface.
    type: str = Field(
        default="box",
        description=(
            'wall, slab/floor, column, opening/window/door, roof, massing/building_mass, core; point, line, polyline, circle, arc, ellipse, curve, box, sphere, cone, cylinder, surface.'
        ),
    )
    # params: Type-specific parameters. ALL EXAMPLES BELOW ARE IN MILLIMETRES - values are raw model units, never auto-converted. Check ping.unit_system first and scale accordingly (a metres document wants 6.0, not 6000). Examples: box {origin:[0,0,0], size_x:6000, size_y:6000, size_z:3000}; wall {start_point:[0,0,0], end_point:[6000,0,0], height:3000, thickness:200}; massing {footprint:[[0,0,0],[30000,0,0],[30000,18000,0],[0,18000,0]], levels:4, level_height:3600} or level_heights:[4200,3600,3600,3600] for variable floors (total = massing height); core {boundary:[[9000,6000,0],[15000,6000,0],[15000,12000,0],[9000,12000,0]], height:14400}.
    params: dict[str, Any] = Field(
        default_factory=dict,
        description=(
            'box:{origin,size_x,size_y,size_z}; wall:{start_point,end_point,height,thickness}; massing:{footprint,levels,level_height} or level_heights (sum=height); core:{boundary,height}. Points: [x,y,z].'
        ),
    )
    layer: Optional[str] = None
    name: Optional[str] = None
    color: Optional[list[int]] = None
    measure: bool = False
    translation: Optional[list[float]] = None
    rotation: Optional[list[float]] = None
    scale: Optional[Any] = None


class TransformObjectsInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    object_ids: list[str] = Field(..., min_length=1)
    # operations: Optional sequence. Each op has type move/rotate/scale/mirror/array/align_to_grid. Example: [{type:'move', translation:[3000,0,0]}, {type:'array', count_x:4, spacing_x:8000}].
    operations: list[dict[str, Any]] = Field(
        default_factory=list,
        description=(
            '{type,...}: move/rotate/scale/mirror/array/align_to_grid; keys match shorthand.'
        ),
    )
    copy_objects: bool = Field(False, alias="copy")
    translation: Optional[list[float]] = None
    angle_degrees: Optional[float] = None
    center: Optional[list[float]] = None
    axis: Optional[list[float]] = None
    scale_factor: Optional[float] = None
    base_point: Optional[list[float]] = None
    mirror_plane_start: Optional[list[float]] = None
    mirror_plane_end: Optional[list[float]] = None
    count_x: Optional[int] = None
    count_y: Optional[int] = None
    spacing_x: Optional[float] = None
    spacing_y: Optional[float] = None


class ModifyObjectInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    id: Optional[str] = None
    object_id: Optional[str] = None
    name: Optional[str] = None
    new_name: Optional[str] = None
    new_color: Optional[list[int]] = None
    new_layer: Optional[str] = None
    visible: Optional[bool] = None
    translation: Optional[list[float]] = None
    rotation: Optional[list[float]] = None
    scale: Optional[Any] = None


class BatchSubCommand(BaseModel):
    # One sub-command inside a batch. The plugin routes on `type`; `params` is passed verbatim.
    #
    # `type` must be one of the plugin command names - same names as the MCP tools
    # (create_object, derive_floors_from_mass, create_core, transform_objects, modify_object,
    # delete_objects, query_scene, setup_arch_layers, batch_layer_visibility, execute_script,
    # undo, ...) plus any legacy commands listed in rhino://capabilities.
    #
    # `params` is the argument dict exactly as you'd pass to the corresponding standalone tool,
    # EXCEPT that any string value may start with a `$N` reference to resolve to a prior result:
    #     "$1"                -> whole result dict of op 1
    #     "$1.object_ids[0]"  -> first GUID from op 1
    #     "$2.mass_id"        -> mass_id field from op 2
    #     "$3.bounding_box.min" -> nested path
    model_config = ConfigDict(extra="forbid")
    # type: Plugin command name. Same names as the MCP tools: create_object, derive_floors_from_mass, create_core, transform_objects, modify_object, delete_objects, query_scene, report_areas, place_openings_on_facade, align_to_grid, setup_arch_layers, batch_layer_visibility, create_layer, capture_viewport, set_view, set_display_mode, select_objects, get_cross_section, boolean_operation, execute_script, undo. Legacy commands also accepted.
    type: str = Field(
        ...,
        description=(
            'Command, including hidden/legacy: rhino://capabilities.'
        ),
    )
    # params: Arguments for the command - same shape as calling the tool standalone. Any string value may be a $N reference to a prior op's result, e.g. '$1.object_ids[0]' or '$2.mass_id'.
    params: dict[str, Any] = Field(
        default_factory=dict,
        description=(
            'Unwrapped arguments; strings accept $N.path[i] for prior results (N is 1-based).'
        ),
    )


class BatchCommandInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    # commands: Ordered list of sub-commands. Each has a `type` (the plugin command name) and a `params` dict. Reference earlier results with $N paths in param values.
    commands: list[BatchSubCommand] = Field(
        ...,
        min_length=1,
    )
    atomic: bool = True
    stop_on_error: Optional[bool] = None


class DeriveFloorsFromMassInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    mass_id: str
    level_heights: list[float] = Field(default_factory=list)
    levels: Optional[int] = None
    level_height: float = Field(default=3000, gt=0)
    slab_thickness: float = Field(default=250, gt=0)
    start_z: Optional[float] = None
    layer: Optional[str] = "Slab"


class CreateCoreInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    boundary: list[list[float]] = Field(..., min_length=3)
    height: float = Field(default=3000, gt=0)
    z_level: Optional[float] = None
    wall_thickness: float = Field(default=200, gt=0)
    walls: list[dict[str, Any]] = Field(default_factory=list)
    modules: list[dict[str, Any]] = Field(default_factory=list)
    punch_through: list[str] = Field(default_factory=list)
    wall_layer: Optional[str] = "Core::Walls"
    shaft_layer: Optional[str] = "Core::Shafts"


class PlaceOpeningsInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    wall_ids: list[str] = Field(..., min_length=1)
    rhythm: float = Field(default=3000, gt=0)
    sill: float = 900
    head: float = 2400
    width: float = Field(default=1200, gt=0)
    height: Optional[float] = None
    margin: Optional[float] = None
    layer: Optional[str] = "Opening"


class AlignGridInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    object_ids: list[str] = Field(..., min_length=1)
    grid_spacing: float = Field(default=1000, gt=0)
    snap_z: bool = False


class ReportAreasInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    # scope: Restrict to a selector ('by_layer:Building', 'by_name:slab', GUIDs). Default: whole document.
    scope: Any = Field(None, description='Selector/GUIDs; null means whole document.')
    # mode: 'fast' (default) integrates volume only for closed solids; 'exact' integrates every Brep. On a large model exact can take minutes - raise timeout_seconds with it.
    mode: str = Field("fast", description='fast: volume only for closed solids; exact: every Brep (may take minutes; raise timeout).')
    # max_volume_computations: Cap on volume integrations in fast mode (default 1500).
    max_volume_computations: Optional[int] = Field(None, ge=1, description='Fast-mode integration cap; null uses 1500.')
    # timeout_seconds: Override the execution budget for this call.
    timeout_seconds: Optional[int] = Field(None, ge=5, le=600)
    by: str = "layer"  # layer | level | name
    level_height: float = Field(default=3000, gt=0)


class LayerInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    name: str
    color: Optional[list[int]] = None
    visible: bool = True
    locked: bool = False
    parent: Optional[str] = None


class SetupLayersInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    prefix: str = ""


class BatchLayerVisInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    show: list[str] = Field(default_factory=list)
    hide: list[str] = Field(default_factory=list)
    isolate: Optional[str] = None


class ObjectIdInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    object_id: str = Field(..., min_length=1)


class ObjectIdsInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    object_ids: list[str] = Field(..., min_length=1)


class MeasureDistInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    point_a: list[float]
    point_b: list[float]


class CheckIntInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    object_id_a: str
    object_id_b: str


class ValidateInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    object_ids: list[str] = Field(default_factory=list)
    # layer: Validate only this layer.
    layer: Optional[str] = Field(None)
    # name_pattern: Validate only objects whose name matches (trailing * allowed).
    name_pattern: Optional[str] = Field(None, description='Name filter; trailing * allowed.')
    # since_version: Validate only objects added/modified since this tracker version (from get_tracker_version). The usual case: check what you just built.
    since_version: Optional[int] = Field(None, description='Only objects added/modified since tracker version.')
    # expect_shells: True when open geometry is intentional (single-surface roofs, vault webs, glazing). Open breps are then reported separately instead of as issues.
    expect_shells: bool = Field(False, description='Report intentional open Breps separately from issues.')
    # max_checks: Cap on objects inspected per call.
    max_checks: int = Field(500, ge=1, le=20000)


class AssertGeometryInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    # assertions: Post-conditions to check. Each is {kind, selector, ...}. Kinds:
    #   bbox      - {selector, z_max/z_min/x_max/x_min/y_max/y_min, tol} union bbox of the selection
    #   envelope  - {selector, box:[[minx,miny,minz],[maxx,maxy,maxz]], tol} everything must fit inside
    #   count     - {selector, expect} or {selector, min, max}
    #   count_delta - {since_version, expect} added minus deleted since that tracker version
    #   watertight- {selector} every match must be a closed valid solid
    #   supported - {selector, max_gap} nothing may float
    # Selectors: 'all', 'by_layer:Name', 'by_name:Prefix', 'last_created', 'selected', or GUIDs.
    assertions: list[dict[str, Any]] = Field(
        ...,
        min_length=1,
        description=(
            'Each {kind,selector,...}. bbox:{x_min/x_max/y_min/y_max/z_min/z_max,tol}; envelope:{box:[[minx,miny,minz],[maxx,maxy,maxz]],tol}; count:{expect} or {min,max}; count_delta:{since_version,expect} (added-deleted); watertight:{}; supported:{max_gap}. Selectors: all/by_layer:Name/by_name:Prefix/last_created/selected/GUIDs. Distances use model units.'
        ),
    )


class AssertDimensionsInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    # targets: Dimensions to check, each {label, selector, measure, target, tol}. measure: length_x | width_y | height | top_z | base_z | span | clear_between (clear_between takes axis='x'|'y' and reports the smallest gap between objects). Omit `target` to just measure. Example: [{'label':'nave width','selector':'by_layer:Nave::Piers','measure':'clear_between','axis':'x','target':12500,'tol':50}]
    targets: list[dict[str, Any]] = Field(
        ...,
        min_length=1,
        description=(
            'Each {label,selector,measure,target?,tol}; measure: length_x/width_y/height/top_z/base_z/span/clear_between. clear_between requires axis x/y and returns smallest inter-object gap. Omit target to measure only. Model units.'
        ),
    )


class CaptureElevationsInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    # views: Any of n/s/e/w, plan, hero.
    views: list[str] = Field(default_factory=lambda: ["n", "s", "e", "w", "plan", "hero"],
                             description='n/s/e/w/plan/hero.')
    # fit: What to frame - selector or {selector, margin}.
    fit: Any = Field("all", description='Selector or {selector,margin}.')
    # exclude_layers: Layers excluded from the FIT (not hidden). Use for a site slab that would otherwise dominate every view.
    exclude_layers: list[str] = Field(default_factory=list,
                                      description='Exclude from fit, without hiding.')
    width: int = 1200
    height: int = 800
    display_mode: Optional[str] = None
    margin: float = Field(0.05, ge=0.0, le=0.5)
    # max_bytes: Per-image byte cap. Lower it when requesting many views.
    max_bytes: Optional[int] = Field(None, description='Per-image byte cap.')


class FindUnsupportedInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    # selector: Scope: 'all', 'by_layer:Name', 'by_name:Prefix', 'last_created', or GUIDs.
    selector: list[str] = Field(default_factory=lambda: ["all"], description='all/by_layer:Name/by_name:Prefix/last_created/GUIDs.')
    # max_gap: Largest acceptable gap under an object, in model units. Default ~10x document tolerance.
    max_gap: Optional[float] = Field(None, description='Model units; null uses ~10x document tolerance.')


class SectionPreviewInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    # axis: Cut plane normal: 'x', 'y' or 'z'.
    axis: str = Field("x", description='Plane normal: x/y/z.')
    # station: Coordinate along the axis to cut at. Defaults to the scene centre.
    station: Optional[float] = Field(None, description='Axis coordinate in model units; null uses scene center.')
    width: int = 900
    height: int = 700
    # display_mode: Display mode for the cut view (e.g. 'Technical', 'Shaded').
    display_mode: Optional[str] = Field(None)
    format: str = "auto"
    quality: int = Field(80, ge=1, le=100)
    # as_json: Return base64 JSON instead of MCP image content.
    as_json: bool = Field(False, description='Base64 JSON instead of image content.')


class WriteModuleInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    # name: Module name without .py (letters, digits, underscore). Import it as `import <name>`.
    name: str = Field(..., description='Without .py; letters/digits/underscore.')
    # source: Full Python source. IronPython 2 syntax if you will use it from execute_script.
    source: str = Field(..., description='Python source; IronPython 2 for execute_script.')
    # overwrite: Replace an existing module of the same name.
    overwrite: bool = Field(True)


class ModuleNameInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    name: str


class DetectClashesInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    # object_ids: Scope to these objects (GUIDs or selectors like 'by_layer:Name'); empty = every solid in the scene.
    object_ids: list[str] = Field(default_factory=list, description='GUIDs/selectors; empty=all solids.')
    # layer: Restrict the scope to objects on this layer.
    layer: Optional[str] = Field(default=None)
    # tolerance: Intersection tolerance in model units; defaults to the document absolute tolerance.
    tolerance: Optional[float] = Field(default=None, description='Model units; null=document tolerance.')
    # max_checks: Cap on Brep-Brep narrow-phase tests after the RTree broad phase.
    max_checks: int = Field(default=1500, ge=1, le=20000, description='Brep test cap after bbox filtering.')
    # include_touching: Include surface-touching contacts, not just hard solid interpenetrations.
    include_touching: bool = Field(default=True)
    # solid_overlap: Classify hard interpenetration vs touch via boolean-intersection volume (a bit slower).
    solid_overlap: bool = Field(default=True, description='Boolean volume: penetration vs touch (slower).')


class SemanticSelectInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    # type: Element type: wall, slab, column, core, facade, opening (windows/doors), stair, massing, or 'all'.
    type: Optional[str] = Field(default=None, description='wall/slab/column/core/facade/opening (window/door)/stair/massing/all.')
    # level: Level index to filter to (from analyze_architecture / get_level_summary).
    level: Optional[int] = Field(default=None)
    # orientation: Facing direction: N, NE, E, SE, S, SW, W, NW (or words like 'south'). +Y is treated as North.
    orientation: Optional[str] = Field(default=None, description='N/NE/E/SE/S/SW/W/NW or words; +Y=North.')
    # select: Also select the matching objects in Rhino.
    select: bool = Field(default=True)
    # clear_selection: Clear the current selection first (when select=True).
    clear_selection: bool = Field(default=True)


class DeleteInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    # object_ids: GUIDs to delete, or selectors: 'all', 'by_layer:Layer', 'by_name:Pattern', 'selected'.
    object_ids: list[str] = Field(..., description='GUIDs or all/by_layer:Layer/by_name:Pattern/selected.')
    # confirm: Only set true after a needs_confirmation response, and only if the user really asked to delete this much. Ignored when the user is asked directly.
    confirm: bool = Field(False, description='Only after needs_confirmation and user-requested deletion; cannot bypass elicitation.')


class CameraViewInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    # location: Temporary camera position [x, y, z].
    location: Optional[list[float]] = Field(None)
    # target: Temporary camera target [x, y, z].
    target: Optional[list[float]] = Field(None)
    # direction: Camera look direction. Use with target + distance.
    direction: Optional[list[float]] = Field(None, description='With target+distance.')
    # distance: Distance from target when direction is supplied.
    distance: Optional[float] = Field(None)
    # projection: 'perspective' | 'parallel'. Defaults to current.
    projection: Optional[str] = Field(None, description='perspective/parallel; null=current.')
    # lens_length: Lens focal length in mm. 50=normal, 24=wide, 135=tele.
    lens_length: Optional[float] = Field(None)
    # box_min: Bounding box min [x,y,z] to frame.
    box_min: Optional[list[float]] = Field(None)
    # box_max: Bounding box max [x,y,z] to frame.
    box_max: Optional[list[float]] = Field(None)


class CaptureInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    width: int = 800
    height: int = 600
    max_bytes: int = 800000
    format: str = "auto"   # "auto" | "png" | "jpeg"
    quality: int = Field(default=80, ge=1, le=100)
    # restore_state: Restore viewport camera and display mode after capture. Default True - the AI can inspect the model from any angle without disrupting the user's current view.
    restore_state: bool = Field(default=True)
    # view: Temporarily switch to this named view before capturing (Top, Front, Right, Perspective, etc.). For camera overrides, pass {location:[x,y,z], target:[x,y,z], projection:'parallel|perspective'} or use capture_inspection_view.
    view: Optional[str | CameraViewInput] = Field(
        default=None,
        description=(
            'View name or temporary camera.'
        ),
    )
    # display_mode: Temporarily switch to this display mode before capturing (Wireframe, Shaded, Rendered, Arctic, etc.). Restored if restore_state=True.
    display_mode: Optional[str] = Field(default=None)
    # annotate: Include structured capture annotations: selected labels, bounding boxes, and layer colors.
    annotate: bool = Field(default=False, description='Labels, bboxes, layer colors.')
    # annotation_scope: 'selected' or 'visible'. Visible is capped by max_annotations.
    annotation_scope: str = Field(default="selected", description='selected/visible.')
    max_annotations: int = Field(default=20, ge=0, le=200)
    # as_json: Return the full JSON payload (base64 + metadata) instead of MCP image content. For clients that cannot render image blocks.
    as_json: bool = Field(default=False, description='Base64+metadata instead of image.')
    # fit: Frame a selection to the requested output aspect - use this instead of guessing a camera. Accepts a selector ('all', 'by_layer:Massing', 'by_name:tower', 'selected', or GUIDs), or {selector: ..., margin: 0.04}. width/height define the aspect. Because the camera is derived from the selection's bounding box it is exact and repeatable: the same fit always frames identically. NOTE: it frames the axis-aligned BOUNDING BOX, so a tall tower on a wide flat site leaves visible slack - the box is tight, the geometry inside it is not. Fit a sub-selection (fit='by_name:tower') to fill the frame with what you actually want to see. fit sets distance and frustum only; it does not choose a view DIRECTION - set that with set_camera or view= first, then fit.
    fit: Any = Field(
        default=None,
        description=(
            'all/by_layer:Name/by_name:Pattern/selected/GUIDs or {selector,margin:0.04}. Axis-aligned bbox fit to output aspect (includes site); set view direction first.'
        ),
    )
    # lens_length: Camera focal length in mm for this capture (50 normal, 24 wide, 135 tele). Ignored in parallel projection.
    lens_length: Optional[float] = Field(default=None)


class InspectionCaptureInput(CaptureInput):
    model_config = ConfigDict(extra="forbid")
    # location: Temporary camera position [x, y, z].
    location: Optional[list[float]] = Field(None)
    # target: Temporary camera target [x, y, z].
    target: Optional[list[float]] = Field(None)
    # direction: Camera look direction. Use with target + distance.
    direction: Optional[list[float]] = Field(None, description='Look direction; use with target+distance.')
    # distance: Distance from target when direction is supplied.
    distance: Optional[float] = Field(None)
    # projection: 'perspective' | 'parallel'. Defaults to current.
    projection: Optional[str] = Field(None, description='perspective/parallel; null keeps current.')
    # lens_length: Lens focal length in mm. 50=normal, 24=wide, 135=tele.
    lens_length: Optional[float] = Field(None)
    # box_min: Bounding box min [x,y,z] to frame.
    box_min: Optional[list[float]] = Field(None)
    # box_max: Bounding box max [x,y,z] to frame.
    box_max: Optional[list[float]] = Field(None)


class ReviewCaptureInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    # views: Review views to capture. Options: hero, plan, front, right, left, back, detail.
    views: list[str] = Field(
        default_factory=lambda: ["hero", "plan", "front", "right", "detail"],
        description='hero/plan/front/right/left/back/detail.',
    )
    width: int = 1100
    height: int = 800
    max_bytes: int = 850000
    format: str = "auto"
    quality: int = Field(default=78, ge=1, le=100)
    # display_mode: Temporary display mode for all captures.
    display_mode: Optional[str] = Field(default=None)
    include_annotations: bool = True
    # annotation_scope: 'selected' or 'visible'.
    annotation_scope: str = Field(default="selected", description='selected/visible.')
    max_annotations: int = Field(default=25, ge=0, le=200)
    # target: Optional target point for hero/detail cameras.
    target: Optional[list[float]] = Field(None)
    # distance: Optional camera distance for hero view.
    distance: Optional[float] = Field(None)
    # box_min: Optional bbox min for detail framing.
    box_min: Optional[list[float]] = Field(None)
    # box_max: Optional bbox max for detail framing.
    box_max: Optional[list[float]] = Field(None)


class BeforeAfterInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    commands: list[BatchSubCommand]
    atomic: bool = True
    stop_on_error: Optional[bool] = None
    capture: CaptureInput = Field(default_factory=lambda: CaptureInput(width=1000, height=720, max_bytes=850000, annotate=True))
    include_diff_image: bool = True


class ViewInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    view_name: str


class DisplayInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    mode: str


class SelectInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    object_ids: list[str]
    clear_selection: bool = True


class CrossSectionInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    object_id: str
    z_height: float
    layer: Optional[str] = None
    name: Optional[str] = None


class SectionProfileInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    object_id: str
    z_height: float = 0.0
    samples: int = Field(80, ge=8, le=300)


class SilhouetteInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    object_ids: Optional[list[str]] = None
    # view: top | front | right | left. Returns cheap SVG/polyline feedback.
    view: str = Field("front", description='top/front/right/left.')


class LoftInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    curve_ids: list[str]
    loft_type: int = Field(0, description="0 Normal, 1 Loose, 2 Tight, 3 Straight.")
    closed: bool = False
    layer: Optional[str] = None
    name: Optional[str] = None
    measure: bool = False


class Sweep1Input(BaseModel):
    model_config = ConfigDict(extra="forbid")
    rail_id: str
    profile_ids: list[str]
    layer: Optional[str] = None
    name: Optional[str] = None


class Sweep2Input(BaseModel):
    model_config = ConfigDict(extra="forbid")
    rail1_id: str
    rail2_id: str
    profile_ids: list[str]
    layer: Optional[str] = None
    name: Optional[str] = None


class PipeInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    curve_id: str
    radius: float
    cap: bool = True
    layer: Optional[str] = None
    name: Optional[str] = None


class ExtrudeCurveInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    curve_id: str
    direction: list[float]
    cap: bool = True
    layer: Optional[str] = None
    name: Optional[str] = None
    measure: bool = False


class NetworkSurfaceInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    curve_ids: list[str]
    layer: Optional[str] = None
    name: Optional[str] = None
    measure: bool = False


class SpherePatchInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    center: list[float] = Field(default_factory=lambda: [0.0, 0.0, 0.0])
    radius: float = 1000.0
    u_start_deg: float = -45.0
    u_end_deg: float = 45.0
    v_start_deg: float = -20.0
    v_end_deg: float = 45.0
    u_count: int = Field(12, ge=4, le=64)
    v_count: int = Field(8, ge=4, le=64)
    layer: Optional[str] = None
    name: Optional[str] = None
    measure: bool = False


class TrimWithPlanesInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    object_id: str
    planes: list[Any] = Field(..., description="Each plane is {origin:[x,y,z], normal:[x,y,z]} or [a,b,c,d].")
    delete_input: bool = True
    auto_checkpoint: bool = True
    layer: Optional[str] = None
    name: Optional[str] = None


class BooleanInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    operation: str
    object_id_a: str
    object_id_b: str
    delete_input: bool = True


class ScriptInput(BaseModel):
    model_config = ConfigDict(extra="forbid", populate_by_name=True)
    # code: Python code to run inside Rhino. Alias: script.
    code: str = Field(..., description='IronPython 2 source; alias: script.')
    undo_name: Optional[str] = None
    default_layer: Optional[str] = None
    # auto_checkpoint: Legacy switch: False is the same as checkpoint='off'.
    auto_checkpoint: bool = Field(
        default=True,
        description="Legacy: false means checkpoint='off'.",
    )
    # checkpoint: Snapshot policy for this call: 'auto' (default - skipped automatically when the scene hasn't changed, throttled on large documents), 'off' (read-only audits, diagnostics, anything that creates nothing), or 'force' (always snapshot, e.g. before a risky boolean). Full .3dm writes are expensive on big models - use 'off' for scripts that only measure or print.
    checkpoint: Optional[str] = Field(
        default=None,
        description=(
            'auto: skip unchanged scenes, throttle large documents; off: no snapshot (read-only scripts); force: always snapshot. Null uses auto.'
        ),
    )
    # rollback_on_error: If True, delete live objects created by a script that returns failure.
    rollback_on_error: bool = Field(
        default=False,
        description='Delete objects created by a failed script.',
    )
    # timeout_seconds: Override the execution budget (default 180s, max 600). Raise it for large parametric builds.
    timeout_seconds: Optional[int] = Field(
        default=None,
        ge=5,
        le=600,
        description='Seconds; null uses 180.',
    )


class Python3Input(BaseModel):
    model_config = ConfigDict(extra="forbid", populate_by_name=True)
    # code: CPython 3 code to run in Rhino 8 in-process, or via the rhinocode CLI.
    code: str = Field(...)
    engine: Literal["auto", "inprocess", "rhinocode"] = "auto"
    timeout_seconds: int = Field(default=45, ge=1, le=300)
    # rhino_id: Optional pipe id for engine='rhinocode' from `rhinocode list --json`.
    rhino_id: Optional[str] = Field(None, description="rhinocode pipe ID from 'rhinocode list --json'.")
    # keep_script: Keep the temporary .py file for debugging.
    keep_script: bool = Field(default=False)


class UndoInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    count: int = 1


class LogInput(BaseModel):
    model_config = ConfigDict(extra="forbid", populate_by_name=True)
    # limit: Max entries to return (default 50).
    limit: int = Field(50, alias="count", description='Entry cap; alias: count.')
    errors_only: bool = False


class SetCameraInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    # location: Camera position [x, y, z] in model units. Omit when using box_min/box_max.
    location: Optional[list[float]] = Field(None)
    # target: Camera target [x, y, z]. Omit when using box_min/box_max.
    target: Optional[list[float]] = Field(None)
    # lens_length: Lens focal length in mm. 50=normal, 24=wide, 135=tele.
    lens_length: Optional[float] = Field(None)
    # projection: 'perspective' | 'parallel'. Defaults to current.
    projection: Optional[str] = Field(None, description='perspective/parallel; null keeps current.')
    # box_min: Bounding box min [x,y,z] to zoom-frame. Provide with box_max - camera distance auto-computed.
    box_min: Optional[list[float]] = Field(None)
    # box_max: Bounding box max [x,y,z] to zoom-frame. Provide with box_min.
    box_max: Optional[list[float]] = Field(None)
    # fit: Disambiguates when BOTH a bbox and a camera are given: 'bbox' frames box_min/box_max, 'camera' uses location/target. Without it, mixing the two modes is rejected.
    fit: Optional[str] = Field(None)


class GetRhinoCommandsInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    # filter: Case-insensitive substring filter. Empty = return all (capped to 200).
    filter: str = Field(default="", description='Case-insensitive substring; empty returns all, capped at 200.')


class LayerMaterialInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    layer: str = Field(..., description="Layer name (full path or short name).")
    color: Optional[list[int]] = Field(None, description="Diffuse color [R, G, B] or [R, G, B, A], 0-255.")
    roughness: Optional[float] = Field(None, ge=0.0, le=1.0, description="PBR roughness 0=mirror, 1=matte.")
    metallic: Optional[float] = Field(None, ge=0.0, le=1.0, description="PBR metallic factor 0=dielectric, 1=metal.")
    opacity: Optional[float] = Field(None, ge=0.0, le=1.0, description="Opacity 0=transparent, 1=opaque.")
    emission: Optional[list[int]] = Field(None, description="Emissive color [R, G, B], 0-255.")


class RunCommandInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    # command: Rhino command string, exactly as typed in the command line (e.g. 'Contour', '_Box 0,0,0 1000,1000,3000').
    command: str = Field(..., description='Rhino command-line string.')
    # echo: Echo the command to Rhino's command line. Default False (silent).
    echo: bool = Field(default=False)


# Capabilities Resource --------------------------------------------------
# Long-tail commands (still callable inside `batch`) and discoverable workflows.
CAPABILITIES: dict[str, Any] = {
    # "version", "tool_count", "tool_profile" and "plugin_commands" are filled in
    # dynamically by the capabilities() resource - never hand-edit counts here.
    "protocol_5": {
        "multiplex": "request_id-matched responses; reads/ping/cancel answer while long commands run",
        "idempotent_retry": "re-sent request_ids replay cached results instead of re-executing",
        "cancel": "cancel_operation stops the running command at its next checkpoint",
        "binary_image": "viewport captures travel as raw bytes (flag 0x02), not base64",
        "columnar_query": "query_scene(format='columnar') returns parallel arrays (40-60% fewer tokens)",
        "wal": "write-ahead log of mutating commands; get_recovery_log after a crash",
    },
    "tool_surface": "consolidated",
    "preferred_tools": [
        "query_scene", "create_object", "transform_objects", "batch", "report_areas",
        "capture_viewport", "get_viewport_image", "capture_review_set", "compare_before_after",
        "capture_inspection_view", "get_section_profile", "execute_python3",
        "loft_surface", "sphere_patch", "derive_floors_from_mass", "place_openings_on_facade",
    ],
    "mcneel_compatibility_aliases": {
        "get_viewport_image": "capture_viewport with metadata + image content",
        "list_objects": "query_scene(scope='objects')",
        "set_selection": "select_objects",
        "run_python": "execute_script",
    },
    "vision_loop": {
        "multi_angle_review": "capture_review_set returns hero/plan/elevation/detail image blocks in one call",
        "before_after_diff": "compare_before_after captures, edits, captures, and reports pixel-change metrics",
        "annotations": "capture tools can include selected/visible object labels, bboxes, and layer colors",
    },
    "python_engines": {
        "ironpython": "execute_script / run_python",
        "cpython3": "execute_python3 via Rhino 8.11+ RhinoCode rhinocode CLI; Developer mode required",
    },
    "universal_create_types": {
        "architecture": ["wall", "slab", "floor", "column", "opening", "window", "door", "roof", "massing", "building_mass", "core"],
        "primitives": ["point", "line", "polyline", "circle", "arc", "ellipse", "curve", "box", "sphere", "cone", "cylinder", "surface"],
    },
    "transform_operations": ["move", "rotate", "scale", "mirror", "array", "align_to_grid"],
    "object_selectors": ["selected", "all", "last_created", "by_layer:LayerName", "by_name:Pattern", "<guid>"],
    "batch_features": {
        "atomic": True,
        "rollback_on_failure": True,
        "reference_resolution": "$N or $N.path[i]",
        "examples": ["$1.object_ids[0]", "$2.mass_id", "$3.bounding_box.min"],
        "per_op_errors": True,
    },
    "etag": {
        "field": "scene_version",
        "use": "Compare across calls. Same version = scene unchanged. Skip redundant queries.",
    },
    "legacy_plugin_commands_available_via_batch": [
        "create_wall", "create_slab", "create_column", "create_opening", "create_roof",
        "create_box", "create_cylinder", "create_sphere", "create_line", "create_polyline",
        "loft", "sweep1", "pipe", "extrude_curve", "fillet_edges", "offset_curve",
        "extrude_curves", "join_curves", "offset_and_extrude", "move_objects",
        "rotate_objects", "scale_objects", "mirror_objects", "array_objects",
        "list_layers", "set_active_layer", "delete_layer",
        "set_object_layer", "get_context", "get_scene_summary", "get_objects",
        "get_object_details", "validate_architecture", "suggest_tools", "lint_script",
        "get_camera_target", "redo", "get_log_stats", "create_floor_stack",
        "group_objects", "ungroup_objects", "get_groups", "hollow_solid",
        "create_objects_batch",
    ],
    "examples": {
        "massing_first_move": {
            "tool": "create_object",
            "args": {
                "type": "massing",
                "params": {
                    "footprint": [[0, 0, 0], [30000, 0, 0], [30000, 18000, 0], [0, 18000, 0]],
                    "levels": 4,
                    "level_height": 3600,
                },
                "layer": "Massing",
                "name": "Office_4L",
            },
        },
        "atomic_office_in_one_call": {
            "tool": "batch",
            "args": {
                "atomic": True,
                "commands": [
                    {"type": "create_object", "params": {"type": "massing", "params": {
                        "footprint": [[0, 0, 0], [30000, 0, 0], [30000, 18000, 0], [0, 18000, 0]],
                        "levels": 4, "level_height": 3600,
                    }}},
                    {"type": "derive_floors_from_mass", "params": {
                        "mass_id": "$1.mass_id",
                        "level_heights": [4200, 3600, 3600, 3600],
                    }},
                ],
            },
        },
        "facade_in_one_call": {
            "tool": "place_openings_on_facade",
            "args": {
                "wall_ids": ["by_layer:Wall"],
                "rhythm": 3000,
                "width": 1500,
                "sill": 900,
                "head": 2400,
            },
        },
    },
}


# Resource --------------------------------------------------
@mcp.resource("rhino://errors")
async def errors() -> str:
    """Error codes, meanings, and default recovery steps."""
    return orjson.dumps(ERROR_CODES).decode()


@_tool(name="get_context", annotations=RO)
async def get_context() -> dict:
    """Read selection, active view, document units, summary and latest checkpoint for session context.

    Failed sections produce independent warnings."""
    # Read selection, active view, document units, document summary and latest checkpoint.
    #
    # Each section is independent; a failed section produces a warning.
    return await _exec_simple("get_context", {})


@mcp.resource("rhino://capabilities")
async def capabilities() -> str:
    """Long-tail capabilities, examples, legacy command names, preferred workflows.

    Resources are returned as serialized text; this one ships as JSON for easy parsing.
    Version, tool count and profile are computed - never hand-maintained. When Rhino
    is reachable, plugin_commands is fetched live from the plugin dispatch table
    (list_commands) so it can never drift from the actual C# registry.
    """
    caps = dict(CAPABILITIES)
    caps["context_tool"] = "get_context: selection, view, units, document, checkpoint; partial failures in warnings"
    caps["errors_resource"] = "rhino://errors"
    caps["version"] = _VERSION
    caps["tool_profile"] = _TOOL_PROFILE
    caps["tool_count"] = _exposed_tool_count()
    caps["safe_mode"] = _SAFE_MODE
    caps["safe_mode_blocked_tools"] = sorted(_SAFE_MODE_BLOCKED)
    try:
        live = await _exec_simple("list_commands", {})
        if live.get("status") == "ok" and live.get("commands"):
            caps["plugin_commands"] = live["commands"]
            caps["plugin_commands_source"] = "live (plugin dispatch table)"
    except Exception:
        pass  # Rhino not running - the static legacy list below still applies.
    return orjson.dumps(caps).decode("utf-8")


@mcp.resource("rhino://arch-defaults")
async def arch_defaults_resource() -> dict:
    """Standard architectural defaults: wall thicknesses, opening sizes, layer names."""
    return {
        "wall": {"height": 3000, "thickness": 200},
        "slab": {"thickness": 200},
        "column": {"width": 400, "depth": 400, "height": 3000},
        "door": {"width": 900, "height": 2100},
        "window": {"width": 1200, "height": 1500, "sill": 900},
        "roof": {"thickness": 200},
        "massing": {"level_height": 3000, "core_layer": "Core"},
        "layers": ["Wall", "Slab", "Column", "Beam", "Opening", "Roof", "Stair", "Furniture", "Site", "Grid", "Annotation", "Massing", "Core::Walls", "Core::Shafts"],
    }


# Tools --------------------------------------------------

@_tool(name="ping", annotations=RO)
async def ping(params: Optional[Empty] = None, ctx: Context = None) -> dict:
    """Check bridge health and scene_version before modelling.

    Returns: Rhino/document versions, units, safe mode, client capabilities and dependency status."""
    # Health check — verify Rhino bridge is reachable on 127.0.0.1:9544.
    #
    # Returns: bridge status, Rhino version, document name, model units, scene_version (etag),
    # protocol version, safe_mode flag, MCP server Python path, and dependency status.
    #
    # Cheap (sub-ms). Call at conversation start and to check if scene has changed (etag).
    import sys as _sys
    try:
        async def _probe() -> dict:
            conn = await get_connection()
            return await conn.ping()

        data = await asyncio.wait_for(_probe(), timeout=10.0)
        data["capabilities_resource"] = "rhino://capabilities"
        data["safe_mode"] = _SAFE_MODE
        data["mcp_python"] = _sys.executable
        data["mcp_version"] = _VERSION
        data["tool_profile"] = _TOOL_PROFILE
        # Check optional dependencies without importing them. Importing cv2/numpy during
        # a health check can be surprisingly slow on Windows and made MCP ping appear hung.
        dep_status = {}
        for pkg, module_name in {"pymupdf": "fitz", "cv2": "cv2", "numpy": "numpy"}.items():
            dep_status[pkg] = "installed" if importlib.util.find_spec(module_name) else "missing"
        data["optional_dependencies"] = dep_status
        # Script engines: state availability outright so an agent never has to infer
        # it from a version string in a tool description (field report R1/S2).
        mode = str(data.get("mode") or "").lower()
        conn = await get_connection()
        inprocess = conn.supports("py3_inproc")
        rhino_ver = _parse_rhino_version(data.get("rhino_version"))
        rhinocode = _find_rhinocode()
        py3_reasons = []
        if not inprocess and rhino_ver is None:
            py3_reasons.append("could not parse the Rhino version")
        elif not inprocess and rhino_ver < (8, 11):
            py3_reasons.append(
                f"RhinoCode needs Rhino 8.11+, found {data.get('rhino_version')}"
            )
        if not inprocess and rhinocode is None:
            py3_reasons.append("rhinocode CLI not found on PATH or in Rhino 8/System")
        if mode != "developer":
            py3_reasons.append(f"AIBridge mode is '{mode or 'unknown'}', execute_python3 needs 'developer'")
        data["script_engines"] = {
            "ironpython": {
                "available": True,
                "tool": "execute_script",
                "version": "IronPython 2.7",
                "note": "No f-strings, type hints, or py3-only stdlib. `rab` helpers are auto-imported.",
            },
            "python3": {
                "available": not py3_reasons,
                "tool": "execute_python3",
                "engine": "CPython 3 (in-process)" if inprocess else "RhinoCode CPython 3",
                "reason": "; ".join(py3_reasons) if py3_reasons else "ready",
                "rhinocode_path": rhinocode,
            },
            "rab_helpers": {
                "available": _RAB_ENABLED,
                "note": "Auto-imported into execute_script. rab.wall/slab/column/grid/arch/vault/tracery/...",
            },
        }
        # Protocol 4.x (legacy single-flight) and 5.x (multiplexed) are both supported.
        plugin_ver = data.get("protocol_version", "")
        plugin_major = plugin_ver.split(".", 1)[0] if plugin_ver else ""
        if plugin_ver and plugin_major not in ("4", "5"):
            data["version_warning"] = (f"MCP server expects protocol 4.x/5.x; plugin reports {plugin_ver}. "
                                       "Update the .rhp plugin for full compatibility.")
        elif plugin_major == "4":
            data["version_note"] = ("Plugin is protocol 4 (legacy single-flight). Update the .rhp to v4.8 "
                                    "for multiplexing, idempotent retries, cancellation and binary frames.")
        try:
            conn = await get_connection()
            data["client_mode"] = "multiplexed" if conn._server_multiplex else "legacy"
        except Exception:
            pass
        data["client"] = _client_report(ctx)
        return data
    except asyncio.TimeoutError:
        return {"status": "error",
                "error_code": "RHINO_PING_TIMEOUT",
                "message": "Timed out waiting for Rhino AIBridge to answer ping.",
                "recoverable": True,
                "hint": "Run AIBridgeStop then AIBridge in Rhino. If Rhino is closing or hidden, close it in Task Manager and reopen.",
                "client": _client_report(ctx)}
    except RhinoConnectionError as e:
        return {**_connection_error(e),
                "hint": "Is Rhino running with the AIBridge plugin loaded? Check 127.0.0.1:9544.",
                "client": _client_report(ctx)}
    except Exception as e:
        return {"status": "error", "message": str(e),
                "hint": "Is Rhino running with the AIBridge plugin loaded? Check 127.0.0.1:9544.",
                "client": _client_report(ctx)}


@_tool(name="query_scene", annotations=RO)
async def query_scene(params: QuerySceneInput) -> dict:
    """Query scene; get_context adds selection/view.

    scope: objects/layers/summary/scene; detail: ids/summary/full; filter: layer/type/name_pattern. scene_version: cache etag."""
    # Universal scene query - replaces get_context, get_scene_summary, get_objects, list_layers.
    #
    # scope='summary' for full scene summary (counts, bbox, layers).
    # scope='layers' for layer list with counts.
    # scope='objects' (default) with filter={layer, type, name_pattern} and detail=ids/summary/full.
    #
    # Phase 2: served from the snapshot cache, so all branches are O(1) or O(M) rather than O(N).
    # Returns scene_version - use it as an etag across calls.
    return await _exec_simple("query_scene", params.model_dump(exclude_none=True))


@_tool(name="list_objects", annotations=RO)
async def list_objects(params: QuerySceneInput) -> dict:
    """McNeel-compatible alias for object listing. Uses query_scene(scope='objects')."""
    data = params.model_dump(exclude_none=True)
    data["scope"] = record_adjustment("scope", params.scope, "objects", "list_objects always lists objects") if "scope" in params.model_fields_set else "objects"
    return await _exec_simple("query_scene", data)


@_tool(name="create_object", annotations=WR)
async def create_object(params: CreateObjectInput) -> dict:
    """Create architectural elements/primitives; prefer over scripts.

    Raw units (ping.unit_system), never converted. measure adds area/volume.
    Returns: object_ids, bounding_box, unit_system."""
    # Universal creation tool. Prefer this over primitive-specific tools.
    #
    # Architecture types route to specialized creators (wall, slab, column, opening, roof,
    # massing, core). Primitives (box, sphere, cylinder, etc.) go through the generic path.
    #
    # Returns object_ids and bounding_box. Pass measure=true to also compute area/volume
    # (off by default - saves a Brep integration on every floor of a 30-floor stack).
    #
    # UNITS: every example below is in MILLIMETRES. Values are raw model units and are never
    # converted - in a metres document use 6.0 rather than 6000. Call ping first and read
    # unit_system. The response echoes unit_system plus a warning if the new geometry looks
    # off by ~1000x for the document's units.
    #
    # Examples:
    # - type='massing', params={footprint:[[0,0,0],[30000,0,0],[30000,18000,0],[0,18000,0]], levels:4, level_height:3600}
    # - type='wall', params={start_point:[0,0,0], end_point:[6000,0,0], height:3000, thickness:200}
    # - type='box', params={origin:[0,0,0], size_x:8000, size_y:8000, size_z:3600}
    # - type='core', params={boundary:[[9000,6000,0],[15000,6000,0],[15000,12000,0],[9000,12000,0]], height:14400}
    kind = params.type.lower()
    problems = V.choice(kind, "type", "wall slab floor column opening window door roof mass massing building_mass core point line polyline circle arc ellipse curve box sphere cone cylinder surface".split())
    gp = params.params
    required = {
        "sphere": ("radius",), "circle": ("radius",), "arc": ("radius", "angle"),
        "cone": ("radius", "height"), "cylinder": ("radius", "height"),
        "ellipse": ("radius_x", "radius_y"), "line": ("start", "end"),
        "polyline": ("points",), "curve": ("points",), "surface": ("points", "count"),
        "core": ("boundary",),
    }.get(kind, ())
    for key in required:
        if key not in gp:
            problems.append(V.problem("params." + key, "required for " + kind, "Supply params." + key + "."))
    if "level_heights" in gp:
        if not isinstance(gp["level_heights"], list) or not gp["level_heights"]:
            problems.append(V.problem("params.level_heights", "requires a nonempty list", "Supply a list of positive storey heights."))
        else:
            for i, height in enumerate(gp["level_heights"]):
                problems += V.positive({"height": height}, ("height",), f"params.level_heights[{i}].")
    problems += V.positive(gp, "size_x size_y size_z width length height thickness radius radius1 radius2 radius_x radius_y level_height levels".split(), "params.")
    # A surface takes a pair of degrees; a curve takes a scalar degree.
    if kind != "surface":
        problems += V.positive(gp, ("degree",), "params.")
    for key in ("origin", "center", "start", "end", "start_point", "end_point"):
        if key in gp:
            problems += V.vector(gp[key], "params." + key)
    for key in ("points", "footprint", "boundary"):
        if key in gp:
            points = gp[key]
            minimum = 3 if key in ("footprint", "boundary") else 2
            if not isinstance(points, list) or len(points) < minimum:
                problems.append(V.problem("params." + key, "too few points", f"Supply at least {minimum} points."))
            else:
                for i, point in enumerate(points):
                    problems += V.vector(point, f"params.{key}[{i}]")
    for a, b in (("start", "end"), ("start_point", "end_point")):
        if a in gp and b in gp and gp[a] == gp[b]:
            problems.append(V.problem("params." + b, "coincident endpoints", "Supply distinct start and end points."))
    for key in ("translation", "rotation"):
        if getattr(params, key) is not None:
            problems += V.vector(getattr(params, key), key)
    problems += V.color(params.color)
    if problems:
        return V.invalid_arguments(problems)
    return await _exec_simple("create_object", params.model_dump(exclude_none=True))


@_tool(name="transform_objects", annotations=WR)
async def transform_objects(params: TransformObjectsInput) -> dict:
    """Transform objects; operations chain output IDs.

    Selectors: selected/all/last_created/by_layer:Name/by_name:Pattern/GUIDs."""
    # Universal transform tool - replaces move/rotate/scale/mirror/array.
    #
    # For one transform, use shorthand fields. For chained transforms, use operations[]:
    # each op's output object_ids feed the next, so you can move-then-array in a single call.
    #
    # Selectors: 'selected', 'all', 'last_created', 'by_layer:Wall', 'by_name:Floor*', or GUIDs.
    problems = V.ids(params.object_ids, "object_ids")
    ops = params.operations or [params.model_dump(exclude_none=True)]
    for i, op in enumerate(ops):
        prefix = f"operations[{i}]." if params.operations else ""
        if params.operations:
            kind = op.get("type")
            if kind is None:
                kind = op.get("op") if op.get("op") is not None else "move"
            problems += V.choice(kind, prefix + "type", "move translate rotate scale mirror array align_to_grid align_grid".split())
        for key in ("translation", "center", "base_point", "mirror_plane_start", "mirror_plane_end", "rotation", "axis"):
            if key in op:
                problems += V.vector(op[key], prefix + key, nonzero=key == "axis")
        problems += V.positive(op, ("scale_factor", "count_x", "count_y", "grid_spacing"), prefix)
        if op.get("mirror_plane_start") is not None and op.get("mirror_plane_start") == op.get("mirror_plane_end"):
            problems.append(V.problem(prefix + "mirror_plane_end", "coincident mirror endpoints", "Supply distinct mirror endpoints."))
    if problems:
        return V.invalid_arguments(problems)
    return await _exec_simple("transform_objects", params.model_dump(exclude_none=True, by_alias=True))


@_tool(name="modify_object", annotations=WR)
async def modify_object(params: ModifyObjectInput) -> dict:
    """Rename, recolor, change layer, show/hide, or apply a simple transform to one object."""
    problems = []
    if not any((params.id, params.object_id, params.name)):
        problems.append(V.problem("object_id", "missing object selector", "Supply id, object_id, or name from query_scene."))
    for key in ("translation", "rotation"):
        if getattr(params, key) is not None:
            problems += V.vector(getattr(params, key), key)
    problems += V.color(params.new_color, "new_color")
    if params.scale is not None:
        scales = params.scale if isinstance(params.scale, list) else [params.scale]
        if len(scales) not in (1, 3) or any(not isinstance(v, (int, float)) or v == 0 for v in scales):
            problems.append(V.problem("scale", "invalid scale", "Supply one or three nonzero scale factors."))
    if problems:
        return V.invalid_arguments(problems)
    return await _exec_simple("modify_object", params.model_dump(exclude_none=True))


@_tool(name="batch", annotations=WR)
async def batch(params: BatchCommandInput, ctx: Context = None) -> dict:
    """Batch known commands; call separately to inspect intermediate results.

    atomic=true rolls back all on failure; false commits each op."""
    # Run many Rhino commands in one round-trip. Supports atomic rollback and $N references.
    #
    # WHEN TO USE BATCH (already know all params upfront):
    # - Creating many independent objects (walls, slabs, columns in bulk)
    # - Layer setup, material assignment, bulk visibility changes
    # - Linked ops via $N reference (e.g. massing -> derive_floors in one shot)
    #
    # WHEN TO USE INDIVIDUAL TOOL CALLS INSTEAD (step-by-step is more accurate):
    # - You need to READ a result before deciding the next step (inspect IDs, bbox, count)
    # - Complex boolean/modification ops where geometry must be verified first
    # - Placing openings referencing wall IDs returned from a previous create
    # - Any workflow needing capture_viewport or validate_objects between steps
    # - Debugging: one tool at a time isolates failures
    # - Any op where a wrong param would be hard to undo
    #
    # RULE: if the next command depends on INSPECTING this command's output (not just
    # chaining IDs via $N), use individual calls. If you already know all params, batch.
    #
    # Each sub-command: {"type": "<command_name>", "params": {...}}
    #
    # References: "$N" resolves to the Nth (1-indexed) prior result:
    #     $1.object_ids[0]      -> first GUID created by op 1
    #     $2.mass_id            -> mass_id field from op 2
    #
    # With atomic=True: whole batch rolls back on any failure (one undo record).
    # With atomic=False: each sub-op commits independently - use for large bulk builds.
    # Legacy commands (any name from rhino://capabilities) are callable inside batch.
    raw_commands = [c.model_dump() for c in params.commands]
    return await _exec_batch(
        raw_commands, atomic=params.atomic, stop_on_error=params.stop_on_error, ctx=ctx)


# Architect intelligence layer --------------------------------------------------

@_tool(name="derive_floors_from_mass", annotations=WR)
async def derive_floors_from_mass(params: DeriveFloorsFromMassInput, ctx: Context = None) -> dict:
    """Section a mass into slabs; use create_object for the initial mass.

    level_heights supports variable floors; batch can reference $1.mass_id. Dimensions use model units."""
    # Section a massing solid at floor heights and extrude each section into a slab.
    #
    # Variable level_heights[] for non-uniform floor heights (e.g. taller ground floor).
    # Pair with create_object(type='massing') in a batch - chain via $1.mass_id.
    return await _exec_simple(
        "derive_floors_from_mass", params.model_dump(exclude_none=True), ctx=ctx)


@_tool(name="create_core", annotations=WR)
async def create_core(params: CreateCoreInput) -> dict:
    """Create core perimeter walls and lift/stair/shaft modules together.

    punch_through subtracts modules from listed massing solids. Dimensions use model units."""
    # Create a building core as a unit - perimeter walls plus lift, stair, and shaft modules.
    #
    # Optional punch_through[] subtracts the core modules from listed massing solids,
    # carving the actual voids in your floor stack.
    return await _exec_simple("create_core", params.model_dump(exclude_none=True))


@_tool(name="place_openings_on_facade", annotations=WR)
async def place_openings_on_facade(params: PlaceOpeningsInput, ctx: Context = None) -> dict:
    """Repeat windows/doors along walls; use create_object for a single opening.

    wall_ids accepts selectors such as by_layer:Wall. Dimensions use model units."""
    # Distribute repeated openings (windows or doors) along walls at a constant rhythm.
    #
    # The whole facade in one call. Pass wall_ids=['by_layer:Wall'] to facade-ize every wall.
    problems = V.ids(params.wall_ids, "wall_ids") + V.positive(params.model_dump(), ("rhythm", "width", "height"))
    if params.height is None and params.head <= params.sill:
        problems.append(V.problem("head", "head must exceed sill", "Set head > sill, or supply a positive height."))
    if params.margin is not None and params.margin < 0:
        problems.append(V.problem("margin", "negative margin", "Supply margin >= 0."))
    if problems:
        return V.invalid_arguments(problems)
    return await _exec_simple(
        "place_openings_on_facade", params.model_dump(exclude_none=True), ctx=ctx)


@_tool(name="align_to_grid", annotations=WR)
async def align_to_grid(params: AlignGridInput) -> dict:
    """Snap object bounding-box centers to an architectural grid. snap_z controls vertical."""
    return await _exec_simple("align_to_grid", params.model_dump())


@_tool(name="report_areas", annotations=RO)
async def report_areas(params: ReportAreasInput, ctx: Context = None) -> dict:
    """Report areas by layer/level/name; scope fast checks during modelling.

    Plan area: volume/height, then top-face area, then bbox footprint."""
    # GFA / NFA-style area schedule grouped by layer, level, or name.
    #
    # For solid Breps with known volume and bbox height, plan_area = volume / height.
    # Falls back to top-face area, then to bbox footprint.
    #
    # PERFORMANCE: mode='fast' (default) only integrates volume for CLOSED solids -
    # volume is undefined for an open shell anyway, and integrating hundreds of vault
    # webs or roof planes is what made this time out on large models. Scope it
    # (scope='by_layer:Building') for a phase check, and use mode='exact' with a raised
    # timeout_seconds for a final schedule. The response reports how many volumes were
    # actually computed and how many were skipped.
    return await _exec_simple("report_areas", params.model_dump(exclude_none=True), ctx=ctx)


# Layers --------------------------------------------------

@_tool(name="create_layer", annotations=WI)
async def create_layer(params: LayerInput) -> dict:
    """Create or update a layer."""
    problems = V.color(params.color)
    if not params.name.strip() or any(not part.strip() for part in params.name.split("::")):
        problems.append(V.problem("name", "empty layer name/path component", "Supply a nonempty layer path."))
    if problems:
        return V.invalid_arguments(problems)
    return await _exec_simple("create_layer", params.model_dump(exclude_none=True))


@_tool(name="setup_arch_layers", annotations=WI)
async def setup_arch_layers(params: SetupLayersInput) -> dict:
    """Create the standard architectural layer set: Wall, Slab, Column, Beam, Opening, Roof, Stair, etc."""
    return await _exec_simple("setup_arch_layers", {"prefix": params.prefix})


@_tool(name="batch_layer_visibility", annotations=WI)
async def batch_layer_visibility(params: BatchLayerVisInput) -> dict:
    """Show/hide/isolate layers in one call."""
    return await _exec_simple("batch_layer_visibility", params.model_dump(exclude_none=True))


# Analysis --------------------------------------------------

@_tool(name="measure_object", annotations=RO)
async def measure_object(params: ObjectIdInput) -> dict:
    """Measure area, volume, length, and bounding box for one object."""
    return await _exec_simple("measure_object", {"object_id": params.object_id})


@_tool(name="measure_distance", annotations=RO)
async def measure_distance(params: MeasureDistInput) -> dict:
    """Distance between two points."""
    return await _exec_simple("measure_distance", params.model_dump())


@_tool(name="check_intersection", annotations=RO)
async def check_intersection(params: CheckIntInput) -> dict:
    """Check whether two Rhino objects intersect (bounding-box check)."""
    return await _exec_simple("check_intersection", params.model_dump())


@_tool(name="validate_objects", annotations=RO)
async def validate_objects(params: ValidateInput) -> dict:
    """Check Brep health; use assert_geometry for intent.

    Repair invalid Breps. expect_shells marks intentional openness; naked-edge counts/lengths expose gaps."""
    # Check geometry health. Separates REAL corruption from mere openness.
    #
    # - `invalid`: corrupt breps - always fix these.
    # - `open`: not closed. Legitimate for single-surface roofs, vault webs and glazing.
    #   Each entry carries naked_edge_count/naked_edge_length, so a hairline gap (short
    #   total length on something that should be solid) is distinguishable from a
    #   deliberately open surface. Pass expect_shells=true when open geometry is intended
    #   and they stop being counted as issues.
    #
    # Scope it instead of scanning the whole scene: `layer`, `name_pattern`, or
    # `since_version` (from get_tracker_version) to validate only what you just created.
    return await _exec_simple("validate_objects", params.model_dump(exclude_none=True))


@_tool(name="assert_geometry", annotations=RO)
async def assert_geometry(params: AssertGeometryInput) -> dict:
    """Check geometry intent after generation; use validate_objects for Brep corruption.

    Returns: pass/fail per assertion and offending IDs."""
    # Assert what the geometry MEANS - catches the errors brep validity cannot.
    #
    # Agents generating thousands of parametric objects make arithmetic and wiring
    # mistakes (doubled base heights, swapped arguments, cutters added instead of
    # subtracted) that produce perfectly valid, closed, non-degenerate solids.
    # Run this right after a generation step, while the fix is still cheap.
    #
    # Returns pass/fail per assertion with the offending object ids.
    #
    # Example - a floor of vault webs that must crown at 33.0m, stay inside the
    # building envelope, and not float:
    #     assertions=[
    #       {"kind":"bbox","selector":"by_name:nave_web","z_max":33.0,"tol":0.01},
    #       {"kind":"envelope","selector":"all","box":[[0,-24,-1],[130,24,97]]},
    #       {"kind":"supported","selector":"last_created","max_gap":0.15},
    #       {"kind":"count","selector":"by_layer:Vault","expect":60}
    #     ]
    return await _exec_simple("assert_geometry", params.model_dump(exclude_none=True))


@_tool(name="assert_dimensions", annotations=RO)
async def assert_dimensions(params: AssertDimensionsInput) -> dict:
    """Check brief dimensions; omit target to measure.

    Returns: target/actual/deviation, consistent-sign coordinate-error hints."""
    # Check measured dimensions against the brief - target vs actual vs deviation.
    #
    # This is the QA call for brief-driven work. "The nave is 12.5m clear and the vault
    # crowns at 33m" is checkable; "the geometry is valid" is not. Pair it with
    # set_design_brief so the numbers you assert are the numbers you promised.
    #
    # A consistent deviation SIGN across several rows usually means one wrong base
    # coordinate rather than many wrong objects - the response says so.
    return await _exec_simple("assert_dimensions", params.model_dump(exclude_none=True))


@_tool(name="capture_elevations", annotations=RO)
async def capture_elevations(params: CaptureElevationsInput) -> Any:
    """Capture consistently framed N/S/E/W, plan and hero views; use capture_viewport for one view.

    exclude_layers affects fit only. Viewport is restored.
    Returns: images and per-view metadata."""
    # A full orthographic set (N/S/E/W + plan + hero) in one call, consistently framed.
    #
    # Every view frames the SAME selection, so the scales are comparable. Use
    # exclude_layers to keep a ground slab or site context out of the FIT - otherwise
    # it dominates the bounding box and the building shrinks in every frame.
    #
    # Returns one image per view plus metadata; the viewport is restored afterwards.
    payload = params.model_dump(exclude_none=True)
    result = await _exec_simple("capture_elevations", payload)
    frames = result.get("frames") if isinstance(result, dict) else None
    if not isinstance(frames, list):
        return result
    content: list[Any] = [{k: v for k, v in result.items() if k != "frames"}]
    for f in frames:
        if isinstance(f, dict):
            content.extend(_named_image_content(str(f.get("view", "view")), f))
    return content


@_tool(name="find_unsupported", annotations=RO)
async def find_unsupported(params: FindUnsupportedInput) -> dict:
    """Find floating objects by bbox gap, worst first.

    Cantilevers/interlocking geometry may be false positives."""
    # Find objects floating in space - nothing beneath them within max_gap.
    #
    # Catches floating spires, pinnacles, statues and disconnected drums: the defect
    # class that otherwise survives until a human notices it in a render. Results are
    # sorted worst-gap first. Bbox-based, so deliberately cantilevered or interlocking
    # geometry can appear as a false positive.
    return await _exec_simple("find_unsupported", params.model_dump(exclude_none=True))


@_tool(name="section_preview", annotations=RO)
async def section_preview(params: SectionPreviewInput) -> Any:
    """Inspect temporary interior cut; create_section/cut_section persist it.

    Restores clipping/camera; as_json: base64 metadata."""
    # Cheap interior inspection: clip at a station, look square at the cut, restore.
    #
    # One call to see inside the model - open shafts, floating drums, missing floors,
    # roof planes that stop short. Far faster than hunting camera angles, and unlike
    # create_section/cut_section it creates no permanent geometry: the clipping plane
    # and camera are always restored.
    payload = params.model_dump(exclude_none=True)
    as_json = payload.pop("as_json", False)
    result = await _exec_simple("section_preview", payload)
    return result if as_json else _as_mcp_image(result)


# Reusable code substrate --------------------------------------------------
# Modules are written by the SERVER into the AIBridge directory that the script
# bootstrap already puts on sys.path. Nothing opens a file inside Rhino, so the
# IronPython handle-leak that used to lock library files can't happen.

_MODULE_NAME_OK = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
_RESERVED_MODULES = {"rab", "os", "sys", "io", "re", "math", "json", "Rhino", "System"}


@_tool(name="write_module", annotations=WI)
async def write_module(params: WriteModuleInput) -> dict:
    """Save Python modules for execute_script imports.

    Shared per user across documents: prefix names by project. rab.use(name) reloads edits, discarding runtime monkey patches."""
    # Save a reusable Python module that execute_script can import.
    #
    # Write your geometry library ONCE, then `import mylib` (or `rab.use('mylib')` to
    # hot-reload) in every later script instead of re-pasting hundreds of lines.
    #
    # The file is written by the MCP server, never by code running inside Rhino, so
    # it cannot leave a locked handle behind. Re-writing the same name is safe -
    # use `rab.use(name)` to pick up the new version without restarting Rhino.
    #
    # SCOPE: modules are stored per USER, not per document, so a generic name like
    # `site` or `build` will be silently shared by every project. Prefix names with
    # the project (`zb_tower`, `nd_vault`) to avoid collisions.
    #
    # NOTE: `rab.use(name)` re-imports the module fresh, which discards any runtime
    # monkey-patching you did to it — re-apply patches after reloading, or better,
    # put the parameter you are iterating on in the module itself.
    name = record_adjustment("name", params.name, params.name.strip(), "Removed surrounding whitespace")
    if not _MODULE_NAME_OK.match(name):
        return {"status": "error", "error_code": "INVALID_MODULE_NAME",
                "message": "Module names must be a valid Python identifier (letters, digits, underscore; no .py)."}
    if name in _RESERVED_MODULES:
        return {"status": "error", "error_code": "RESERVED_MODULE_NAME",
                "message": f"'{name}' would shadow a built-in or the rab helpers. Choose another name."}
    try:
        compile(params.source, f"{name}.py", "exec")
    except SyntaxError as e:
        # Only catches py3-parseable errors; IronPython-2-only issues still surface at import.
        return {"status": "error", "error_code": "SYNTAX_ERROR",
                "message": f"line {e.lineno}: {e.msg}",
                "retry_hint": "Fix the syntax and resend. Remember execute_script runs IronPython 2."}
    path = _aibridge_dir() / f"{name}.py"
    if path.exists() and not params.overwrite:
        return {"status": "error", "error_code": "MODULE_EXISTS",
                "message": f"Module '{name}' already exists. Pass overwrite=true to replace it."}
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(params.source, encoding="utf-8")
    except OSError as e:
        return {"status": "error", "error_code": "WRITE_FAILED", "message": str(e)}
    non_ascii = [i + 1 for i, line in enumerate(params.source.splitlines())
                 if any(ord(ch) > 127 for ch in line)]
    out = {
        "status": "ok",
        "module": name,
        "path": str(path),
        "lines": len(params.source.splitlines()),
        "usage": f"In execute_script: `import {name}` (first use) or `{name} = rab.use('{name}')` to hot-reload.",
    }
    if non_ascii:
        out["warning"] = (f"Non-ASCII characters on lines {non_ascii[:5]} - IronPython 2 rejects them "
                          "unless the file starts with a coding declaration. Prefer plain ASCII.")
    return out


@_tool(name="list_modules", annotations=RO)
async def list_modules(params: Optional[Empty] = None) -> dict:
    """List reusable modules available to execute_script (written via write_module)."""
    d = _aibridge_dir()
    mods = []
    try:
        for f in sorted(d.glob("*.py")):
            mods.append({
                "module": f.stem,
                "lines": len(f.read_text(encoding="utf-8", errors="replace").splitlines()),
                "bytes": f.stat().st_size,
                "builtin": f.stem == "rab",
            })
    except OSError as e:
        return {"status": "error", "message": str(e)}
    return {"status": "ok", "modules": mods, "count": len(mods), "directory": str(d)}


@_tool(name="read_module", annotations=RO)
async def read_module(params: ModuleNameInput) -> dict:
    """Read back the source of a saved module."""
    name = record_adjustment("name", params.name, params.name.strip(), "Removed surrounding whitespace")
    path = _aibridge_dir() / f"{name}.py"
    if not path.is_file():
        return {"status": "error", "error_code": "MODULE_NOT_FOUND",
                "message": f"No module '{params.name}'. Call list_modules to see what exists."}
    return {"status": "ok", "module": params.name, "path": str(path),
            "source": path.read_text(encoding="utf-8")}


@_tool(name="detect_clashes", annotations=RO)
async def detect_clashes(params: DetectClashesInput, ctx: Context = None) -> dict:
    """Find Brep intersections; check_intersection tests only bboxes.

    Returns: pairs, contact point, intersection length, overlap/touch/intersect kind."""
    # Real clash / coordination check. Broad phase: an RTree over bounding boxes finds candidate
    # pairs; narrow phase: a true Brep-Brep intersection (not just bbox overlap) with tolerance
    # confirms real contact. Returns each clashing pair with a contact point, intersection length,
    # and kind ('overlap' = hard interpenetration, 'touch'/'intersect' = surfaces meet). Scope with
    # object_ids/layer; empty scope checks every solid in the scene.
    return await _exec_simple("detect_clashes", params.model_dump(exclude_none=True), ctx=ctx)


@_tool(name="select_by_semantic", annotations=RO)
async def select_by_semantic(params: SemanticSelectInput) -> dict:
    """Find elements by type/level/facing; select_objects uses known IDs.

    Facing uses the largest near-vertical face normal; +Y=North. Returns IDs/type/level/orientation; select changes selection."""
    # Semantic selection by type + level + facing orientation -- e.g. 'all south-facing windows on
    # level 3' is type='opening', level=3, orientation='S'. Orientation is derived from each element's
    # geometry (largest near-vertical face normal); +Y is treated as North. Optionally selects the
    # matches in Rhino and always returns their ids with type/level/orientation.
    return await _exec_simple("select_by_semantic", params.model_dump(exclude_none=True))


# Viewport --------------------------------------------------

@_tool(name="capture_viewport", annotations=RO)
async def capture_viewport(params: CaptureInput) -> Any:
    """Capture one view; capture_review_set gives multiple angles.

    auto: JPEG shaded/PNG wireframe. Reframe with fit, not resolution. restore_state: restore camera/mode. Coordinates: model units; lens_length: mm."""
    # Capture the active viewport as JPEG (default for shaded) or PNG (default for wireframe).
    #
    # Phase 1 - no disk round-trip. format='auto' picks based on display mode.
    # restore_state=True (default) saves and restores the viewport camera + display mode after
    # capture, so inspecting the model from any angle never disrupts the user's current view.
    # Pass view='Top' and/or display_mode= to temporarily switch before capturing.
    # For explicit camera overrides, either use capture_inspection_view or pass
    # view={location:[x,y,z], target:[x,y,z], projection:'parallel|perspective', lens_length:35}.
    #
    # FRAMING: width/height set the output RESOLUTION, and the live viewport's aspect is
    # unrelated to it, so a differently-shaped request widens the field of view rather than
    # reframing. Do not hunt for a camera - pass `fit` and let the server solve it:
    #     capture_viewport(fit="by_layer:Massing", width=1600, height=900)
    #     capture_viewport(fit={"selector": "all", "margin": 0.1}, width=1200, height=1200)
    # fit frames that selection exactly to the requested aspect, and is repeatable.
    #
    # Pass as_json=true to get the base64 JSON payload instead of MCP image content.
    payload = params.model_dump(exclude_none=True)
    as_json = payload.pop("as_json", False)
    if isinstance(payload.get("view"), dict):
        view_payload = payload.pop("view")
        payload.update(view_payload)
        result = await _exec_simple("capture_inspection_view", payload)
    else:
        result = await _exec_simple("capture_viewport", payload)
    return result if as_json else _as_mcp_image(result)


@_tool(name="capture_viewport_json", annotations=RO)
async def capture_viewport_json(params: CaptureInput) -> dict:
    """Return capture_viewport as base64 JSON metadata; equivalent to as_json=true."""
    # Capture the viewport and return the full JSON payload with base64 + metadata.
    #
    # Alias for capture_viewport(as_json=true) - kept for backward compatibility (full profile only).
    payload = params.model_dump(exclude_none=True)
    payload.pop("as_json", None)
    if isinstance(payload.get("view"), dict):
        view_payload = payload.pop("view")
        payload.update(view_payload)
        return await _exec_simple("capture_inspection_view", payload)
    return await _exec_simple("capture_viewport", payload)


@_tool(name="get_viewport_image", annotations=RO)
async def get_viewport_image(params: CaptureInput) -> Any:
    """McNeel-compatible viewport capture: returns metadata text plus an image content block."""
    payload = params.model_dump(exclude_none=True)
    payload.pop("as_json", None)
    if isinstance(payload.get("view"), dict):
        view_payload = payload.pop("view")
        payload.update(view_payload)
        result = await _exec_simple("capture_inspection_view", payload)
    else:
        result = await _exec_simple("capture_viewport", payload)
    return _image_with_metadata(result)


@_tool(name="capture_inspection_view", annotations=RO)
async def capture_inspection_view(params: InspectionCaptureInput) -> Any:
    """Capture from a temporary camera; capture_viewport(view={...}) also accepts camera overrides.

    Restores by default; as_json returns base64/metadata. Coordinates use model units; lens_length is mm."""
    # Temporarily inspect from a requested camera, return an image, then restore the viewport.
    #
    # Pass as_json=true to get the base64 JSON payload instead of MCP image content.
    payload = params.model_dump(exclude_none=True)
    as_json = payload.pop("as_json", False)
    result = await _exec_simple("capture_inspection_view", payload)
    return result if as_json else _as_mcp_image(result)


@_tool(name="capture_inspection_view_json", annotations=RO)
async def capture_inspection_view_json(params: InspectionCaptureInput) -> dict:
    """Return capture_inspection_view as base64 JSON metadata; equivalent to as_json=true."""
    # Inspection capture with full JSON metadata instead of image-only content.
    #
    # Alias for capture_inspection_view(as_json=true) - kept for backward compatibility (full profile only).
    payload = params.model_dump(exclude_none=True)
    payload.pop("as_json", None)
    return await _exec_simple("capture_inspection_view", payload)


@_tool(name="capture_review_set", annotations=RO)
async def capture_review_set(params: ReviewCaptureInput) -> Any:
    """Capture multiple angles; capture_viewport gives one.

    Coordinates: model units. Returns: per-view metadata/images."""
    # Capture a multi-angle architectural review set in one call.
    #
    # Returns metadata + image blocks for hero, plan, elevation, and detail views.
    # Use this after geometry edits so the AI can self-debug without asking the user
    # to rotate the Rhino viewport.
    target = params.target or [0.0, 0.0, 0.0]
    box_min = params.box_min
    box_max = params.box_max
    distance = params.distance or 22000.0
    display_mode = params.display_mode

    # Try to use the actual scene bbox when the caller did not provide one.
    if box_min is None or box_max is None or params.target is None:
        scene = await _exec_simple("query_scene", {"scope": "summary"})
        if scene.get("error_code") == "RHINO_NOT_CONNECTED":
            return scene
        bbox = scene.get("bbox") or scene.get("bounding_box") or {}
        mn = bbox.get("min") if isinstance(bbox, dict) else None
        mx = bbox.get("max") if isinstance(bbox, dict) else None
        if isinstance(mn, list) and isinstance(mx, list) and len(mn) >= 3 and len(mx) >= 3:
            box_min = box_min or mn[:3]
            box_max = box_max or mx[:3]
            if params.target is None:
                target = [(mn[i] + mx[i]) / 2.0 for i in range(3)]
                diag = sum((mx[i] - mn[i]) ** 2 for i in range(3)) ** 0.5
                distance = params.distance or max(diag * 1.6, 1000.0)

    base = {
        "width": params.width,
        "height": params.height,
        "max_bytes": params.max_bytes,
        "format": params.format,
        "quality": params.quality,
        "display_mode": display_mode,
        "annotate": params.include_annotations,
        "annotation_scope": params.annotation_scope,
        "max_annotations": params.max_annotations,
    }
    view_map: dict[str, dict[str, Any]] = {
        "hero": {
            **base, "target": target, "direction": [1.0, -1.0, -0.55],
            "distance": distance, "projection": "perspective",
        },
        "plan": {**base, "view": "Top", "display_mode": display_mode or "Technical"},
        "front": {**base, "view": "Front", "display_mode": display_mode or "Technical"},
        "right": {**base, "view": "Right", "display_mode": display_mode or "Technical"},
        "left": {**base, "view": "Left", "display_mode": display_mode or "Technical"},
        "back": {**base, "view": "Back", "display_mode": display_mode or "Technical"},
        "detail": {
            **base, "box_min": box_min, "box_max": box_max,
            "projection": "parallel", "display_mode": display_mode or "Shaded",
        },
    }

    review_adjustments = []
    if params.distance is not None and params.distance != distance:
        review_adjustments.append(dict(param="distance", requested=params.distance, used=distance,
                                       reason="Replaced zero distance with scene framing default"))
    for requested in params.views:
        used = requested.strip().lower()
        if requested != used:
            item = dict(param="views", requested=requested, used=used, reason="Canonical view name")
            if item not in review_adjustments:
                review_adjustments.append(item)
    content: list[Any] = [{
        **({"adjusted": review_adjustments} if review_adjustments else {}),
        "status": "ok",
        "review_set": params.views,
        "target": target,
        "box_min": box_min,
        "box_max": box_max,
        "note": "Each following metadata block is immediately followed by its image content.",
    }]
    for requested in params.views:
        name = requested.strip().lower()
        payload = view_map.get(name)
        if payload is None:
            content.append({"status": "error", "capture_name": requested, "message": f"Unknown review view '{requested}'."})
            continue
        if name == "detail" and (not box_min or not box_max):
            payload = {**base, "target": target, "direction": [1.0, -1.0, -0.55], "distance": distance, "projection": "perspective"}
        command = "capture_viewport" if "view" in payload else "capture_inspection_view"
        result = await _exec_simple(command, {k: v for k, v in payload.items() if v is not None})
        content.extend(_named_image_content(name, result))
        if result.get("error_code") == "RHINO_NOT_CONNECTED":
            content[0].update(result)
            break
    return content


@_tool(name="compare_before_after", annotations=WR)
async def compare_before_after(params: BeforeAfterInput) -> Any:
    """Compare batch before/after pixels; batch alone skips captures.

    Returns: captures, batch results, diff metrics/image."""
    # Capture before, run a batch, capture after, and return visual diff metrics.
    #
    # This is the model's QA loop: see the starting state, perform edits atomically,
    # see the result, and get a coarse pixel-change score in one tool call.
    capture_params = params.capture.model_dump(exclude_none=True)
    capture_params.pop("as_json", None)
    capture_params["restore_state"] = True
    before = await _exec_simple("capture_viewport", capture_params)
    if before.get("error_code") == "RHINO_NOT_CONNECTED":
        return before
    raw_commands = [c.model_dump() for c in params.commands]
    batch_result = await _exec_batch(raw_commands, atomic=params.atomic, stop_on_error=params.stop_on_error)
    after = await _exec_simple("capture_viewport", capture_params)
    # cv2 decode/diff is CPU-bound - run off the event loop so concurrent
    # protocol-5 calls (ping, reads) stay responsive.
    diff = await asyncio.to_thread(
        _compare_base64_images, before.get("image_base64"), after.get("image_base64")
    )
    batch_ok = batch_result.get("status") == "ok"
    rolled_back = bool(batch_result.get("rolled_back"))

    meta = {
        "status": "ok" if batch_ok else "error",
        "batch": batch_result,
        "batch_applied": batch_ok and not rolled_back,
        "rolled_back": rolled_back,
        "diff": {k: v for k, v in diff.items() if k != "diff_base64"},
        "diff_interpretation": (
            "Diff reflects the committed edit."
            if batch_ok and not rolled_back
            else "Diff is diagnostic only; the batch failed or rolled back."
        ),
        "note": "Returned content order: metadata, before image, after image, optional diff heatmap.",
    }
    for result in (batch_result, after):
        if result.get("error_code") == "RHINO_NOT_CONNECTED":
            meta.update({key: result[key] for key in ("status", "error_code", "message", "error")})
            break
    content: list[Any] = [meta]
    content.extend(_named_image_content("before", before))
    content.extend(_named_image_content("after", after))
    if params.include_diff_image and diff.get("status") == "ok" and diff.get("diff_base64"):
        content.extend(_named_image_content("diff_heatmap", diff, key="diff_base64", default_format="png"))
    return content


@_tool(name="set_view", annotations=WI)
async def set_view(params: ViewInput) -> dict:
    """Switch viewport to a named projection: Top, Front, Right, Left, Back, Perspective."""
    # The plugin accepts any name and reports its Perspective fallback.
    return await _exec_simple("set_view", params.model_dump())


@_tool(name="set_display_mode", annotations=WI)
async def set_display_mode(params: DisplayInput) -> dict:
    """Set the active viewport display mode: Wireframe, Shaded, Rendered, Arctic, Ghosted, etc."""
    return await _exec_simple("set_display_mode", params.model_dump())


@_tool(name="select_objects", annotations=WI)
async def select_objects(params: SelectInput) -> dict:
    """Select objects by GUID. clear_selection=True (default) deselects everything first."""
    return await _exec_simple("select_objects", params.model_dump())


@_tool(name="set_selection", annotations=WI)
async def set_selection(params: SelectInput) -> dict:
    """McNeel-compatible alias for selecting objects by GUID."""
    return await _exec_simple("select_objects", params.model_dump())


@_tool(name="set_camera", annotations=WI)
async def set_camera(params: SetCameraInput) -> dict:
    """Set camera or frame bbox; set_view uses named projections.

    location+target or box_min+box_max; mixed modes need fit='bbox'/'camera'. Coordinates: model units; lens_length: mm."""
    # Precisely position the viewport camera.
    #
    # Two MUTUALLY EXCLUSIVE modes:
    # 1. Explicit camera: location + target (+ optional lens_length, projection).
    # 2. Bbox framing: box_min + box_max - camera distance auto-computed to fit the box.
    #
    # Passing both is ambiguous and is rejected unless you also pass fit='bbox' or
    # fit='camera' to say which one wins. (Previously the server silently picked one.)
    #
    # Examples:
    #     set_camera(location=[10000, -15000, 8000], target=[0, 0, 3000])
    #     set_camera(box_min=[0,0,0], box_max=[12000,8000,15000], projection="perspective")
    problems = V.positive(params.model_dump(), ("lens_length",))
    for key in ("location", "target", "box_min", "box_max"):
        if getattr(params, key) is not None:
            problems += V.vector(getattr(params, key), key)
    # Unknown projection strings preserve the active plugin projection.
    # fit is server-only: it selects a framing mode only when both are given.
    if params.location is not None and params.location == params.target:
        problems.append(V.problem("target", "camera location equals target", "Supply a target different from location."))
    if params.box_min is not None and params.box_max is not None and len(params.box_min) == len(params.box_max) == 3:
        if any(lo > hi for lo, hi in zip(params.box_min, params.box_max)) or params.box_min == params.box_max:
            problems.append(V.problem("box_max", "unordered or degenerate bounding box", "Supply ordered corners with nonzero extent on at least one axis."))
    data = params.model_dump(exclude_none=True)
    fit = data.pop("fit", None)
    if fit is not None:
        canonical_fit = fit.lower()
        record_adjustment("fit", fit, canonical_fit, "Canonical framing mode")
        fit = canonical_fit
    has_box = params.box_min is not None or params.box_max is not None
    has_cam = params.location is not None or params.target is not None
    if has_box and has_cam and fit not in ("bbox", "camera"):
        problems.append(V.problem("fit", "ambiguous camera and bbox modes", "Pass fit='bbox' or fit='camera', or supply only one mode."))
    if has_box and not (params.box_min is not None and params.box_max is not None):
        problems.append(V.problem("box_max" if params.box_max is None else "box_min", "incomplete bounding box", "Supply both box_min and box_max."))
    if has_cam and not (params.location is not None and params.target is not None):
        problems.append(V.problem("target" if params.target is None else "location", "incomplete camera", "Supply both location and target."))
    if not has_box and not has_cam:
        problems.append(V.problem("location", "missing camera framing", "Supply location/target or box_min/box_max."))
    if problems:
        return V.invalid_arguments(problems)
    if has_box and has_cam:
        ignored = ("location", "target") if fit == "bbox" else ("box_min", "box_max")
        for key in ignored:
            record_adjustment(key, data.pop(key, None), None, f"Ignored because fit={fit!r} selected the other framing mode")
    return await _exec_simple("set_camera", data)


@_tool(name="get_rhino_commands", annotations=RO)
async def get_rhino_commands(params: GetRhinoCommandsInput) -> dict:
    """Discover live Rhino commands before run_command."""
    # List all registered Rhino command names (live, not hardcoded).
    #
    # Use this to discover whether a command like Contour, FilletEdge, or ProjectCurves exists
    # before calling it via execute_script or batch. filter narrows by substring (case-insensitive).
    return await _exec_simple("get_rhino_commands", params.model_dump())


# Geometry ops --------------------------------------------------

@_tool(name="get_cross_section", annotations=WR)
async def get_cross_section(params: CrossSectionInput) -> dict:
    """Cut a solid at a Z height and return section curves - useful for plan views."""
    return await _exec_simple("get_cross_section", params.model_dump(exclude_none=True))


@_tool(name="get_section_profile", annotations=RO)
async def get_section_profile(params: SectionProfileInput) -> dict:
    """Return a read-only section profile as polylines + SVG, without adding Rhino objects."""
    return await _exec_simple("get_section_profile", params.model_dump(exclude_none=True))


@_tool(name="get_silhouette", annotations=RO)
async def get_silhouette(params: SilhouetteInput) -> dict:
    """Return cheap directional silhouette feedback as SVG/polyline rectangles."""
    return await _exec_simple("get_silhouette", params.model_dump(exclude_none=True))


@_tool(name="loft_surface", annotations=WR)
async def loft_surface(params: LoftInput) -> dict:
    """Create one or more lofted Breps/surfaces from ordered curve ids."""
    # The plugin maps unknown integers to Normal and reports the adjustment.
    problems = V.ids(params.curve_ids, "curve_ids", 2)
    if problems:
        return V.invalid_arguments(problems)
    return await _exec_simple("loft_surface", params.model_dump(exclude_none=True))


@_tool(name="sweep1", annotations=WR)
async def sweep1(params: Sweep1Input) -> dict:
    """Create a one-rail sweep from a rail curve and one or more profile curves."""
    return await _exec_simple("sweep1", params.model_dump(exclude_none=True))


@_tool(name="sweep2", annotations=WR)
async def sweep2(params: Sweep2Input) -> dict:
    """Create a two-rail sweep from two rail curves and one or more profile curves."""
    return await _exec_simple("sweep2", params.model_dump(exclude_none=True))


@_tool(name="pipe_curve", annotations=WR)
async def pipe_curve(params: PipeInput) -> dict:
    """Create a pipe Brep around a curve."""
    return await _exec_simple("pipe_curve", params.model_dump(exclude_none=True))


@_tool(name="extrude_curve", annotations=WR)
async def extrude_curve(params: ExtrudeCurveInput) -> dict:
    """Extrude a curve along a vector, optionally capping closed profiles."""
    problems = V.ids([params.curve_id], "curve_id") + V.vector(params.direction, "direction", nonzero=True)
    if problems:
        return V.invalid_arguments(problems)
    return await _exec_simple("extrude_curve", params.model_dump(exclude_none=True))


@_tool(name="network_surface", annotations=WR)
async def network_surface(params: NetworkSurfaceInput) -> dict:
    """Create an edge/network surface from boundary or section curves."""
    return await _exec_simple("network_surface", params.model_dump(exclude_none=True))


@_tool(name="sphere_patch", annotations=WR)
async def sphere_patch(params: SpherePatchInput) -> dict:
    """Create a rectangular patch sampled from a sphere, useful for shell studies."""
    return await _exec_simple("sphere_patch", params.model_dump(exclude_none=True))


@_tool(name="trim_with_planes", annotations=WR)
async def trim_with_planes(params: TrimWithPlanesInput) -> dict:
    """Trim a Brep by one or more half-space planes. Auto-checkpoints by default."""
    return await _exec_simple("trim_with_planes", params.model_dump(exclude_none=True))


@_tool(name="boolean_operation", annotations=WR)
async def boolean_operation(params: BooleanInput) -> dict:
    """Boolean union / difference / intersection between two objects."""
    problems = V.choice(params.operation.lower(), "operation", ("union", "difference", "intersection"))
    problems += V.ids([params.object_id_a], "object_id_a") + V.ids([params.object_id_b], "object_id_b")
    if params.object_id_a and params.object_id_a == params.object_id_b:
        problems.append(V.problem("object_id_b", "same operand twice", "Supply two different object ids."))
    if problems:
        return V.invalid_arguments(problems)
    return await _exec_simple("boolean_operation", params.model_dump())


@_tool(name="delete_objects", annotations=WR)
async def delete_objects(
    params: DeleteInput,
    ctx: Context = None,
    gate: Annotated[ElicitationResult[_Confirmation], Resolve(_delete_gate)] = None,
) -> dict:
    """Delete GUIDs or selectors: all, by_layer:Layer, by_name:Pattern, selected.

    'all' and large deletes (RHINO_CONFIRM_DELETE_OVER, default 25) require user agreement. Clients with elicitation ask directly; confirm=true cannot bypass it. Otherwise needs_confirmation returns the facts: re-call with confirm=true only if the user requested that deletion. cancelled means declined: do not retry; ask in chat."""
    # Delete objects by GUID or selector string: 'all', 'by_layer:Layer', 'by_name:Pattern', 'selected'.
    #
    # Large deletes (RHINO_CONFIRM_DELETE_OVER, default 25 objects) and anything under
    # 'all' need the user's go-ahead. If the client can ask the user, it does. If it
    # cannot, the first call returns status 'needs_confirmation' with the facts: re-call
    # with confirm=true only if that matches what the user asked for, otherwise ask them
    # in chat. Status 'cancelled' means the user said no - do not retry; ask them in chat.
    may_run, verdict, response = _decide(gate)
    if not may_run:
        if response is not None:
            return response
        return _not_confirmed(verdict or "cancelled", "deleting these objects")
    result = await _exec_simple("delete_objects", params.model_dump(exclude={"confirm"}))
    if verdict in ("accepted", "model_confirmed"):
        result["confirmation"] = verdict
    return result

# Escape hatches --------------------------------------------------

@_tool(name="execute_script", annotations=WR)
async def execute_script(params: ScriptInput, ctx: Context = None) -> dict:
    """Run IronPython 2 in Rhino; prefer structured tools; Python 3: execute_python3.

    Preimported: rs/sc/Rhino/System/rab; rab.help(): signatures/units. No f-strings, type hints, future annotations, re.fullmatch, open(encoding=); use io.open. Traps: open periodic curves -> rab.periodic_curve; inverted booleans -> rab.orient/boolean_diff; silent cap failures -> rab.cap. undo_name: undo record."""
    # Run arbitrary Python inside Rhino. Powerful escape hatch — prefer structured tools.
    #
    # START WITH `rab.help()` — it prints the whole helper API with signatures AND the
    # document's unit system, so you never guess a name or a scale.
    #
    # KNOWN RHINOCOMMON TRAPS (these fail SILENTLY and produce plausible geometry —
    # use the rab wrapper instead of the raw call):
    #   - Curve.CreateInterpolatedCurve(pts, 3, ChordPeriodic) returns an OPEN,
    #     non-periodic curve. Lofting it splits the skin at the seam.  -> rab.periodic_curve(pts)
    #   - Lofted+capped Breps often come back with INWARD normals, and a boolean
    #     difference against an inverted solid ADDS material (recesses become bulges).
    #     AddBrep() re-orients on insert, so auditing the document afterwards shows
    #     nothing wrong.  -> rab.orient(brep); rab.boolean_diff already checks this.
    #   - Brep.CreatePlanarBreps needs an explicit System.Array[Curve]; a single Curve
    #     silently returns zero results.  -> rab.cap(curve)
    #
    # Auto-imported preamble: rhinoscriptsyntax as rs, scriptcontext as sc, Rhino, System,
    # and `rab` — a concise helper library. PREFER rab for common elements:
    #   rab.wall((0,0,0), (12000,0,0), height=3000, thickness=200)
    #   rab.slab([(0,0),(30000,0),(30000,18000),(0,18000)], thickness=250, z=3600)
    #   for pt in rab.grid((0,0), 4, 3, 8400, 8400): rab.column(pt, h=3600)
    #   rab.extrude(points, height, z=0, layer_path=...)   # closed profile -> solid
    #   rab.ids_on("Wall"), rab.bbox(ids), rab.move(ids, [dx,dy,dz]), rab.copy_to(ids, v)
    #   rab.boolean_diff(a_id, b_id)   # validity-checked, raises with a useful hint
    #   rab.layer("Building::Walls", color=[180,60,60]), rab.info()
    # Use undo_name to wrap in an undo record.
    #
    # IMPORTANT — Rhino uses IronPython 2. Avoid these Python 3-isms:
    #   - open(path, encoding='utf-8')  →  use io.open(path, encoding='utf-8')
    #   - re.fullmatch(pat, s)          →  use re.match(pat + '$', s)
    #   - from __future__ import annotations  →  not supported, remove it
    #   - f-strings                      →  use .format() or % formatting
    #   - type hints (x: int = 0)        →  remove annotations
    data = params.model_dump(exclude_none=True, by_alias=False)
    # Normalize alias: if 'script' came through, map to 'code' for C#
    if "script" in data and "code" not in data:
        data["code"] = data.pop("script")
    if _RAB_ENABLED and isinstance(data.get("code"), str):
        data["code"] = _RAB_BOOTSTRAP + data["code"]
    result = await _exec_simple("execute_script", data, ctx=ctx)
    # Compact mode: if result has many object_ids, summarize to save tokens
    if isinstance(result, dict):
        ids = result.get("object_ids", [])
        if isinstance(ids, list) and len(ids) > 20:
            result["object_ids_count"] = len(ids)
            result["object_ids_sample"] = ids[:5]
            result["object_ids"] = f"[{len(ids)} objects — use query_scene to inspect]"
    return result


@_tool(name="run_python", annotations=WR)
async def run_python(params: ScriptInput) -> dict:
    """McNeel-compatible alias for execute_script. Prefer structured tools when possible."""
    return await execute_script(params)


@_tool(name="execute_python3", annotations=WR)
async def execute_python3(params: Python3Input, ctx: Context = None) -> dict:
    """Run CPython 3 inside Rhino; use execute_script for IronPython/rab.

    Requires Developer mode. auto prefers inprocess, falling back to rhinocode (Rhino 8.11+); inprocess requires plugin support. Timeout/missing results may leave partial work; failures are never rerun.
    Returns: captured output and script errors."""
    # Run CPython 3 inside Rhino through the plugin's in-process Script Editor runner.
    #
    # engine="auto" prefers in-process when advertised, otherwise uses the rhinocode
    # CLI (Rhino 8.11+). "inprocess" requires the updated plugin; "rhinocode" forces
    # the CLI. Requires Developer mode. Returns captured output and script errors.
    # A timeout or missing result may leave partial work; failures are never rerun.
    engine = "CPython 3 (in-process)" if params.engine == "inprocess" else "RhinoCode CPython 3"

    def finish(result: dict) -> dict:
        result.setdefault("engine", engine)
        result.setdefault("traceback", None)
        result.setdefault("error_code", None)
        truncated = bool(result.get("output_truncated", False))
        for key in ("stdout", "stderr", "traceback"):
            if key == "traceback" and result[key] is None:
                continue
            result[key], cut = _cap_output(result.get(key) or "")
            truncated = truncated or cut
        result["output_truncated"] = truncated
        return result

    blocked, health = await _developer_mode_required()
    if blocked:
        return finish(blocked)

    if params.engine != "rhinocode":
        try:
            conn = await get_connection()
            available = conn.supports("py3_inproc")
            if available:
                engine = "CPython 3 (in-process)"
                resp = await conn.send_command(
                    "run_python3", {"code": params.code, "keep_script": params.keep_script},
                    timeout=params.timeout_seconds, on_progress=_progress_bridge(ctx),
                )
                result = dict(resp.result or {})
                result["status"] = "ok" if resp.ok else "error"
                if resp.message:
                    result["message"] = resp.message
                if resp.scene_version is not None:
                    result.setdefault("scene_version", resp.scene_version)
                if result.get("error_code") == "PY3_NO_RESULT":
                    result["retry_hint"] = (
                        "The script may have partly run. Do not retry automatically; inspect "
                        'the scene and diagnostics before explicitly using engine="rhinocode".'
                    )
                return finish(result)
            if params.engine == "inprocess":
                return finish({
                    "status": "error", "error_code": "PY3_INPROC_UNAVAILABLE",
                    "message": "The plugin does not advertise the in-process CPython runner.",
                    "retry_hint": 'Update the Rhino plugin, or use engine="rhinocode".',
                })
        except RhinoConnectionError as exc:
            return finish({
                **_connection_error(exc),
                "retry_hint": (
                    "The script may have partly run. Do not retry automatically; inspect "
                    'the scene before explicitly using engine="rhinocode".'
                ),
            })

    version = _parse_rhino_version(health.get("rhino_version"))
    if version is None or version < (8, 11):
        return finish({
            "status": "error",
            "error_code": "RHINOCODE_UNSUPPORTED_RHINO_VERSION",
            "message": "execute_python3 requires Rhino 8.11+ with RhinoCode script server support.",
            "rhino_version": health.get("rhino_version", "unknown"),
            "retry_hint": "Use execute_script on Rhino 8.9, or update Rhino to 8.11+ for CPython 3.",
        })

    rhinocode = _find_rhinocode()
    if not rhinocode:
        return finish({
            "status": "error",
            "error_code": "RHINOCODE_NOT_FOUND",
            "message": "Could not find Rhino 8's rhinocode CLI.",
            "retry_hint": r"Install/update Rhino 8.11+, or add C:\Program Files\Rhino 8\System to PATH.",
        })

    start = await _exec_simple("start_script_server", {})
    if start.get("error_code") == "RHINO_NOT_CONNECTED":
        return finish(start)
    if start.get("status") != "ok" or start.get("started") is not True:
        return finish({
            "status": "error",
            "error_code": "SCRIPT_SERVER_FAILED",
            "message": "Could not start RhinoCode script server. Rhino 8.11+ is required.",
            "start_result": start,
        })

    work = tempfile.mkdtemp(prefix="rab_py3_")
    user_path = os.path.join(work, "script.py")
    result_path = os.path.join(work, "result.json")
    runner_path = os.path.join(work, "run.py")
    with open(user_path, "w", encoding="utf-8") as f:
        f.write(params.code if params.code.endswith("\n") else params.code + "\n")
    with open(runner_path, "w", encoding="utf-8") as f:
        f.write(_py3_harness(user_path, result_path))

    args = [rhinocode]
    if params.rhino_id:
        args.extend(["--rhino", params.rhino_id])
    args.extend(["script", runner_path])

    t0 = time.monotonic()
    deadline = t0 + params.timeout_seconds
    # The CLI only hands the file over (~1s); the real wait is on the result file.
    proc = await _run_process(args, min(params.timeout_seconds, 30))
    keep = params.keep_script

    base: dict[str, Any] = {"engine": "RhinoCode CPython 3", "rhinocode": rhinocode,
                            "returncode": proc["returncode"]}
    if keep:
        base["script_path"] = user_path
    try:
        if proc["returncode"] != 0:
            return finish({
                **base, "status": "error", "error_code": "RHINOCODE_FAILED",
                "message": "rhinocode could not hand the script to Rhino's script server.",
                "stdout": proc["stdout"], "stderr": proc["stderr"],
                "retry_hint": "Check `rhinocode list` shows this Rhino, or pass rhino_id.",
            })

        rec = await _await_result_file(result_path, deadline)
        elapsed_ms = round((time.monotonic() - t0) * 1000, 1)
        if rec is None:
            # The script may still be running inside Rhino - it cannot be cancelled
            # from here. Keep the work dir so its result can still be read later.
            keep = True
            return finish({
                **base, "status": "error", "error_code": "PY3_TIMEOUT",
                "message": (f"No result after {params.timeout_seconds}s. The script may still "
                            "be running inside Rhino; its output will land in result_path."),
                "result_path": result_path, "elapsed_ms": elapsed_ms,
                "retry_hint": "Raise timeout_seconds (max 300) or split the work into phases.",
            })

        ok = bool(rec.get("ok"))
        result = {
            **base, "status": "ok" if ok else "error",
            "stdout": rec.get("stdout") or "", "stderr": rec.get("stderr") or "",
            "elapsed_ms": elapsed_ms,
        }
        if rec.get("exit_code") is not None:
            result["exit_code"] = rec["exit_code"]
        if not ok:
            result["error_code"] = "PY3_SCRIPT_ERROR"
            result["traceback"] = rec.get("traceback")
            result["message"] = "The script raised inside Rhino - see traceback."
        return finish(result)
    finally:
        if not keep:
            shutil.rmtree(work, ignore_errors=True)


@_tool(name="undo", annotations=WI)
async def undo(params: UndoInput) -> dict:
    """Undo one or more Rhino operations."""
    return await _exec_simple("undo", params.model_dump())


@_tool(name="get_log", annotations=RO)
async def get_log(params: LogInput) -> dict:
    """Read recent bridge logs for debugging; errors_only filters errors/warnings.

    limit also accepts alias count."""
    # Fetch recent bridge log entries for debugging.
    #
    # limit: max entries to return (default 50, alias: count).
    # errors_only: True filters to errors/warnings only.
    return await _exec_simple("get_log", params.model_dump(by_alias=True))


# Materials --------------------------------------------------

@_tool(name="set_layer_material", annotations=WI)
async def set_layer_material(params: LayerMaterialInput) -> dict:
    """Update layer display color and render PBR material; use set_pbr_material for texture maps."""
    # Set PBR material properties on a layer - color, roughness, metallic, opacity, emission.
    #
    # Updates both the layer display color and the render material (Rendered/Arctic/Raytraced).
    #
    # Examples:
    #     set_layer_material(layer="Wall", color=[220, 210, 195], roughness=0.8)
    #     set_layer_material(layer="Glass", color=[180, 220, 255], opacity=0.2, roughness=0.05)
    #     set_layer_material(layer="Core::Walls", color=[80, 80, 80], metallic=0.0, roughness=0.9)
    return await _exec_simple("set_layer_material", params.model_dump(exclude_none=True))


# Native commands --------------------------------------------------

@_tool(name="run_command", annotations=WR)
async def run_command(params: RunCommandInput) -> dict:
    """Run a Rhino command string when no structured tool covers it; use execute_script for Python and better output capture.

    No rollback guarantee.
    Returns: new object IDs and command-line output."""
    # Execute any Rhino command string via RhinoApp.RunScript.
    #
    # Escape hatch for commands not covered by structured tools. Tracks newly created objects
    # and captures command-line output (including print() from RunPythonScript).
    # For full Python script execution with better output capture, use execute_script instead.
    # Prefer structured tools when available - run_command has no rollback guarantee.
    #
    # Examples:
    #     run_command(command="_Contour _SelAll _Enter 0,0,0 0,0,1 3000")
    #     run_command(command="_FilletEdge _SelId <guid> _Enter 50")
    #     run_command(command="_Make2D _SelAll _Enter")
    return await _exec_simple("run_command", params.model_dump())


# Entry point --------------------------------------------------



# =============================================================================
# SECTIONS & PLANS
# =============================================================================

@_tool(name="create_section", annotations=WR)
async def create_section(label: str = "", start_x: Optional[float] = None, start_y: Optional[float] = None, start_z: Optional[float] = None, end_x: Optional[float] = None, end_y: Optional[float] = None, end_z: Optional[float] = None, view_side: str = "left") -> dict:
    """Create a persistent section line with arrowheads; use section_preview for temporary inspection.

    Default line is at model center: reposition it, then cut_section."""
    # Create an architectural section line with arrowheads on a dedicated layer. The model will place a default section line at the model center — reposition it and call cut_section when satisfied.
    # The plugin treats every value other than case-insensitive right as left.
    problems = []
    coordinates = dict(start_x=start_x, start_y=start_y, start_z=start_z, end_x=end_x, end_y=end_y, end_z=end_z)
    if any(v is not None for v in coordinates.values()):
        for key in ("start_x", "start_y", "end_x", "end_y"):
            if coordinates[key] is None:
                problems.append(V.problem(key, "incomplete section line", f"Supply {key}."))
        if start_x == end_x and start_y == end_y:
            problems.append(V.problem("end_x", "zero-length section line", "Supply distinct XY endpoints."))
    if problems:
        return V.invalid_arguments(problems)
    params = {"view_side": view_side}
    if label: params["label"] = label
    if start_x is not None: params["start_point"] = {"x": start_x, "y": start_y or 0, "z": start_z or 0}
    if end_x is not None: params["end_point"] = {"x": end_x, "y": end_y or 0, "z": end_z or 0}
    return await _exec_simple("create_section", params)


@_tool(name="create_elevation", annotations=WR)
async def create_elevation(label: str = "", direction: str = "north", offset: Optional[float] = None) -> dict:
    """Create an elevation marker for the specified direction (north/south/east/west)."""
    params = {"direction": direction}
    if label: params["label"] = label
    if offset is not None: params["offset"] = offset
    return await _exec_simple("create_elevation", params)


@_tool(name="cut_section", annotations=WR)
async def cut_section(label: str, capture: bool = True, restore_view: bool = True) -> dict:
    """Cut the named section, optionally capture it, and restore the user's viewport by default."""
    return await _exec_simple("cut_section", {"label": label, "capture": capture, "restore_view": restore_view})


@_tool(name="align_view_to_section", annotations=WI)
async def align_view_to_section(label: str) -> dict:
    """Align the viewport camera perpendicular to the named section/elevation cut plane."""
    return await _exec_simple("align_view_to_section", {"label": label})


@_tool(name="create_plan", annotations=WR)
async def create_plan(floor: str, cut_height_mm: float = 1200.0, capture: bool = True, restore_view: bool = True) -> dict:
    """Generate a floor plan, optionally capture it, and restore the user's viewport by default."""
    return await _exec_simple("create_plan", {"floor": floor, "cut_height_mm": cut_height_mm, "capture": capture, "restore_view": restore_view})


@_tool(name="create_all_plans", annotations=WR)
async def create_all_plans(cut_height_mm: float = 1200.0, capture: bool = True) -> dict:
    """Generate floor plans for ALL detected floor levels simultaneously."""
    return await _exec_simple("create_all_plans", {"cut_height_mm": cut_height_mm, "capture": capture})


@_tool(name="list_sections", annotations=RO)
async def list_sections() -> dict:
    """List all sections, elevations, and plans currently defined in the model."""
    return await _exec_simple("list_sections", {})


@_tool(name="update_section", annotations=WR)
async def update_section(label: str, start_x: Optional[float] = None, start_y: Optional[float] = None, start_z: Optional[float] = None, end_x: Optional[float] = None, end_y: Optional[float] = None, end_z: Optional[float] = None) -> dict:
    """Reposition an existing section line and re-cut."""
    params = {"label": label}
    if start_x is not None: params["start_point"] = {"x": start_x, "y": start_y or 0, "z": start_z or 0}
    if end_x is not None: params["end_point"] = {"x": end_x, "y": end_y or 0, "z": end_z or 0}
    return await _exec_simple("update_section", params)


@_tool(name="remove_section", annotations=DE)
async def remove_section(label: str) -> dict:
    """Remove a section, elevation, or plan layer and its clipping plane."""
    return await _exec_simple("remove_section", {"label": label})


# =============================================================================
# ILLUSTRATION & DISPLAY MODES
# =============================================================================

@_tool(name="create_display_mode", annotations=WR)
async def create_display_mode(name: str, preset: str = "", base_mode: str = "", background_color: str = "", edge_color: str = "", edge_thickness: Optional[int] = None, silhouette_thickness: Optional[int] = None, show_edges: Optional[bool] = None, show_silhouettes: Optional[bool] = None, shading_enabled: Optional[bool] = None) -> dict:
    """Create an illustration display mode; use set_display_mode to switch existing modes.

    Presets: diagram, technical, blueprint, sketch, axonometric, atmospheric, monochrome, cutaway."""
    # Create a custom Rhino display mode for illustration. Presets: diagram, technical, blueprint, sketch, axonometric, atmospheric, monochrome, cutaway.
    params = {"name": name}
    if preset: params["preset"] = preset
    if base_mode: params["base_mode"] = base_mode
    if background_color: params["background_color"] = background_color
    if edge_color: params["edge_color"] = edge_color
    if edge_thickness is not None: params["edge_thickness"] = edge_thickness
    if silhouette_thickness is not None: params["silhouette_thickness"] = silhouette_thickness
    if show_edges is not None: params["show_edges"] = show_edges
    if show_silhouettes is not None: params["show_silhouettes"] = show_silhouettes
    if shading_enabled is not None: params["shading_enabled"] = shading_enabled
    return await _exec_simple("create_display_mode", params)


@_tool(name="apply_display_mode", annotations=WI)
async def apply_display_mode(name: str) -> dict:
    """Apply a display mode (built-in or custom AI- mode) to the active viewport."""
    return await _exec_simple("apply_display_mode", {"name": name})


@_tool(name="list_display_modes", annotations=RO)
async def list_display_modes() -> dict:
    """List all available display modes including custom AI-created ones."""
    return await _exec_simple("list_display_modes", {})


@_tool(name="adjust_display_mode", annotations=WR)
async def adjust_display_mode(name: str, background_color: str = "", edge_color: str = "", edge_thickness: Optional[int] = None, silhouette_thickness: Optional[int] = None) -> dict:
    """Adjust parameters of an existing custom AI display mode."""
    params = {"name": name}
    if background_color: params["background_color"] = background_color
    if edge_color: params["edge_color"] = edge_color
    if edge_thickness is not None: params["edge_thickness"] = edge_thickness
    if silhouette_thickness is not None: params["silhouette_thickness"] = silhouette_thickness
    return await _exec_simple("adjust_display_mode", params)


@_tool(name="delete_display_mode", annotations=DE)
async def delete_display_mode(name: str) -> dict:
    """Delete a custom AI display mode (only AI- prefixed modes can be deleted)."""
    return await _exec_simple("delete_display_mode", {"name": name})


@_tool(name="capture_illustration", annotations=RO)
async def capture_illustration(display_mode: str = "", width: int = 1600, height: int = 1200, style_notes: str = "", restore_mode: bool = True) -> dict:
    """Capture the viewport as an illustration using the specified or current display mode."""
    params = {"width": width, "height": height, "restore_mode": restore_mode}
    if display_mode: params["display_mode"] = display_mode
    if style_notes: params["style_notes"] = style_notes
    return await _exec_simple("capture_illustration", params)


# =============================================================================
# MATERIAL INTELLIGENCE
# =============================================================================

@_tool(name="search_materials", annotations=RO)
async def search_materials(keyword: str, limit: int = 5) -> dict:
    """Search AmbientCG for PBR assets; pass a result asset_id to download_material.

    Returns: candidates, previews and physical dimensions."""
    # Search AmbientCG for PBR materials matching keyword. Returns candidates with names, preview info, and real-world dimensions. Call download_material with a specific asset_id to proceed.
    try:
        from rhino_architect.material_downloader import search_materials as _search
        results = _search(keyword, limit)
        return {"status": "ok", "results": results, "count": len(results)}
    except Exception as e:
        return {"status": "error", "message": str(e)}


@_tool(name="download_material", annotations=WR)
async def download_material(asset_id: str, layer_name: str, resolution: str = "2K", confirmed: bool = False) -> dict:
    """Download an AmbientCG PBR asset and apply it to a layer.

    First call confirmed=false for a preview; call confirmed=true only after explicit user approval. asset_id comes from search_materials; resolution: 1K/2K/4K."""
    # Download and apply a PBR material from AmbientCG to a Rhino layer.
    # IMPORTANT: First call with confirmed=False to get a preview of what will be downloaded.
    # Only call with confirmed=True after the user has explicitly approved.
    # asset_id: from search_materials results.
    # layer_name: Rhino layer to assign the material to.
    # resolution: '1K', '2K', or '4K'.
    try:
        from rhino_architect.material_downloader import get_material_info, download_material as _download, compute_uv_repeat
        info = get_material_info(asset_id)
        if not info:
            return {"status": "error", "error_code": "ASSET_NOT_FOUND", "message": f"Asset {asset_id} not found"}

        # Preview mode — return info without downloading
        if not confirmed:
            dims = info.get("dimensionsInMeters", [1.0, 1.0])
            size_m = dims[0] if dims else 1.0
            return {
                "status": "preview",
                "asset_id": asset_id,
                "display_name": info.get("displayName", asset_id),
                "physical_size_m": size_m,
                "resolution": resolution,
                "license": "CC0 (free, no attribution required)",
                "message": f"Ready to download '{info.get('displayName', asset_id)}' ({resolution}, CC0). Call again with confirmed=True to proceed.",
                "confirmed_required": True
            }

        # Download
        result = _download(asset_id, resolution)

        # Get model unit system from Rhino
        ping_result = await _exec_simple("ping", {})
        unit_system = ping_result.get("unit_system", "Meters")

        physical_size_m = result.get("physical_size_m", 1.0)
        uv_repeat = compute_uv_repeat(physical_size_m, unit_system)

        # Apply via C# handler
        apply_params = {
            "layer_name": layer_name,
            "material_name": result["display_name"],
            "maps": result["local_paths"],
            "physical_size_m": physical_size_m,
            "uv_repeat": uv_repeat
        }
        return await _exec_simple("apply_downloaded_material", apply_params)
    except Exception as e:
        return {"status": "error", "message": str(e)}


@_tool(name="edit_material", annotations=WR)
async def edit_material(layer_name: str = "", material_name: str = "", roughness: Optional[float] = None, metallic: Optional[float] = None, diffuse_color: str = "", transparency: Optional[float] = None, texture_scale: Optional[float] = None, texture_rotation: Optional[float] = None) -> dict:
    """Edit properties of an existing Rhino render material on a layer."""
    params = {}
    if layer_name: params["layer_name"] = layer_name
    if material_name: params["material_name"] = material_name
    if roughness is not None: params["roughness"] = roughness
    if metallic is not None: params["metallic"] = metallic
    if diffuse_color: params["diffuse_color"] = diffuse_color
    if transparency is not None: params["transparency"] = transparency
    if texture_scale is not None: params["texture_scale"] = texture_scale
    if texture_rotation is not None: params["texture_rotation"] = texture_rotation
    return await _exec_simple("edit_material", params)


@_tool(name="list_materials", annotations=RO)
async def list_materials() -> dict:
    """List all render materials in the current Rhino document."""
    return await _exec_simple("list_materials", {})


@_tool(name="get_material", annotations=RO)
async def get_material(layer_name: str = "", material_index: Optional[int] = None) -> dict:
    """Get full properties of a render material by layer name or material index."""
    params = {}
    if layer_name: params["layer_name"] = layer_name
    if material_index is not None: params["material_index"] = material_index
    return await _exec_simple("get_material", params)


# =============================================================================
# FILE TRACING
# =============================================================================

@_tool(name="import_dwg", annotations=WR)
async def import_dwg(file_path: str) -> dict:
    """Import DWG/DXF using the native importer and post-process geometry; use trace_pdf for PDF drawings."""
    # Import a DWG or DXF file into Rhino using the native importer (100% accurate, no AI interpretation). Post-processes imported geometry.
    return await _exec_simple("import_dwg", {"file_path": file_path})


@_tool(name="calibrate_scale", annotations=WR)
async def calibrate_scale(point1_x: float, point1_y: float, point1_z: float, point2_x: float, point2_y: float, point2_z: float, known_distance: float, unit: str = "mm") -> dict:
    """Rescale all geometry from two points and their known real-world distance; use after import/tracing when scale is wrong."""
    # Calibrate model scale by specifying two points and their known real-world distance. Rescales all geometry to match. Use after importing or tracing files that may be at wrong scale.
    return await _exec_simple("calibrate_scale", {
        "point1": {"x": point1_x, "y": point1_y, "z": point1_z},
        "point2": {"x": point2_x, "y": point2_y, "z": point2_z},
        "known_distance": known_distance,
        "unit": unit
    })


# =============================================================================
# PDF / FILE TRACING TOOLS  (v4.7)
# =============================================================================

@_tool(name="get_pdf_info", annotations=RO)
async def get_pdf_info(pdf_path: str) -> dict:
    """Inspect PDF pages before trace_pdf to choose a page and check vector versus scanned content.

    pdf_path must be absolute.
    Returns: page count, sizes in mm and vector/text flags."""
    # Inspect a PDF file: page count, page sizes in mm, vector/text content flag.
    #
    # Call this before trace_pdf to choose the right page number and confirm
    # the file is a vector drawing (not a scanned raster).
    #
    # Args:
    #     pdf_path: Absolute path to the PDF file.
    try:
        from rhino_architect.pdf_tracer import get_pdf_info as _info
        return await asyncio.to_thread(_info, pdf_path)
    except ImportError as e:
        return {"error": str(e)}


@_tool(name="preview_pdf_page", annotations=RO)
async def preview_pdf_page(pdf_path: str, page_number: int = 0) -> Any:
    """Preview a PDF page as a PNG image before tracing.

    pdf_path must be absolute; page_number is zero-indexed. as_json returns base64 metadata."""
    # Render a PDF page as a base64 PNG thumbnail for previewing before tracing.
    #
    # Args:
    #     pdf_path: Absolute path to the PDF file.
    #     page_number: 0-indexed page number (default 0).
    try:
        from rhino_architect.pdf_tracer import render_page_preview
        b64 = await asyncio.to_thread(render_page_preview, pdf_path, page_number)
        if b64:
            image = Image(data=base64.b64decode(b64), format="png")
            adjustments = current_adjustments()
            if adjustments:
                return [{"status": "ok", "adjusted": adjustments}, image]
            return image
        return {"error": "Could not render page"}
    except ImportError as e:
        return {"error": str(e)}


@_tool(name="preview_pdf_page_json", annotations=RO)
async def preview_pdf_page_json(pdf_path: str, page_number: int = 0) -> dict:
    """Preview a zero-indexed PDF page as base64 JSON metadata instead of image content; pdf_path must be absolute."""
    # Render a PDF page and return base64 JSON metadata instead of MCP image content.
    try:
        from rhino_architect.pdf_tracer import render_page_preview
        b64 = await asyncio.to_thread(render_page_preview, pdf_path, page_number)
        if b64:
            used_page = next((a["used"] for a in current_adjustments() if a["param"] == "page_number"), page_number)
            return {"status": "ok", "page": used_page, "image_base64": b64, "format": "png",
                    "note": "Render the image to confirm the page looks correct before tracing."}
        return {"status": "error", "error_code": "CAPTURE_FAILED", "message": "Could not render page"}
    except ImportError as e:
        return {"status": "error", "error_code": "MISSING_DEPENDENCY", "message": str(e)}


@_tool(name="trace_pdf", annotations=WR)
async def trace_pdf(
    pdf_path: str,
    page_number: int = 0,
    dpi: int = 300,
    model_unit: str = "mm",
    confidence_threshold: float = 0.65,
    layer_prefix: str = "Traced",
    z_elevation: float = 0.0,
    merge_tolerance_px: float = 5.0,
    min_line_length_px: float = 10.0,
) -> dict:
    """Trace PDF curves/arcs/polylines/text; import_dwg handles CAD.

    Absolute pdf_path; 0-based page_number; model_unit (mm/cm/m/ft/in) must match document. Low confidence: red layer_prefix::REVIEW. dpi sets detail; *_px: pixels; z_elevation: model units. Requires pymupdf/opencv-python/numpy."""
    # Trace a PDF drawing page and import the geometry into Rhino as curves, arcs, polylines and text.
    #
    # Two-step process handled automatically:
    #   1. Python CV pipeline (PyMuPDF + OpenCV) extracts geometry from the PDF.
    #   2. C# TracingManager creates Rhino objects on organised layers.
    #
    # Low-confidence detections go to a '{layer_prefix}::REVIEW' layer (shown in red)
    # so you can inspect and accept/reject them manually.
    #
    # Requirements: pip install pymupdf opencv-python numpy
    #
    # Args:
    #     pdf_path: Absolute path to the PDF file.
    #     page_number: 0-indexed page number (default 0).
    #     dpi: Render resolution. 300 is good for most drawings; use 600 for fine detail.
    #     model_unit: Target model unit ("mm", "cm", "m", "ft", "in"). Must match the Rhino document.
    #     confidence_threshold: Elements below this confidence go to the REVIEW layer (0.0–1.0).
    #     layer_prefix: Prefix for created layers (default "Traced").
    #     z_elevation: Z height at which all geometry is placed.
    #     merge_tolerance_px: Distance in pixels within which collinear segments are merged.
    #     min_line_length_px: Ignore detected lines shorter than this (pixels).
    try:
        from rhino_architect.pdf_tracer import trace_pdf as _trace
    except ImportError as e:
        import sys as _sys
        return {
            "error": f"pdf_tracer import failed: {e}",
            "fix": "Install into the MCP server\'s Python environment:",
            "command": f"{_sys.executable} -m pip install pymupdf opencv-python numpy",
            "python_path": _sys.executable,
            "note": "This is NOT your system Python or Codex Python — it\'s the MCP bridge\'s own venv."
        }

    used_unit = model_unit.strip().lower()
    if used_unit not in ("mm", "cm", "m", "ft", "in"):
        used_unit = "mm"
    model_unit = record_adjustment("model_unit", model_unit, used_unit, "Canonical unit; unknown units use millimetres")

    # Step 1: Extract geometry in Python. The CV pipeline (PyMuPDF + OpenCV) is
    # CPU-bound and can run for many seconds - run it off the event loop so the
    # MCP server (ping, concurrent tool calls) stays responsive.
    trace_result = await asyncio.to_thread(
        _trace,
        pdf_path=pdf_path,
        page_number=page_number,
        dpi=dpi,
        model_unit=model_unit,
        confidence_threshold=confidence_threshold,
        merge_tolerance_px=merge_tolerance_px,
        min_line_length_px=min_line_length_px,
    )

    if "error" in trace_result and not trace_result.get("elements"):
        return trace_result

    meta = trace_result.get("metadata", {})
    elements = trace_result.get("elements", [])

    if not elements:
        return {"status": "ok", "message": "No geometry detected in this page.",
                           "metadata": meta}

    # Step 2: Send to Rhino C# to create objects
    payload = {
        "elements": elements,
        "layer_prefix": layer_prefix,
        "confidence_threshold": confidence_threshold,
        "z_elevation": z_elevation,
        "source_file": meta.get("source_file", os.path.basename(pdf_path)),
        "page_number": page_number,
    }
    rhino_result = await _exec_simple("apply_traced_elements", payload)
    if rhino_result.get("error_code") == "RHINO_NOT_CONNECTED":
        return {**rhino_result, "trace_metadata": meta, "rhino_result": rhino_result}

    return {
        "status": "ok",
        "trace_metadata": meta,
        "rhino_result": rhino_result,
        "note": f"Elements on REVIEW layer need manual inspection. Open layer panel to check '{layer_prefix}::REVIEW'.",
    }


@_tool(name="clear_trace_layers", annotations=DE)
async def clear_trace_layers(layer_prefix: str = "Traced") -> dict:
    """Delete all objects and layers with the prefix created by trace_pdf."""
    # Delete all objects and layers created by a previous trace_pdf call.
    #
    # Args:
    #     layer_prefix: The prefix used when the layers were created (default "Traced").
    return await _exec_simple("clear_trace_layers", {"layer_prefix": layer_prefix})


@_tool(name="get_trace_layers", annotations=RO)
async def get_trace_layers(layer_prefix: str = "Traced") -> dict:
    """List traced layers and object counts for a layer prefix."""
    # List all trace layers and their object counts.
    #
    # Args:
    #     layer_prefix: Layer prefix to search for (default "Traced").
    return await _exec_simple("get_trace_layers", {"layer_prefix": layer_prefix})


# =============================================================================
# DESIGN MEMORY TOOLS
# =============================================================================

@_tool(name="set_design_brief", annotations=WR)
async def set_design_brief(brief: str) -> dict:
    """Store the project brief in .3dm memory at session start; use add_design_rule for individual constraints."""
    # Store the project design brief inside the Rhino file (.3dm UserData).
    #
    # Call this at the start of any significant design session. The brief persists
    # in the .3dm file and survives save/reload. Include: building type, program,
    # key constraints, structural approach, client requirements.
    return await _exec_simple("set_design_brief", {"brief": brief})


@_tool(name="get_design_brief", annotations=RO)
async def get_design_brief() -> dict:
    """Retrieve the project design brief and global design rules stored in the Rhino file."""
    return await _exec_simple("get_design_brief", {})


@_tool(name="tag_object", annotations=WR)
async def tag_object(ids: list[str], tags: dict) -> dict:
    """Persist object metadata in .3dm UserDictionary; use get_provenance for automatic creation context.

    Conventional keys: ai_group, ai_rule, ai_label; ai_relations is a JSON string with children IDs and parent ID."""
    # Write metadata tags to one or more Rhino objects (stored in UserDictionary, persists in .3dm).
    #
    # Useful tag keys:
    #   ai_group    -- logical group name (e.g. 'tower_core_level_3')
    #   ai_rule     -- regeneration rule (e.g. 'concrete 300mm, 8.4m bay')
    #   ai_label    -- human-readable label
    #   ai_relations -- JSON string: {"children": ["id1", "id2"], "parent": "id0"}
    return await _exec_simple("tag_object", {"ids": ids, "tags": tags})


@_tool(name="get_provenance", annotations=RO)
async def get_provenance(id: str) -> dict:
    """Read automatic creation context for an AI-created object.

    Returns: creating tool, parameters and session."""
    # Get the full creation context (provenance) for a Rhino object.
    #
    # Returns: which tool created it, with what parameters, in which session.
    # Answers: 'why does this object exist?' and 'how was it created?'
    # All AI-created objects are auto-tagged at creation time.
    return await _exec_simple("get_provenance", {"id": id})


@_tool(name="search_memory", annotations=RO)
async def search_memory(query: str) -> dict:
    """Search project brief, sessions, groups and object tags by keyword.

    Returns: up to 50 hits with source/context."""
    # Search the design memory for objects, rules, groups, and sessions matching a keyword.
    #
    # Searches across: design brief, session logs, named groups, and all object tags.
    # Returns matching results with source and context (max 50 hits).
    # Example queries: 'tower core', 'concrete 300mm', 'facade A', 'level 3 columns'.
    return await _exec_simple("search_memory", {"query": query})


@_tool(name="get_related_objects", annotations=RO)
async def get_related_objects(id: str, relation: str = "") -> dict:
    """Read stored ai_relations for an object.

    relation: parent/children/mirrors/group; empty returns all relations."""
    # Get objects related to a given object via stored ai_relations tags.
    #
    # relation: 'parent', 'children', 'mirrors', 'group', or '' for all relations.
    # Example: get all windows that belong to a specific facade wall.
    return await _exec_simple("get_related_objects", {"id": id, "relation": relation})


@_tool(name="name_group", annotations=WR)
async def name_group(name: str, ids: list[str]) -> dict:
    """Create/update a named object group persisted in .3dm; retrieve members with get_group."""
    # Create or update a named group of objects stored in the Rhino file.
    #
    # Named groups persist in the .3dm file. Use to label sets of objects:
    # 'tower_core', 'north_facade', 'level_3_columns'. Retrieve with get_group.
    return await _exec_simple("name_group", {"name": name, "ids": ids})


@_tool(name="get_group", annotations=RO)
async def get_group(name: str) -> dict:
    """Get the object IDs belonging to a named group stored in the Rhino file."""
    return await _exec_simple("get_group", {"name": name})


@_tool(name="get_all_groups", annotations=RO)
async def get_all_groups() -> dict:
    """List all named groups and their member object IDs stored in the Rhino file."""
    return await _exec_simple("get_all_groups", {})


@_tool(name="add_design_rule", annotations=WR)
async def add_design_rule(rule: str) -> dict:
    """Persist a global design constraint in .3dm memory; use set_design_brief for the overall program."""
    # Add a global design rule to the project memory (persists in .3dm file).
    #
    # Rules guide future generation decisions. Examples:
    #   'bay spacing must be 8400mm'
    #   'concrete walls 300mm thick'
    #   'floor-to-floor height 3500mm'
    #   'no windows below 900mm sill height'
    return await _exec_simple("add_design_rule", {"rule": rule})


@_tool(name="log_session", annotations=WR)
async def log_session(summary: str) -> dict:
    """Persist a session summary in .3dm memory for future sessions."""
    # Log a summary of the current AI session to the project memory (persists in .3dm).
    #
    # Call at the end of a work session with a brief description of what was done.
    # Logs persist in the .3dm file and provide context for future sessions.
    return await _exec_simple("log_session", {"summary": summary})


# =============================================================================
# INCREMENTAL SCENE SYNC TOOLS
# =============================================================================

@_tool(name="get_scene_diff", annotations=RO)
async def get_scene_diff(from_version: int) -> dict:
    """Read incremental changes since a tracker version instead of querying the full scene.

    Get current version from ping/get_tracker_version.
    Returns: added, deleted and modified object refs."""
    # Get what changed in the Rhino scene since a specific version number.
    #
    # Returns arrays of added, deleted, and modified object refs.
    # Use at the start of every session to catch up cheaply instead of
    # re-querying the full scene. Get current version from ping or get_tracker_version.
    #
    # WHEN TO USE: much faster than get_scene_summary on large models --
    # only returns what changed, not everything.
    return await _exec_simple("get_scene_diff", {"from_version": from_version})


@_tool(name="get_change_log", annotations=RO)
async def get_change_log(limit: int = 50, since_version: int = 0) -> dict:
    """Read chronological scene events for auditing instead of the net get_scene_diff.

    Returns: added/deleted/modified events, timestamps and versions (max 200)."""
    # Get the chronological log of recent scene change events.
    #
    # Returns change events (added/deleted/modified) with timestamps and version numbers.
    # Useful for understanding the sequence of recent edits or auditing a session.
    # Max limit: 200 events.
    return await _exec_simple("get_change_log", {
        "limit": limit, "since_version": since_version
    })


@_tool(name="get_tracker_version", annotations=RO)
async def get_tracker_version() -> dict:
    """Read the current tracker version for a later get_scene_diff(from_version=...)."""
    # Get the current change tracker version number.
    #
    # Workflow: store this version, do work or wait for user edits,
    # then call get_scene_diff(from_version=stored_version) to see what changed.
    return await _exec_simple("get_tracker_version", {})


# =============================================================================
# SEMANTIC SCENE INTELLIGENCE TOOLS
# =============================================================================

@_tool(name="analyze_architecture", annotations=RO)
async def analyze_architecture() -> dict:
    """Classify scene elements and detect floor levels/grid; use get_building_systems for grouped objects.

    Cached by scene_version.
    Returns: levels, system counts/IDs, grid spacing and unclassified ratio."""
    # Run a full semantic analysis of the Rhino scene.
    #
    # Classifies all geometry into architectural types: walls, slabs, columns,
    # cores, facade panels, openings, stairs, massing. Detects floor levels by
    # clustering Z-positions of flat geometry. Detects structural grid from
    # column centroid positions.
    #
    # Returns: level count, system breakdown (counts + IDs), detected grid spacing,
    # unclassified geometry ratio.
    #
    # Result is CACHED against scene_version -- calling twice costs almost nothing
    # if the scene has not changed. Force refresh by modifying the scene.
    return await _exec_simple("analyze_architecture", {})


@_tool(name="get_building_systems", annotations=RO)
async def get_building_systems(system: str = "all") -> dict:
    """Read objects grouped by architectural system after analyze_architecture.

    system: structure (columns/slabs/cores), envelope (walls/facades), openings, circulation (stairs/ramps), all.
    Returns: IDs, level index, layer and bbox dimensions in mm."""
    # Get objects grouped by architectural building system.
    #
    # system options:
    #   'structure'   -- columns, slabs, cores
    #   'envelope'    -- walls, facade panels
    #   'openings'    -- windows, doors
    #   'circulation' -- stairs, ramps
    #   'all'         -- everything (default)
    #
    # Each object includes: id, level index, layer, bounding box size [dx, dy, dz] in mm.
    # Call analyze_architecture first for an overview, then drill into systems.
    return await _exec_simple("get_building_systems", {"system": system})


@_tool(name="get_level_summary", annotations=RO)
async def get_level_summary(level: int = -1) -> dict:
    """Summarize detected floors; use analyze_architecture for building-wide systems.

    level: 0=ground, -1=all.
    Returns: elevation in mm, object count and counts by type."""
    # Get a summary of one or all detected floor levels in the model.
    #
    # level: floor index (0 = ground floor), or -1 for all levels (default).
    # Returns per level: elevation (mm), object count, count by architectural type.
    # Levels are auto-detected by clustering the Z-positions of flat geometry.
    params = {"level": level} if level >= 0 else {}
    return await _exec_simple("get_level_summary", params)


@_tool(name="detect_design_patterns", annotations=RO)
async def detect_design_patterns() -> dict:
    """Detect grid spacing, repeated bbox modules (3+ occurrences), level count and floor heights before extending a design."""
    # Detect repeating design patterns in the Rhino model.
    #
    # Finds:
    #   - Structural grid: dominant X/Y spacing from column centroid positions
    #   - Repeated modules: bounding-box sizes that appear 3+ times
    #   - Level count and detected floor heights
    #
    # Use before adding new elements to understand the existing design logic
    # (bay spacing, grid, typical element sizes) so you can match them.
    return await _exec_simple("detect_design_patterns", {})


@_tool(name="find_unassigned_geometry", annotations=RO)
async def find_unassigned_geometry(min_volume: float = 0.0) -> dict:
    """Find geometry outside classified systems for review.

    min_volume filters bbox volume in mm^3.
    Returns: objects, layers and bbox dimensions."""
    # Find geometry that couldn't be classified into any architectural system.
    #
    # min_volume: minimum bounding box volume in mm^3 to filter tiny objects (default: 0 = all).
    # Returns objects with layer and bounding box size [dx, dy, dz].
    #
    # Use to review orphaned geometry, decide what to do with it (tag it,
    # assign to a layer, delete it, or reclassify it).
    return await _exec_simple("find_unassigned_geometry", {"min_volume": min_volume})


# =============================================================================
# SMART BATCHING -- PREVIEW
# =============================================================================

@_tool(name="batch_preview", annotations=RO)
async def batch_preview(commands: list[dict]) -> dict:
    """Validate a planned batch without mutation before complex/destructive edits.

    Checks commands, backward $N references and capture/destruction warnings.
    Returns: per-step validity, estimated creates/deletes and warnings."""
    # Validate a batch plan without executing any commands (dry run, zero mutations).
    #
    # Checks each step:
    #   - Is it a known command?
    #   - Are $N reference paths ($1, $1.object_ids, $1.object_ids[0]) forward-reference-free?
    #   - Are there destructive commands that need extra care?
    #   - Which steps involve viewport captures (consider capture_at_end)?
    #
    # Returns per-step status (valid/invalid/warning), estimated creates/deletes,
    # and all warnings. Completely safe to call at any time -- does NOT modify Rhino.
    #
    # WHEN TO USE: before any complex or destructive batch, especially those with
    # many  chains or boolean operations.
    return await _exec_simple("batch_preview", {"commands": commands})


# =============================================================================
# v4.7.4: TIER 1 — ACCURACY & SPEED BOOSTERS
# =============================================================================

@_tool(name="set_state", annotations=WR)
async def set_state(key: str, value: Any = None) -> dict:
    """Store JSON-serializable scratchpad data across calls; use design memory for .3dm persistence."""
    # Store a value in the session scratchpad for later retrieval.
    #
    # Use this to cache derived geometry data across calls — face centers, grid
    # points, reference coordinates, computed values. Avoids re-deriving the same
    # data in every execute_script call.
    #
    # key: unique name (e.g. "iwan_face_centers", "plinth_corners")
    # value: any JSON-serializable data (number, string, array, object)
    #
    # Example flow:
    #     set_state(key="dome_center", value=[0, 0, 15000])
    #     ... later ...
    #     get_state(key="dome_center") → {"value": [0, 0, 15000]}
    return await _exec_simple("set_state", {"key": key, "value": value})


@_tool(name="get_state", annotations=RO)
async def get_state(key: str = "") -> dict:
    """Read scratchpad data by key; empty key lists all keys with types and previews."""
    # Retrieve a value from the session scratchpad.
    #
    # key: the key to retrieve. If empty/omitted, returns a listing of all stored keys
    #      with type info and value previews.
    params = {}
    if key:
        params["key"] = key
    return await _exec_simple("get_state", params)


@_tool(name="clear_state", annotations=WR)
async def clear_state(key: str = "") -> dict:
    """Remove scratchpad data by key; empty key deletes ALL stored state."""
    # Remove one or all keys from the session scratchpad.
    #
    # key: specific key to remove. If empty, clears ALL stored state.
    params = {}
    if key:
        params["key"] = key
    return await _exec_simple("clear_state", params)


class SetPbrMaterialInput(BaseModel):
    model_config = ConfigDict(extra="forbid", populate_by_name=True)
    # layer: Layer to assign the material to (created if missing)
    layer: str = Field(description='Created if missing.')
    # base_color: RGB array [r,g,b] (0-255) or hex string '#rrggbb'. Default: light gray
    base_color: Any = Field(default=None, description='RGB 0-255/#rrggbb; null=light gray.')
    # roughness: Surface roughness 0.0 (mirror) to 1.0 (matte)
    roughness: float = Field(default=0.5, description='0=mirror, 1=matte.')
    # metallic: Metalness 0.0 (dielectric) to 1.0 (metal)
    metallic: float = Field(default=0.0, description='0=dielectric, 1=metal.')
    # opacity: Opacity 0.0 (transparent) to 1.0 (opaque)
    opacity: float = Field(default=1.0, description='0=transparent, 1=opaque.')
    # name: Material name. Default: PBR_{layer}
    name: str = Field(default="", description='Empty=PBR_{layer}.')
    # texture_maps: Optional texture map file paths. Keys: albedo, roughness, normal, metallic, ao, displacement. Values: absolute file paths to image files.
    texture_maps: dict | None = Field(default=None, description='albedo/roughness/normal/metallic/ao/displacement: absolute image paths.')
    # uv_repeat: UV repeat factor for texture tiling. Use compute_uv_repeat() result for physically accurate sizing.
    uv_repeat: float = Field(default=1.0, description='Texture repeats; compute_uv_repeat: physical sizing.')


@_tool(name="set_pbr_material", annotations=WR)
async def set_pbr_material(params: SetPbrMaterialInput) -> dict:
    """Assign layer PBR/textures; download_material: AmbientCG assets."""
    # Create a PBR material and assign it to a layer in one call.
    #
    # Supports both solid colors AND texture maps (albedo, normal, roughness, metallic, ao, displacement).
    # For texture-based materials, pass texture_maps={"albedo": "/path/to/color.jpg", "normal": "/path/to/normal.jpg", ...}
    # along with uv_repeat for physically accurate tiling.
    #
    # Replaces the ~12-line boilerplate of CreateBasicMaterial → SimulatedMaterial
    # → ToPhysicallyBased → set properties → Add → assign. One call does it all.
    #
    # Common presets:
    #     White marble:   base_color=[240,235,230], roughness=0.3, metallic=0.0
    #     Sandstone:      base_color=[194,178,128], roughness=0.8, metallic=0.0
    #     Polished metal: base_color=[180,180,190], roughness=0.1, metallic=0.9
    #     Glass:          base_color=[200,220,255], roughness=0.05, metallic=0.0, opacity=0.3
    #     Concrete:       base_color=[170,170,170], roughness=0.9, metallic=0.0
    #     Dark wood:      base_color=[101,67,33],   roughness=0.6, metallic=0.0
    #     Red brick:      base_color=[178,34,34],   roughness=0.85, metallic=0.0
    #     Gold leaf:      base_color=[255,215,0],   roughness=0.2, metallic=1.0
    return await _exec_simple("set_pbr_material", params.model_dump(exclude_none=True))


class RevolveProfileInput(BaseModel):
    model_config = ConfigDict(extra="forbid", populate_by_name=True)
    # points: Profile points as [[x,y,z], ...]. Min 2 points. The profile is revolved around the axis.
    points: list[list[float]] = Field(description='At least two [x,y,z] profile points.')
    # axis_start: Axis start point [x,y,z]
    axis_start: list[float] = Field()
    # axis_end: Axis end point [x,y,z]
    axis_end: list[float] = Field(description='[x,y,z], distinct from axis_start.')
    # angle_degrees: Sweep angle in degrees (360 = full revolution)
    angle_degrees: float = Field(default=360.0, description='Sweep angle; 360 is full revolution.')
    # cap: Cap the ends to create a closed solid
    cap: bool = Field(default=True)
    # layer: Target layer (created if missing)
    layer: str = Field(default="", description='Created if missing.')
    # curve_degree: Profile curve degree: 1=polyline, 3=smooth cubic
    curve_degree: int = Field(default=3, description='1=polyline, 3=smooth cubic.')


@_tool(name="revolve_profile", annotations=WR)
async def revolve_profile(params: RevolveProfileInput) -> dict:
    """Revolve profile points around an axis for domes or other turned solids.

    Points must lie in the plane containing the axis. Coordinates use model units."""
    # Revolve a 2D profile around an axis to create a solid of revolution.
    #
    # Covers domes, minarets, columns, finials, vases, balusters, chhatri caps,
    # and any lathe-turned architectural element.
    #
    # The profile points define the cross-section. The axis defines what the
    # profile rotates around. Points should be in the plane containing the axis.
    #
    # Example — onion dome:
    #     revolve_profile(
    #         points=[[0,0,0], [3000,0,2000], [2000,0,6000], [500,0,8000], [0,0,8500]],
    #         axis_start=[0,0,0], axis_end=[0,0,8500],
    #         layer="Dome")
    problems = V.vector(params.axis_start, "axis_start") + V.vector(params.axis_end, "axis_end")
    if params.axis_start == params.axis_end:
        problems.append(V.problem("axis_end", "zero-length axis", "Supply distinct axis_start and axis_end."))
    if len(params.points) < 2:
        problems.append(V.problem("points", "too few profile points", "Supply at least two profile points."))
    for i, point in enumerate(params.points):
        problems += V.vector(point, f"points[{i}]")
    problems += V.positive(params.model_dump(), ("angle_degrees", "curve_degree"))
    if params.angle_degrees > 360:
        problems.append(V.problem("angle_degrees", "exceeds full revolution", "Use an angle in (0, 360]."))
    if problems:
        return V.invalid_arguments(problems)
    return await _exec_simple("revolve_profile", params.model_dump(exclude_none=True))


class LayerEntry(BaseModel):
    # path: Layer path using :: separator (e.g. 'Building::Walls::Exterior')
    path: str = Field(description='Parent::Child layer path.')
    # color: RGB color [r,g,b] for the leaf layer
    color: Optional[list[int]] = Field(default=None, description='Leaf RGB [0-255].')
    # visible: Layer visibility
    visible: Optional[bool] = Field(default=None)
    # material: PBR material dict: {base_color, roughness, metallic, opacity}
    material: Optional[dict] = Field(default=None, description='{base_color,roughness,metallic,opacity}.')


@_tool(name="create_layer_tree", annotations=WR)
async def create_layer_tree(layers: list[dict]) -> dict:
    """Create/reuse layer hierarchy; create_layer handles one layer.

    Entries: {path:Parent::Child,color?:RGB,visible?,material?:{base_color,roughness,metallic,opacity}}. Creates intermediate layers."""
    # Create an entire layer hierarchy in one call.
    #
    # Each entry specifies a full path (Parent::Child::Grandchild), optional color,
    # visibility, and PBR material. Intermediate layers are created automatically.
    # Existing layers are reused (not duplicated).
    #
    # Example — typical building setup:
    #     create_layer_tree(layers=[
    #         {"path": "Site::Ground",      "color": [80,140,80]},
    #         {"path": "Building::Walls",   "color": [180,60,60],  "material": {"base_color": [240,235,230], "roughness": 0.3}},
    #         {"path": "Building::Slabs",   "color": [100,100,180]},
    #         {"path": "Building::Columns", "color": [60,150,60]},
    #         {"path": "Building::Roof",    "color": [140,80,140]},
    #         {"path": "Landscape::Trees",  "color": [40,120,40]},
    #     ])
    #
    # Replaces 30+ individual create_layer calls at project startup.
    problems = []
    if not layers:
        problems.append(V.problem("layers", "empty hierarchy", "Supply at least one layer entry."))
    for i, entry in enumerate(layers):
        path = entry.get("path")
        if not isinstance(path, str) or any(not part.strip() for part in path.split("::")):
            problems.append(V.problem(f"layers[{i}].path", "empty layer path/component", "Supply a nonempty Parent::Child path."))
        problems += V.color(entry.get("color"), f"layers[{i}].color")
    if problems:
        return V.invalid_arguments(problems)
    return await _exec_simple("create_layer_tree", {"layers": layers})


@_tool(name="thumbnail", annotations=RO)
async def thumbnail(
    width: int = 480,
    height: int = 360,
    quality: int = 75,
    wireframe: bool = False,
    as_json: bool = False,
) -> Any:
    """Capture a small shaded JPEG for quick QA; use capture_viewport for framing controls.

    wireframe=true trades detail for speed; as_json returns image_base64, camera info and visible count instead of image content."""
    # Capture a viewport thumbnail for design QA. Returns base64 JPEG.
    #
    # Default mode is Shaded (wireframe=False) at 480x360 for readable design checks.
    # Set wireframe=True for fastest capture (<1s) at the cost of visual detail.
    # Set as_json=True to get the JSON/base64 payload instead of MCP image content.
    #
    # Returns image_base64, camera info, and visible object count.
    # Call this after major modeling steps to verify geometry, materials, and layout.
    result = await _exec_simple("thumbnail", {
        "width": width, "height": height,
        "quality": quality, "wireframe": wireframe,
    })
    return result if as_json else _as_mcp_image(result, key="image_base64", default_format="jpeg")


@_tool(name="thumbnail_json", annotations=RO)
async def thumbnail_json(
    width: int = 480,
    height: int = 360,
    quality: int = 75,
    wireframe: bool = False,
) -> dict:
    """Capture a viewport thumbnail and return JSON/base64 metadata."""
    return await _exec_simple("thumbnail", {
        "width": width, "height": height,
        "quality": quality, "wireframe": wireframe,
    })


# =============================================================================
# v4.7.4: TIER 2 — WORKFLOW FEATURES
# =============================================================================

@_tool(name="export_objects", annotations=WI)
async def export_objects(
    format: str = "stl",
    path: str = "",
    object_ids: Optional[list[str]] = None,
) -> dict:
    """Export stl/obj/step/iges/3dm geometry.

    Empty path uses temp directory; empty object_ids exports all visible geometry."""
    params = {"format": format}
    if path:
        params["path"] = path
    if object_ids:
        params["object_ids"] = object_ids
    return await _exec_simple("export_objects", params)


@_tool(name="save_checkpoint", annotations=WR)
async def save_checkpoint(name: str) -> dict:
    """Save a named model checkpoint before risky edits; restore_checkpoint replaces the current model with it."""
    # Save the current model state as a named checkpoint.
    #
    # Use before risky operations (complex booleans, major redesigns) so you
    # can restore_checkpoint if things go wrong. Much faster than manual undo
    # through dozens of steps.
    #
    # name: descriptive name like "before_roof", "clean_massing", "final_columns"
    return await _exec_simple("save_checkpoint", {"name": name})


@_tool(name="restore_checkpoint", annotations=WR)
async def restore_checkpoint(
    name: str,
    confirm: bool = False,
    ctx: Context = None,
    gate: Annotated[ElicitationResult[_Confirmation], Resolve(_restore_gate)] = None,
) -> dict:
    """Restore a saved checkpoint, discarding ALL current geometry/work since that checkpoint.

    Save a new checkpoint first to preserve current work. User agreement is required; elicitation asks directly and confirm=true cannot bypass it. Otherwise needs_confirmation returns current object count: re-call with confirm=true only if the user requested this restore. cancelled means declined: do not retry; ask in chat."""
    # Restore the model to a previously saved checkpoint.
    #
    # WARNING: This replaces all current geometry with the checkpoint state.
    # Save a new checkpoint first if you want to preserve current work.
    # The user must agree first. If the client can ask them, it does; status
    # 'cancelled' means they said no - do not retry, ask them in chat. If it cannot,
    # the first call returns 'needs_confirmation' with the current object count:
    # re-call with confirm=true only if the user asked for this restore.
    #
    # name: checkpoint name (from save_checkpoint)
    # confirm: set true only after needs_confirmation, and only if the user wants it
    may_run, verdict, response = _decide(gate)
    if not may_run:
        if response is not None:
            return response
        return _not_confirmed(verdict or "cancelled", f"restoring checkpoint '{name}'")
    result = await _exec_simple("restore_checkpoint", {"name": name})
    if verdict in ("accepted", "model_confirmed"):
        result["confirmation"] = verdict
    return result


@_tool(name="list_checkpoints", annotations=RO)
async def list_checkpoints() -> dict:
    """List all saved design checkpoints with size and timestamp."""
    return await _exec_simple("list_checkpoints", {})


# =============================================================================
# ENTRY POINT


# =============================================================================
# v4.8: PROTOCOL 5 TOOLS - cancellation, checkpoint hygiene, crash recovery
# =============================================================================

class OperationIdInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    # request_id: The request_id reported in a timeout message.
    request_id: str = Field(..., description='From timeout response.')


_SELFTEST_SCRIPT = """
rab = rab.use('rab')
rab.delete(rab.ids_on('_selftest'))
rab.layer('_selftest::Piers')
rab.layer('_selftest::Walls')
for i in range(8):
    rab.box((i * 3000, 0, 0), 800, 800, 4000, layer_path='_selftest::Piers')
pl = rab.plane_from_wall((0, 6000, 0), (0, 18000, 0))
rab.wall_profile(pl, [(0, 0), (12000, 0), (12000, 5000), (0, 5000)],
                 [[(3000, 1000), (5000, 1000), (5000, 3500), (3000, 3500)]],
                 thickness=400, layer_path='_selftest::Walls')
rab.wall_profile(rab.plane_from_wall((0, 0, 0), (12000, 0, 0)),
                 [(0, 0), (12000, 0), (12000, 5000), (0, 5000)],
                 [[(3000, 1000), (5000, 1000), (5000, 3500), (3000, 3500)]],
                 thickness=400, layer_path='_selftest::Walls')
print('selftest built %d objects' % len(rab.ids_on('_selftest')))
"""


class SelfTestInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    cleanup: bool = Field(True, description="Delete the _selftest layer afterwards.")


@_tool(name="run_selftest", annotations=WR)
async def run_selftest(params: Optional[SelfTestInput] = None) -> dict:
    """Check stack: build ~10 objects, assert geometry/dimensions, capture; ping checks connection.

    Uses _selftest layers; cleanup deletes them. Returns: stage health/timing, total time."""
    # End-to-end health check: build ~10 objects, assert them, capture, and time it.
    #
    # Far more informative than ping - it proves scripting, the rab helpers (including
    # the YZ-plane opening path), selectors, assertions and capture all actually work
    # together, and reports how long each stage took on THIS machine and model. Run it
    # after an install or when something feels wrong.
    params = params or SelfTestInput()
    stages: list[dict[str, Any]] = []
    overall_ok = True
    connection_failure = {}

    async def stage(name: str, coro) -> dict:
        nonlocal overall_ok, connection_failure
        t = time.perf_counter()
        try:
            res = await coro
            ok = str(res.get("status", "ok")) == "ok" if isinstance(res, dict) else True
        except RhinoConnectionError as e:
            res, ok = _connection_error(e), False
        except Exception as e:  # noqa: BLE001 - report, never raise
            res, ok = {"status": "error", "message": str(e)}, False
        if not ok:
            overall_ok = False
            if res.get("error_code") == "RHINO_NOT_CONNECTED" and not connection_failure:
                connection_failure = res
        entry = {"stage": name, "ok": ok, "ms": round((time.perf_counter() - t) * 1000, 1)}
        if not ok:
            entry["detail"] = str(res.get("message") or res.get("error_code") or res)[:300]
        stages.append(entry)
        return res if isinstance(res, dict) else {}

    health = await stage("ping", _exec_simple("ping", {}))
    build = await stage("build (script + rab)", _exec_simple(
        "execute_script", {"code": _RAB_BOOTSTRAP + _SELFTEST_SCRIPT, "checkpoint": "off"}))
    await stage("selector + assertions", _exec_simple("assert_geometry", {"assertions": [
        {"kind": "count", "selector": "by_layer:_selftest", "expect": 10},
        {"kind": "count", "selector": "by_layer:_selftest::Piers", "expect": 8},
        {"kind": "watertight", "selector": "by_layer:_selftest::Walls"},
    ]}))
    await stage("dimensions", _exec_simple("assert_dimensions", {"targets": [
        {"label": "pier height", "selector": "by_layer:_selftest::Piers",
         "measure": "height", "target": 4000, "tol": 10},
    ]}))
    await stage("capture", _exec_simple("capture_viewport", {
        "fit": "by_layer:_selftest", "width": 640, "height": 400,
        "restore_state": True, "max_bytes": 40000}))
    if params.cleanup:
        await stage("cleanup", _exec_simple(
            "delete_objects", {"object_ids": ["by_layer:_selftest"]}))

    return {
        **connection_failure,
        "status": "ok" if overall_ok else "error",
        "healthy": overall_ok,
        "stages": stages,
        "total_ms": round(sum(s["ms"] for s in stages), 1),
        "rhino_version": health.get("rhino_version"),
        "unit_system": health.get("unit_system"),
        "objects_created": build.get("objects_created"),
        "note": "Each stage exercises a different layer of the stack: transport, IronPython "
                "+ rab (including the YZ-plane opening path), selectors, assertions, capture. "
                "A slow stage here is a slow stage in real work.",
    }


@_tool(name="get_operation_result", annotations=RO)
async def get_operation_result(params: OperationIdInput) -> dict:
    """Retrieve a timed-out call; do not repeat its mutation.

    state: completed includes output/IDs; running means poll; unknown means never arrived or cache expired."""
    # Fetch the result of a call that timed out client-side but kept running in Rhino.
    #
    # A long script does NOT stop when the client gives up waiting - it finishes, and its
    # output and created ids land in the plugin's replay cache. This retrieves them, so a
    # timeout stops being "did that run or not?".
    #
    # state='completed' returns the original result, 'running' means poll again, 'unknown'
    # means it never arrived or has aged out of the cache.
    return await _exec_simple("get_operation_result", params.model_dump())


@_tool(name="list_operations", annotations=RO)
async def list_operations(params: Optional[Empty] = None) -> dict:
    """List operations still executing in Rhino (request_ids). Useful after a timeout."""
    return await _exec_simple("list_operations", {})


@_tool(name="cancel_operation", annotations=WI)
async def cancel_operation() -> dict:
    """Cancel the most recent mutating operation at its next checkpoint.

    Batches stop at op boundaries (atomic rolls back); floor/facade generators may return partial results flagged cancelled."""
    # Cancel the most recent long-running mutating operation in Rhino.
    #
    # Works while the operation is still executing (protocol 5 multiplexing lets
    # this tool run concurrently). The plugin stops at its next checkpoint -
    # batches stop at the next op boundary (atomic batches roll back), and
    # facade/floor generators return partial results flagged cancelled: true.
    try:
        conn = await get_connection()
        rid = conn.last_mutating_request_id
        if not rid:
            return {"status": "error", "message": "No mutating operation has been issued on this connection yet."}
        result = await conn.cancel(rid)
    except RhinoConnectionError as e:
        return _connection_error(e)
    result.setdefault("status", "ok")
    result["request_id"] = rid
    return result


@_tool(name="delete_checkpoint", annotations=DE)
async def delete_checkpoint(name: str) -> dict:
    """Delete a checkpoint registry entry AND its .3dm file.

    Named checkpoints persist until deleted; automatic ones retain only the 10 newest."""
    # Delete a saved design checkpoint (registry entry + .3dm file).
    #
    # Checkpoints persist across Rhino sessions (registry.json sidecar); auto-
    # checkpoints are capped at the 10 newest, but named ones live until deleted.
    return await _exec_simple("delete_checkpoint", {"name": name})


@_tool(name="get_recovery_log", annotations=RO)
async def get_recovery_log(limit: int = 50) -> dict:
    """Read the mutating-command journal after a crash to compare unfinished work with query_scene before reissuing it.

    Falls back to the latest session log.
    Returns: begin/end entries and status."""
    # Read the write-ahead log of mutating commands (crash recovery).
    #
    # Every mutating command is journaled BEFORE execution ('begin') and after
    # ('end' + status). After a Rhino crash or unexpected restart, read the tail
    # to see exactly what was in flight, then diff against query_scene to decide
    # what to re-issue. Falls back to the most recent session log if Rhino was
    # restarted since the last write.
    return await _exec_simple("get_recovery_log", {"limit": limit})


# =============================================================================
# TOOL PROFILES (RHINO_TOOLS=lean|standard|full)
# =============================================================================
# The plugin's full command vocabulary stays callable through `batch` regardless
# of profile - profiles only control which tools are ADVERTISED to the MCP
# client, which is what costs context and dilutes tool selection.
#
#   lean     22 tools - small/local models (Ollama), minimal context
#   standard 71 tools - daily-driver surface for Claude/GPT class models (default)
#   full     everything, including *_json twins and McNeel-compat aliases

_LEAN_TOOLS: frozenset[str] = frozenset({
    "ping", "get_context", "query_scene", "create_object", "transform_objects", "modify_object",
    "delete_objects", "batch", "execute_script", "capture_viewport", "set_view",
    "set_display_mode", "set_camera", "undo", "create_layer",
    "batch_layer_visibility", "select_objects", "measure_object", "report_areas",
    "save_checkpoint", "restore_checkpoint", "get_log",
})

_STANDARD_TOOLS: frozenset[str] = _LEAN_TOOLS | frozenset({
    # Architect intelligence
    "derive_floors_from_mass", "place_openings_on_facade", "create_layer_tree",
    # Semantic analysis & QA
    "analyze_architecture", "get_level_summary", "select_by_semantic",
    "detect_clashes", "validate_objects",
    # Intent validation + reusable code substrate (v4.10.1)
    "assert_geometry", "assert_dimensions", "find_unsupported", "section_preview",
    "get_operation_result", "list_operations", "run_selftest",
    "write_module", "list_modules", "read_module",
    # Vision loop
    "capture_review_set", "compare_before_after",
    # Geometry
    "boolean_operation", "extrude_curve", "loft_surface", "revolve_profile",
    # Sections & plans
    "create_section", "cut_section", "create_plan",
    "list_sections",
    # Materials
    "set_pbr_material", "list_materials", "search_materials", "download_material",
    # Import & tracing
    "import_dwg", "trace_pdf", "get_pdf_info",
    # Design memory
    "set_design_brief", "get_design_brief", "add_design_rule", "search_memory",
    # Scene sync & state
    "get_scene_diff", "set_state", "get_state",
    # Safety & ops
    "batch_preview", "list_checkpoints", "cancel_operation", "export_objects",
    # Escape hatches
    "execute_python3", "run_command", "get_rhino_commands",
})

# Standard omissions and their covering surface (all remain plugin batch commands):
# create_core -> create_object(type='core')
# setup_arch_layers -> create_layer_tree
# capture_inspection_view -> capture_viewport(view={...})
# thumbnail -> capture_viewport(width=480, height=360, quality=75, format='jpeg')
# capture_elevations -> capture_review_set(views=[...])
# create_all_plans -> create_plan per detected level, optionally in batch


def _inline_schema_refs(schema: Any, defs: dict[str, Any] | None = None, _depth: int = 0) -> Any:
    """Resolve $ref/$defs in a JSON schema so it is readable without dereferencing.

    Tools that take a single pydantic model advertise
        {"properties": {"params": {"$ref": "#/$defs/ScriptInput"}}, "$defs": {...}}
    The full field list IS present, but only inside $defs. Clients that do not
    resolve $ref render this as `{"params": {}}`, so an agent has to GUESS every
    parameter name and only finds out it was wrong from a validation error.
    That was the single biggest time cost reported from real sessions.

    Inlining keeps the calling convention identical - it only makes the existing
    schema self-describing.
    """
    if _depth > 12:  # cycle guard; our models nest at most 2-3 deep
        return schema
    if isinstance(schema, list):
        return [_inline_schema_refs(v, defs, _depth + 1) for v in schema]
    if not isinstance(schema, dict):
        return schema

    if defs is None:
        defs = schema.get("$defs") or {}

    ref = schema.get("$ref")
    if isinstance(ref, str) and ref.startswith("#/$defs/"):
        target = defs.get(ref.split("/")[-1])
        if isinstance(target, dict):
            resolved = _inline_schema_refs(target, defs, _depth + 1)
            # Preserve any sibling keys (e.g. a description on the property).
            merged = {k: v for k, v in schema.items() if k != "$ref"}
            return {**resolved, **merged} if merged else resolved

    out = {}
    for key, value in schema.items():
        if key == "$defs":
            continue
        out[key] = _inline_schema_refs(value, defs, _depth + 1)
    return out


def _compact_input_schema(schema: Any) -> Any:
    """Compact schema annotations/null unions without touching defaults or names."""
    if not isinstance(schema, dict):
        return schema
    out = {key: value for key, value in schema.items() if key != "title"}
    for key in ("properties", "$defs", "patternProperties"):
        if isinstance(out.get(key), dict):
            out[key] = {name: _compact_input_schema(value) for name, value in out[key].items()}
    for key in ("items", "additionalProperties", "not", "contains"):
        if isinstance(out.get(key), dict):
            out[key] = _compact_input_schema(out[key])
    for key in ("anyOf", "allOf", "oneOf", "prefixItems"):
        if isinstance(out.get(key), list):
            out[key] = [_compact_input_schema(value) for value in out[key]]
    # Nullable types otherwise repeat {"type": "null"} for hundreds of fields.
    # These keywords constrain only their applicable type and ignore null. Do not
    # fold enums/consts or arbitrary combinators, which could still reject null.
    union = out.get("anyOf", [])
    nullable_keywords = {
        "type", "items", "properties", "required", "additionalProperties",
        "minimum", "maximum", "exclusiveMinimum", "exclusiveMaximum", "multipleOf",
        "minLength", "maxLength", "pattern", "format", "minItems", "maxItems",
        "uniqueItems", "minProperties", "maxProperties", "description",
    }
    if (len(union) == 2 and union[1] == {"type": "null"}
            and isinstance(union[0].get("type"), str)
            and set(union[0]) <= nullable_keywords):
        out = {**out, **union[0], "type": [union[0]["type"], "null"]}
        del out["anyOf"]
    return out


def _flatten_tool_schemas() -> int:
    """Rewrite every registered tool's advertised schema to be self-describing."""
    try:
        tools = mcp._tool_manager._tools
    except AttributeError:
        logger.warning("MCPServer tool registry not found - schemas left as-is.")
        return 0
    changed = 0
    for tool in tools.values():
        schema = getattr(tool, "parameters", None)
        if not isinstance(schema, dict):
            continue
        try:
            tool.parameters = _compact_input_schema(_inline_schema_refs(schema))
            changed += tool.parameters != schema
        except Exception as e:  # never let schema polish break startup
            logger.warning("Could not inline schema for %s: %s", tool.name, e)
    if changed:
        logger.info("Compacted schemas for %d tools (properties remain inlined).", changed)
    return changed


def _exposed_tool_count() -> int:
    try:
        return len(mcp._tool_manager._tools)
    except AttributeError:  # MCPServer internals moved - fall back to "unknown"
        return -1


def _apply_tool_profile() -> str:
    """Prune the MCPServer tool registry down to the selected profile.

    Anything pruned here is still executable through `batch` (the plugin dispatch
    table is unaffected) and is documented in the rhino://capabilities resource.
    """
    profile = os.environ.get("RHINO_TOOLS", "standard").strip().lower()
    if profile not in ("lean", "standard", "full"):
        logger.warning("Unknown RHINO_TOOLS=%r - using 'standard'. Valid: lean|standard|full.", profile)
        profile = "standard"
    if profile == "full":
        logger.info("Tool profile 'full': all %d tools exposed.", _exposed_tool_count())
        return profile
    allowed = _LEAN_TOOLS if profile == "lean" else _STANDARD_TOOLS
    try:
        tools = mcp._tool_manager._tools
    except AttributeError:
        logger.warning("MCPServer tool registry not found - exposing all tools (profile ignored).")
        return "full"
    unknown = allowed - set(tools)
    if unknown:  # typo guard: profile names must match registered tools
        logger.warning("Profile lists unregistered tool names (ignored): %s", sorted(unknown))
    pruned = [name for name in list(tools) if name not in allowed]
    for name in pruned:
        del tools[name]
    logger.info(
        "Tool profile '%s': %d tools exposed, %d pruned (still callable via batch; set RHINO_TOOLS=full to restore).",
        profile, len(tools), len(pruned),
    )
    return profile


_TOOL_PROFILE = _apply_tool_profile()
_SCHEMAS_INLINED = _flatten_tool_schemas()


# =============================================================================
# ENTRY POINT
# =============================================================================

def main():
    """Entry point for the rhino-architect MCP server."""
    mcp.run()


if __name__ == "__main__":
    main()
