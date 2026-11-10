# Tests for confirming destructive operations - in BOTH protocol eras.
#
# These drive the server through the SDK's real in-memory Client, so capability
# negotiation and the confirmation round trip are the genuine protocol:
#   - "legacy"     -> the 2025-11-25 `initialize` handshake; elicitation is a
#                     server->client elicitation/create request over the back-channel.
#   - "2026-07-28" -> stateless, no initialize; elicitation is a Multi Round-Trip
#                     Request (the call returns InputRequiredResult, the client asks its
#                     user, then retries with input_responses).
# Only Rhino is faked (_exec_simple), so no Rhino is needed.
#
# The user's own client does NOT support elicitation, so the "client cannot elicit"
# tests are the ones that protect the real user; the elicit tests protect everyone else.

from __future__ import annotations

import json

import mcp_types as t
import pytest
from mcp.client import Client

import rhino_architect.server as S

ERAS = ["legacy", "2026-07-28"]


@pytest.fixture(params=ERAS)
def era(request):
    return request.param


class FakeRhino:
    """Stands in for the plugin: counts objects per selector, records real deletes."""

    def __init__(self, count: int, layers=("Walls",), total: int = 137):
        self.count = count
        self.layers = layers
        self.total = total
        self.calls: list[tuple[str, dict]] = []

    async def __call__(self, command: str, params: dict, ctx=None) -> dict:
        self.calls.append((command, dict(params)))
        if command == "delete_objects" and params.get("dry_run"):
            would = [{"id": str(i), "layer": self.layers[i % len(self.layers)]}
                     for i in range(self.count)]
            return {"status": "ok", "dry_run": True, "count": self.count, "would_delete": would}
        if command == "delete_objects":
            return {"status": "ok", "deleted_count": self.count}
        if command == "query_scene":
            return {"status": "ok", "total_objects": self.total}
        if command == "restore_checkpoint":
            return {"status": "ok", "restored": params["name"]}
        return {"status": "ok"}

    def really_deleted(self) -> bool:
        return any(c == "delete_objects" and not p.get("dry_run") for c, p in self.calls)

    def really_restored(self) -> bool:
        return any(c == "restore_checkpoint" for c, _ in self.calls)


def responder(action: str, confirm: bool | None = True, prompts: list | None = None):
    async def cb(_context, params: t.ElicitRequestParams):
        if prompts is not None:
            prompts.append(params.message)
        if action == "accept":
            return t.ElicitResult(action="accept", content={"confirm": confirm})
        return t.ElicitResult(action=action)
    return cb


def payload(res: t.CallToolResult) -> dict:
    if res.structured_content:
        sc = res.structured_content
        return sc.get("result", sc) if isinstance(sc, dict) else sc
    return json.loads(res.content[0].text)


async def call(tool: str, args: dict, era: str, callback=None) -> dict:
    kw = {"elicitation_callback": callback} if callback else {}
    async with Client(S.mcp, mode=era, **kw) as client:
        return payload(await client.call_tool(tool, args))


@pytest.fixture
def rhino(monkeypatch):
    def install(count, **kw):
        fake = FakeRhino(count, **kw)
        monkeypatch.setattr(S, "_exec_simple", fake)
        monkeypatch.setattr(S, "_CONFIRM_DELETE_OVER", 25)
        return fake
    return install


async def test_the_two_eras_really_are_different_protocols():
    """Guard the guard: if 'legacy' or the modern pin ever stop meaning what these tests
    assume, every dual-era assertion below would silently test one era twice."""
    seen = {}
    for era in ERAS:
        async with Client(S.mcp, mode=era) as c:
            seen[era] = c.protocol_version
    assert seen["legacy"] < "2026-07-28"
    assert seen["2026-07-28"] == "2026-07-28"


# -- the server advertises correctly in both eras ----------------------------


async def test_both_eras_list_tools_without_context_or_empty_schemas(era):
    async with Client(S.mcp, mode=era) as client:
        tools = (await client.list_tools()).tools
    assert len(tools) == S._exposed_tool_count()
    by_name = {tool.name: tool for tool in tools}
    for tool in tools:
        props = (tool.input_schema or {}).get("properties", {})
        assert "ctx" not in props and "gate" not in props, f"{tool.name} leaks an injected param"
        assert "$defs" not in tool.input_schema, f"{tool.name} has un-inlined $defs"
    # The new parameters the model needs for the no-elicitation path are visible.
    del_params = by_name["delete_objects"].input_schema["properties"]["params"]
    assert "confirm" in del_params["properties"]
    assert "confirm" in by_name["restore_checkpoint"].input_schema["properties"]


