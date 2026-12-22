# Rhino Architect MCP Server v5.0.1

Python MCP server for the Rhino 8 AIBridge plugin. Uses MCP SDK v2 (`MCPServer`, locked
to `mcp` 2.3.0) and bridge protocol 5.1. Profiles advertise 22 / 71 / 129 tools
(`lean` / `standard` / `full`; default `standard`). Scene operations require Rhino
with AIBridge loaded; local tools/resources remain usable without it.

See the [root README](../README.md) for installation, client configuration, environment
variables, tool profiles, result/confirmation handling, troubleshooting and release notes.

From the repository root:

```powershell
uv --directory server sync --group dev --frozen
uv --directory server run --frozen rhino-architect
```
