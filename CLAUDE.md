# CLAUDE.md — rhino-mcp

Guidance for Claude Code working in this repository.
**Full engineering handoff: `docs/HANDOFF.md`** — read it first in a new session.

## What this is

An MCP server giving an LLM control of **Rhino 8** for architectural modelling. Two processes:

- **`server/`** — Python MCPServer (MCP SDK v2, locked to `mcp` 2.3.0; 129 tools), talks MCP/stdio to the client
- **`plugin/`** — C# .NET 8 RhinoCommon plugin (`.rhp`) running *inside* Rhino
- They speak **Protocol 5.1** over TCP `127.0.0.1:9544`. The plugin listener is fixed;
  `RHINO_HOST`/`RHINO_PORT` change only the Python server's connection target (for a forward or proxy).

**Scene operations require Rhino 8 open and the AIBridge plugin loaded.** Without it they
return connection errors. Local tools/resources can still work. Start with `get_context` for
selection/view/units/document/checkpoint, then `ping` for health and client capabilities.

## Core design principle

Valid geometry ≠ correct geometry. An LLM building thousands of parametric objects makes
arithmetic and wiring errors that produce perfectly valid breps. So this server validates
**intent**: `assert_geometry`, `assert_dimensions`, `find_unsupported`, `section_preview`.
New features should be able to tell the model *it built the wrong thing* — not just that it parsed.

## Commands

```powershell
# Python
uv --directory server sync --group dev --frozen
uv --directory server run --no-sync python -m pytest -q -p no:cacheprovider  # 496 passed
# If uv can't reinstall because a running MCP server holds rhino-architect.exe open
# (happens after a version bump), add --no-sync - the install is editable anyway.
uv --directory server run ruff check src tests ../evals
uv --directory server run rhino-architect-doctor

# C# plugin  — CLOSE RHINO FIRST (it holds the .rhp open)
cd plugin ; .\build.bat

# Evals (semi-automated: the agent half runs in the MCP client)
uv --directory server run python ../evals/run_evals.py list
uv --directory server run python ../evals/run_evals.py check gothic_cathedral --label opus-5

# Session distiller: mine the WAL for skill/eval material (report needs no Rhino)
uv --directory server run python ../evals/distill_session.py report latest
```

## Hard rules — each cost real debugging time

1. **`rab.py` is IronPython 2 + pure ASCII.** No f-strings, no type hints. A single byte > 127
   makes the import fail *silently* (`rab` becomes `None`). Enforced by test.
2. **`*.bat`/`*.cmd`/`*.ps1` need CRLF.** `cmd.exe` executes by byte offset; LF scrambles
   `goto`/`call` → "installer closes instantly". `.gitattributes` pins this — don't remove it.
3. **Never `Set-Content -Encoding UTF8`** for TOML/JSON — PS 5.1 writes a BOM that breaks parsers.
4. **.NET builds are never bit-reproducible** (fresh MVID per compile). Never hash-compare
   `dist/plugin` against a fresh build; `scripts/check_dist_current.ps1` checks version, command
   coverage, protocol version and advertised features instead.
5. **Use absolute paths with .NET file APIs in PowerShell** — they use the process cwd, not
   `Set-Location`.
6. **Refresh `dist/plugin/` on every change to `plugin/*.cs`.** It's what `INSTALL.bat` ships to
   users; it once drifted six weeks behind source. The staleness check can't detect a pure
   behaviour fix (no version/command/protocol change), so don't wait for it to complain.
7. **Keep release versions aligned:** `VERSION`, `server/pyproject.toml:version`, plugin
   version properties and `docs/COMPATIBILITY.json`; regenerate `server/uv.lock` with `uv lock`.
   Package v5.0.0 still uses bridge protocol 5.1.
8. **Don't restart Claude Desktop programmatically** — it kills the session. Ask the user.
9. Fully qualify **`System.Environment`** in the plugin (`Rhino.DocObjects.Environment` collides).
10. **Ruff is real-bugs-only (`E9`,`F`).** Don't add a formatter and reflow 18k lines.
11. **Arm `[ThreadStatic]` state inside `UiDispatcher.Invoke`, not in the calling task.**
    Commands dispatch from a thread-pool task but run on Rhino's UI thread, so
    `OperationRegistry.SetCurrent` / `ProgressReporter.SetCurrent` must sit inside the
    `Invoke` lambda. Getting this wrong fails *silently* — the command succeeds and emits
    nothing. Pinned by `test_progress_sink_is_armed_on_the_ui_thread`.
12. **Progress frames must never resolve a request.** `_reader_loop` handles
    `type == "progress"` *before* future matching, and `_dispatch_progress` swallows callback
    exceptions — a raise there tears down the connection and fails every in-flight command.
    Both are covered by tests in `test_protocol.py`.