@pytest.mark.parametrize("mode", ["legacy", "auto"])
async def test_server_reports_its_version(mode):
    # "auto" negotiates 2026-07-28 via server/discover; a pinned version skips discover
    # and so legitimately has no serverInfo to read.
    async with Client(S.mcp, mode=mode) as client:
        info = client.server_info
    assert info is not None and info.name == "RhinoAIBridge"
    assert info.version == S._VERSION


# -- delete_objects: the client CAN elicit ------------------------------------


async def test_large_delete_asks_and_proceeds_when_accepted(rhino, era):
    fake = rhino(842, layers=("NotreDame::Piers", "NotreDame::Vaults"))
    prompts = []
    r = await call("delete_objects", {"params": {"object_ids": ["by_layer:NotreDame"]}}, era,
                   responder("accept", True, prompts))
    assert r["status"] == "ok" and r["confirmation"] == "accepted"
    assert fake.really_deleted()
    # The user sees the real count and where it lives - the facts the model lacked.
    assert len(prompts) == 1
    assert "842" in prompts[0]
    assert "NotreDame::Piers" in prompts[0] and "NotreDame::Vaults" in prompts[0]


@pytest.mark.parametrize("action, confirm", [
    ("decline", None), ("cancel", None), ("accept", False),
])
async def test_large_delete_does_not_run_unless_confirmed(rhino, era, action, confirm):
    fake = rhino(842)
    r = await call("delete_objects", {"params": {"object_ids": ["all"]}}, era,
                   responder(action, confirm))
    assert r["status"] == "cancelled"
    assert r["error_code"] == "USER_DECLINED"
    assert not fake.really_deleted(), "a declined delete must never reach Rhino"


async def test_model_supplied_confirm_does_not_skip_the_human(rhino, era):
    """The human's answer is authoritative: confirm=true from the model must not bypass
    a client that can ask. Here the human says no and the delete must not run."""
    fake = rhino(842)
    prompts = []
    r = await call("delete_objects", {"params": {"object_ids": ["all"], "confirm": True}}, era,
                   responder("decline", prompts=prompts))
    assert r["status"] == "cancelled" and len(prompts) == 1
    assert not fake.really_deleted()


async def test_small_delete_is_not_interrupted(rhino, era):
    fake = rhino(3)
    prompts = []
    r = await call("delete_objects", {"params": {"object_ids": ["by_layer:Probe"]}}, era,
                   responder("decline", prompts=prompts))
    assert r["status"] == "ok" and prompts == []
    assert fake.really_deleted()


async def test_deleting_all_always_asks_even_when_small(rhino, era):
    """'all' wipes the scene: 5 objects can still be an hour of work."""
    fake = rhino(5)
    prompts = []
    r = await call("delete_objects", {"params": {"object_ids": ["all"]}}, era,
                   responder("decline", prompts=prompts))
    assert r["status"] == "cancelled" and len(prompts) == 1
    assert "ENTIRE scene" in prompts[0]
    assert not fake.really_deleted()


async def test_a_client_that_claims_elicitation_but_fails_is_refused(rhino, era):
    """It said it could ask the human. When asking breaks, do not guess - fail closed.
    Legacy maps the failure to a refusal result; on 2026-07-28 the SDK's retry driver
    surfaces it to the caller as an error. Either way: nothing is deleted."""
    fake = rhino(842)

    async def broken(_context, _params):
        return t.ErrorData(code=t.INTERNAL_ERROR, message="dialog crashed")

    try:
        r = await call("delete_objects", {"params": {"object_ids": ["all"]}}, era, broken)
    except Exception:
        r = None          # the client driver raised: also a refusal
    if r is not None:
        assert r["status"] == "cancelled"
        assert r["error_code"] == "CONFIRMATION_FAILED"
    assert not fake.really_deleted()


async def test_legacy_client_failure_is_reported_as_confirmation_failed(rhino):
    """Pins the exact legacy contract (the modern driver raises client-side instead)."""
    rhino(842)

    async def broken(_context, _params):
        return t.ErrorData(code=t.INTERNAL_ERROR, message="dialog crashed")

    r = await call("delete_objects", {"params": {"object_ids": ["all"]}}, "legacy", broken)
    assert r["status"] == "cancelled" and r["error_code"] == "CONFIRMATION_FAILED"


