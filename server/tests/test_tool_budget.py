"""Measure advertised definitions through the real SDK client, without Rhino."""
import json
import os
from pathlib import Path
import subprocess
import sys

import pytest
from jsonschema import Draft202012Validator


ROOT = Path(__file__).resolve().parents[2]
MEASURE = """
import asyncio
import json
from unittest.mock import patch
from mcp.client import Client

# Listing definitions needs neither the heartbeat nor the on-disk rab deployment.
with patch('threading.Thread.start'):
    import rhino_architect.server as S

async def measure():
    async with Client(S.mcp, mode='legacy') as client:
        tools = (await client.list_tools()).tools
    print(json.dumps(sorted([
        {'name': tool.name,
         'tokens': (len(tool.description or '') + len(json.dumps(tool.input_schema))) / 4}
        for tool in tools
    ], key=lambda row: row['tokens'], reverse=True)))

asyncio.run(measure())
"""


def measure_profile(profile):
    proc = subprocess.run(
        [sys.executable, "-c", MEASURE], cwd=ROOT / "server", capture_output=True,
        text=True, timeout=60,
        env={**os.environ, "RHINO_TOOLS": profile, "RHINO_RAB": "0"},
    )
    assert proc.returncode == 0, proc.stderr
    return json.loads(proc.stdout)


@pytest.mark.parametrize("profile,budget", [("lean", 5_000), ("standard", 10_000), ("full", None)])
def test_tool_definition_budget(profile, budget):
    rows = measure_profile(profile)
    total = sum(row["tokens"] for row in rows)
    print(f"{profile}: {len(rows)} tools, {total:,.2f} tokens")
    if profile == "standard":
        # Scripts cannot replace validated, discoverable modelling tools.
        assert {"extrude_curve", "loft_surface", "revolve_profile", "run_command"} <= {
            row["name"] for row in rows
        }
    largest = "\n".join(f"  {row['name']}: {row['tokens']:,.2f}" for row in rows[:15])
    assert budget is None or total <= budget, (
        f"{profile}: {total:,.2f} tokens exceeds {budget:,}; top 15:\n{largest}"
    )


@pytest.mark.parametrize("branch,values", [
    ({"type": "number", "minimum": 2}, [None, 1, 2, "2", [], {}]),
    ({"type": "array", "items": {"type": "number"}, "minItems": 1},
     [None, [], [1], ["1"], 1, {}]),
    ({"type": "object", "properties": {"title": {"type": "string", "title": "Title"}},
      "required": ["title"], "additionalProperties": False},
     [None, {}, {"title": "keep"}, {"title": 1}, {"title": "keep", "other": 1}]),
    ({"type": "string", "enum": ["auto", "off"]}, [None, "auto", "other", 1]),
])
def test_schema_compaction_preserves_validation_and_data(branch, values):
    from rhino_architect.server import _compact_input_schema

    schema = {"title": "Label", "anyOf": [branch, {"type": "null"}],
              "default": {"title": "user data", "anyOf": [1, 2]}, "description": "Keep meaning"}
    original = json.loads(json.dumps(schema))
    compact = _compact_input_schema(schema)
    assert compact["default"] == schema["default"]
    assert compact["description"] == schema["description"]
    assert "title" not in compact
    assert schema == original  # Never mutate the runtime model's schema/defaults.
    Draft202012Validator.check_schema(compact)
    before, after = Draft202012Validator(schema), Draft202012Validator(compact)
    for value in values:
        assert before.is_valid(value) == after.is_valid(value), value