13. **Destructive confirmations protect clients with and without elicitation.** `delete_objects`
    gates counts >= `RHINO_CONFIRM_DELETE_OVER` (default 25) and non-empty `all`; every
    `restore_checkpoint` gates. Elicitation clients ask the user; `confirm=true` cannot bypass
    that. Without elicitation, return `needs_confirmation` / `CONFIRMATION_REQUIRED`; ask in
    chat unless the user already requested exactly that operation, then re-call with
    `confirm=true`. Never retry `USER_DECLINED`; failed elicitation refuses with
    `CONFIRMATION_FAILED`. `RHINO_CONFIRM_DELETE_OVER=0` disables only the delete gate.
    Both MCP eras are covered in `test_elicitation.py`.
14. **Every checkpoint path goes through `CheckpointPolicy(p)`.** `execute_script` once kept its
    own older rule and silently ignored `checkpoint="off"`/`"force"`. Pinned by
    `test_every_checkpoint_path_honours_the_per_call_policy`.
15. **What a client supports is measured, not assumed:** `ping` returns a `client` block
    (protocol, client name/version, elicitation, progress token). Without elicitation use the
    confirmation flow in rule 13; without a progress token live progress is not delivered.
16. **Read the result contract.** `status` is consistent; non-empty `warnings` / `adjusted[]`
    describe caveats and changed values. Errors carry `error{code,message,fix}`, optional
    `alternatives` and `missing_ids` / `found_count`; `INVALID_ARGUMENTS` lists `error.problems`.
    The registry is `rhino://errors`. Preserve legacy result fields.
    Case/whitespace-only canonicalization is omitted from `adjusted[]`. A `Created new layer
    ...; did you mean ...` warning means a probable typo: use the intended alternative.
    Failed batches return `BATCH_FAILED` / `BATCH_ROLLED_BACK`; inspect the failing `results[i]`
    and its fix, plus rollback diagnostics. Connection failures use `RHINO_NOT_CONNECTED`;
    inspect the scene before retrying a mutation that may have started.
17. **Python 3 failures must never trigger automatic reruns.** `execute_python3(engine="auto")`
    prefers `py3_inproc` (plugin `run_python3`, Script Editor), otherwise RhinoCode (8.11+).
    Explicit engines: `inprocess`, `rhinocode`; all require Developer mode. `PY3_NO_RESULT`
    or a timeout can mean partial work: inspect before considering another call.
18. **Verify with explicit captures.** Auto-thumbnails default off; `RHINO_AUTO_THUMBNAIL=1`
    opts into previews as MCP image blocks, never base64 JSON text. Use `capture_viewport` /
    `capture_review_set` after each phase.

## Where things live

| Need | File |
|---|---|
| Tool definitions, profiles, schema flattening | `server/src/rhino_architect/server.py` |
| Result boundary, error registry, semantic validation | `server/src/rhino_architect/results.py`, `errors.py`, `validation.py` |
| Transport: multiplex, retry, cancel, WAL | `server/src/rhino_architect/protocol.py` |
| Geometry stdlib injected into scripts (51 fns) | `server/src/rhino_architect/rab.py` |
| C# command dispatch (162 commands including `batch`) | `plugin/CommandHandler.cs` |
| Layer counts / selector resolution | `plugin/SceneSnapshot.cs` |
| Job model for long operations | `plugin/OperationRegistry.cs` |
| Invariants that must not break | `server/tests/test_field_report_regressions.py` |
| What "working" means, concretely | `evals/tasks/10_gothic_cathedral.json` |
| Turn a past session into eval/skill material | `evals/distill_session.py` |
| Agent Skill taught to users | `skills/rhino-architect/SKILL.md` |

## Tool profiles

`RHINO_TOOLS=lean|standard|full` → **22 / 71 / 129** advertised tools (measured, not estimated).
Pruned plugin commands stay callable via `batch`; Python-local tools such as
`preview_pdf_page` require the profile that exposes them.
Definitions: `_LEAN_TOOLS` / `_STANDARD_TOOLS` in `server.py`. `get_context` is in every profile.
Standard omits `create_core`, `setup_arch_layers`, `capture_inspection_view`, `thumbnail`,
`capture_elevations`, `create_all_plans`; use their structured equivalents listed in README.
`test_tool_budget.py` measures SDK `tools/list` definitions as (description + input-schema
characters) / 4 and enforces standard <= 10,000 tokens and lean <= 5,000.
SDK v2 serves both MCP 2025-11-25 (initialized) and 2026-07-28 (stateless) clients.

If you add a tool with a Pydantic model parameter, confirm its schema renders real properties —
`$ref`/`$defs` that aren't inlined make clients show `{"params": {}}` and the model then guesses
parameter names.

## Working style for this repo

- **Measure, don't assert.** Frame-coverage %, volume deltas, byte-identical images. Every fix in
  v4.13–v4.15 was verified in a live Rhino before being called done.
- **Regression test in the same commit as the fix**, especially for anything a field report found.
- **Comments explain *why*** — the good ones read like "this once shipped a plugin missing most
  commands". Preserve them; they're why those bugs haven't returned.
- **Update `skills/rhino-architect/SKILL.md` when tool ergonomics change**, or it teaches the old way.
- Commit messages describe user-visible effect, not the diff.

## Security

Never write credentials into files in this repo — **it is public**. Use `gh auth login` +
`gh auth setup-git`, or `git config --global credential.helper manager`. See `docs/HANDOFF.md` §10.