async def test_threshold_zero_disables_confirmation(rhino, monkeypatch, era):
    fake = rhino(842)
    monkeypatch.setattr(S, "_CONFIRM_DELETE_OVER", 0)
    prompts = []
    r = await call("delete_objects", {"params": {"object_ids": ["all"]}}, era,
                   responder("decline", prompts=prompts))
    assert r["status"] == "ok" and prompts == [] and fake.really_deleted()


# -- delete_objects: the client CANNOT elicit (the user's own client) ---------


async def test_large_delete_without_elicitation_needs_confirmation_first(rhino, era):
    fake = rhino(842, layers=("NotreDame::Piers", "NotreDame::Vaults"))
    r = await call("delete_objects", {"params": {"object_ids": ["by_layer:NotreDame"]}}, era)
    assert r["status"] == "needs_confirmation"
    assert r["error_code"] == "CONFIRMATION_REQUIRED"
    assert r["would_delete_count"] == 842
    assert r["layers"] == ["NotreDame::Piers", "NotreDame::Vaults"]
    assert r["scope"] == ["by_layer:NotreDame"]
    assert "confirm=true" in r["hint"] and "ask them in chat" in r["hint"]
    assert not fake.really_deleted(), "an unconfirmed large delete must never reach Rhino"


async def test_recall_with_confirm_true_runs_the_delete(rhino, era):
    fake = rhino(842)
    r = await call("delete_objects", {"params": {"object_ids": ["all"], "confirm": True}}, era)
    assert r["status"] == "ok" and r["confirmation"] == "model_confirmed"
    assert fake.really_deleted()
    # `confirm` is a server-side concept: the plugin must never see it.
    assert fake.calls == [("delete_objects", {"object_ids": ["all"]})]


async def test_deleting_all_without_elicitation_is_gated_even_when_small(rhino, era):
    fake = rhino(5)
    r = await call("delete_objects", {"params": {"object_ids": ["all"]}}, era)
    assert r["status"] == "needs_confirmation" and r["scope"] == "entire scene"
    assert not fake.really_deleted()


async def test_small_delete_without_elicitation_runs_as_before(rhino, era):
    fake = rhino(3)
    r = await call("delete_objects", {"params": {"object_ids": ["by_layer:Probe"]}}, era)
    assert r["status"] == "ok" and "confirmation" not in r
    assert fake.really_deleted()
    assert ("delete_objects", {"object_ids": ["by_layer:Probe"]}) in fake.calls


async def test_threshold_zero_without_elicitation_behaves_exactly_as_before(rhino, monkeypatch, era):
    """RHINO_CONFIRM_DELETE_OVER=0: no dry run, no gate, the delete just runs."""
    fake = rhino(842)
    monkeypatch.setattr(S, "_CONFIRM_DELETE_OVER", 0)
    r = await call("delete_objects", {"params": {"object_ids": ["all"]}}, era)
    assert r["status"] == "ok" and "confirmation" not in r
    assert fake.calls == [("delete_objects", {"object_ids": ["all"]})]


async def test_plugin_error_on_the_dry_run_is_passed_through(monkeypatch, era):
    async def failing(command, params, ctx=None):
        return {"status": "error", "error_code": "BAD_SELECTOR", "message": "no such layer"}
    monkeypatch.setattr(S, "_exec_simple", failing)
    monkeypatch.setattr(S, "_CONFIRM_DELETE_OVER", 25)
    r = await call("delete_objects", {"params": {"object_ids": ["by_layer:Nope"]}}, era)
    assert r["status"] == "error" and r["error_code"] == "BAD_SELECTOR"


# -- restore_checkpoint ---------------------------------------------------------


async def test_restore_quotes_what_will_be_replaced_and_runs_when_accepted(rhino, era):
    fake = rhino(0, total=137)
    prompts = []
    r = await call("restore_checkpoint", {"name": "phase2"}, era, responder("accept", True, prompts))
    assert r["status"] == "ok" and r["confirmation"] == "accepted"
    assert fake.really_restored()
    assert "phase2" in prompts[0] and "137 objects" in prompts[0]


async def test_restore_does_not_run_when_declined(rhino, era):
    fake = rhino(0)
    r = await call("restore_checkpoint", {"name": "phase2"}, era, responder("decline"))
    assert r["status"] == "cancelled"
    assert not fake.really_restored()


