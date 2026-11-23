"""One result boundary for all registered tools; content blocks are opaque."""
from contextvars import ContextVar
from functools import wraps
import inspect

from mcp.server.mcpserver.tools.base import Tool
from pydantic import BaseModel

from rhino_architect.errors import ERROR_CODES

_adjustments: ContextVar[list | None] = ContextVar("adjustments", default=None)
_caller: ContextVar[dict | None] = ContextVar("caller", default=None)


class ResultTool(Tool):
    async def run(self, arguments, context, convert_result=False):
        # Keep the raw field presence before SDK/Pydantic defaults are injected.
        token = _caller.set(arguments.get("params", arguments))
        try:
            return await super().run(arguments, context, convert_result)
        finally:
            _caller.reset(token)


def _explicit(value):
    if isinstance(value, BaseModel):
        return value.model_dump(exclude_unset=True)
    if isinstance(value, dict):
        return {k: _explicit(v) for k, v in value.items()}
    return value


def _was_supplied(caller, param, requested):
    if not isinstance(caller, dict):
        return False
    # Plugin helpers can receive nested params/material/layer entries.
    if param in caller:
        return True
    return any(_was_supplied(item, param, requested)
               for value in caller.values()
               for item in (value if isinstance(value, list) else [value]))


def record_adjustment(param, requested, used, reason):
    if isinstance(requested, str) and isinstance(used, str) and requested.strip().casefold() == used.strip().casefold():
        return used
    if requested != used and (items := _adjustments.get()) is not None:
        item = dict(param=param, requested=requested, used=used, reason=reason)
        if item not in items:
            items.append(item)
    return used


def current_adjustments():
    """For tools assembling opaque image-content lists with metadata of their own."""
    return list(_adjustments.get() or [])


def normalize_result(result, *, warnings=(), adjusted=()):
    if not isinstance(result, dict):
        return result
    result = dict(result)
    # Normalize children first so the parent can point to their concrete fixes.
    if isinstance(result.get("results"), list):
        result["results"] = [normalize_result(item) for item in result["results"]]
        failures = [(i, item) for i, item in enumerate(result["results"])
                    if isinstance(item, dict) and item.get("status") == "error"]
        if failures and ("atomic" in result or "failed_index" in result
                         or str(result.get("error_code", "")).startswith("BATCH_")):
            index, child = failures[0]
            index = child.get("index", index)
            result["status"] = "error"
            result["failed_index"] = index
            rolled_back = result.get("rolled_back") or result.get("rollback_error")
            result["error_code"] = "BATCH_ROLLED_BACK" if rolled_back else "BATCH_FAILED"
            result.setdefault("message", f"Batch failed at results[{index}].")
            child_error = child["error"]
            error = dict(result["error"]) if isinstance(result.get("error"), dict) else {}
            error["fix"] = (f"Inspect results[{index}] ({child_error['code']}): {child_error['fix']}"
                            + (" Check the scene: rollback failed." if result.get("rollback_error") else ""))
            result["error"] = error
    if not result.get("status"):
        failed = result.get("error_code") or result.get("error") or result.get("success") is False or result.get("ok") is False
        result["status"] = "error" if failed else "ok"
    for key, extra in (("warnings", warnings), ("adjusted", adjusted)):
        items = []
        original = result.get(key) or []
        if isinstance(original, str):
            original = [original]
        for item in [*original, *extra]:
            if key == "warnings":
                item = str(item)
            if item not in items:
                items.append(item)
        if items:
            result[key] = items
        else:
            result.pop(key, None)
    if result["status"] == "error":
        code = result.get("error_code") or "COMMAND_FAILED"
        result["error_code"] = code
        existing = result.get("error")
        error = dict(existing) if isinstance(existing, dict) else {}
        message = result.setdefault("message", error.get("message") or (existing if isinstance(existing, str) else "Command failed."))
        diagnostics = result.get("diagnostics")
        if not isinstance(diagnostics, dict):
            diagnostics = {}
        fix = (error.get("fix") or result.get("fix") or diagnostics.get("suggestion") or result.get("retry_hint")
               or ERROR_CODES.get(code, ERROR_CODES["COMMAND_FAILED"])["fix"])
        error.update(code=code, message=message, fix=fix)
        result["error"] = error
    return result


def result_tool(mcp, *, result_adapter=None, **options):
    """Register metadata from the original signature, then wrap the SDK v2 Tool.fn.

    Resolvers and Context injection remain SDK-owned. All dict results, including
    local refusals and tools that never contact Rhino, cross this boundary.
    """
    def register(fn):
        @wraps(fn)
        async def wrapped(*args, **kwargs):
            items = []
            token = _adjustments.set(items)
            try:
                caller = _caller.get()
                if caller is None:
                    bound = inspect.signature(fn).bind(*args, **kwargs)
                    caller = _explicit(bound.arguments)
                    caller = caller.get("params", caller)
                result = await fn(*args, **kwargs)
                if isinstance(result, dict) and result.get("adjusted"):
                    result = dict(result)
                    result["adjusted"] = [a for a in result["adjusted"]
                                          if _was_supplied(caller, a["param"], a["requested"])]
                result = normalize_result(result, adjusted=items)
                return result_adapter(result) if result_adapter else result
            finally:
                _adjustments.reset(token)
        mcp.add_tool(fn, **options)
        name = options.get("name", fn.__name__)
        tool = mcp._tool_manager._tools[name]
        tool = ResultTool(**{key: getattr(tool, key) for key in Tool.model_fields})
        tool.fn = wrapped
        mcp._tool_manager._tools[name] = tool
        return wrapped
    return register