async def test_restore_model_confirm_does_not_skip_the_human(rhino, era):
    fake = rhino(0)
    r = await call("restore_checkpoint", {"name": "phase2", "confirm": True}, era,
                   responder("decline"))
    assert r["status"] == "cancelled"
    assert not fake.really_restored()


async def test_restore_without_elicitation_needs_confirmation_first(rhino, era):
    fake = rhino(0, total=137)
    r = await call("restore_checkpoint", {"name": "phase2"}, era)
    assert r["status"] == "needs_confirmation" and r["error_code"] == "CONFIRMATION_REQUIRED"
    assert r["current_object_count"] == 137 and r["checkpoint"] == "phase2"
    assert "confirm=true" in r["hint"]
    assert not fake.really_restored()


async def test_restore_recall_with_confirm_true_runs(rhino, era):
    fake = rhino(0)
    r = await call("restore_checkpoint", {"name": "phase2", "confirm": True}, era)
    assert r["status"] == "ok" and r["confirmation"] == "model_confirmed"
    assert fake.calls == [("restore_checkpoint", {"name": "phase2"})]


# -- the declined response steers the model ---------------------------------------


async def test_declined_response_tells_the_model_not_to_retry(rhino, era):
    rhino(842)
    r = await call("delete_objects", {"params": {"object_ids": ["all"]}}, era, responder("decline"))
    assert "Do not retry" in r["retry_hint"]


# -- ping reports what the connected client actually supports -----------------------


@pytest.fixture
def rhino_down(monkeypatch):
    """ping's client report must not need Rhino - that is when people debug."""
    async def refuse(*_a, **_k):
        raise ConnectionRefusedError("Rhino is not running")
    monkeypatch.setattr(S, "get_connection", refuse)


async def ping_as(era: str, elicit: bool, progress: bool, client_info=None) -> dict:
    kw = {"elicitation_callback": responder("accept")} if elicit else {}
    if client_info:
        kw["client_info"] = client_info

    async def on_progress(_p, _t, _m):
        pass

    async with Client(S.mcp, mode=era, **kw) as client:
        res = await client.call_tool("ping", {}, progress_callback=on_progress if progress else None)
        return payload(res)


async def test_ping_reports_a_client_that_supports_neither(rhino_down, era):
    r = await ping_as(era, elicit=False, progress=False)
    c = r["client"]
    assert c["elicitation"] is False and c["sends_progress_token"] is False
    if era == "legacy":
        assert c["mcp_protocol"] < "2026-07-28"
    else:
        assert c["mcp_protocol"] == "2026-07-28"
    assert "confirm=true" in c["meaning"]
    assert "not be visible" in c["meaning"]


async def test_ping_reports_a_client_that_supports_both(rhino_down):
    """A progress token only appears when the client asks for progress on the call -
    without it the SDK's report_progress silently does nothing."""
    c = (await ping_as("legacy", elicit=True, progress=True))["client"]
    assert c["elicitation"] is True and c["sends_progress_token"] is True
    assert "WILL be shown" in c["meaning"]


async def test_ping_reports_elicitation_on_the_modern_era(rhino_down):
    """The in-process 2026-07-28 harness delivers progress through a direct callback
    instead of a _meta token, so only elicitation is observable end to end here; the
    token itself is covered against the wire shape in the next test."""
    c = (await ping_as("2026-07-28", elicit=True, progress=True))["client"]
    assert c["elicitation"] is True and "WILL be shown" in c["meaning"]


class _FakeCtx:
    """Just enough of Context for _client_report."""
    protocol_version = "2026-07-28"

    def __init__(self, meta):
        self.session = type("S", (), {"client_params": None})()
        self.request_context = type("R", (), {"meta": meta})()
        self.client_capabilities = None


@pytest.mark.parametrize("meta, expected", [
    ({"progressToken": 7}, True),            # raw 2026-07-28 JSON-RPC wire name
    ({"progress_token": 7}, True),           # SDK-validated legacy name
    ({"progressToken": "tok"}, True),
    ({"progressToken": True}, False),        # bool must not alias 1
    ({}, False),
    (None, False),
])
def test_ping_reads_a_progress_token_in_either_wire_spelling(meta, expected):
    assert S._client_report(_FakeCtx(meta))["sends_progress_token"] is expected


async def test_ping_reports_client_name_and_version(rhino_down, era):
    info = t.Implementation(name="probe-client", version="9.8.7")
    c = (await ping_as(era, elicit=False, progress=False, client_info=info))["client"]
    assert c["name"] == "probe-client" and c["version"] == "9.8.7"
