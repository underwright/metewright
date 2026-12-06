# MCP tool surface

Metewright exposes the same capacity intelligence available over HTTP as a local MCP stdio server:

```bash
metewright mcp --db ~/.metewright/metewright.db --config ~/.metewright/config.json
```

The server uses the official Python MCP SDK and exposes five tools:

| Tool | Purpose |
| --- | --- |
| `quota_status(provider?, seat?, account?)` | Fleet status when identity is omitted; shared derived availability when provider and seat are supplied |
| `quota_forecast(horizon)` | Shared deterministic forecast for a horizon such as `24h` or `PT24H` |
| `agents_status(required)` | Launch readiness for an explicit required `harness@node` list mapped to seats (`metewright.agents-status.v1`) |
| `report_quota_observation(observation)` | Validate, sanitize, and append one passive `metewright.observation.v1` observation |
| `pick_capacity(requirements, estimated_cost?, constraints?)` | Shared advisory pre-flight seat ranking; this is not a lease or guarantee |

The tools are thin wrappers over the same store and service functions as the HTTP API. They do not implement separate derivation, prediction, validation, or ranking logic.

## Trust and security boundary

MCP transport is local stdio. The server does not open a network listener; access is controlled by the local MCP client configuration and operating-system user boundary. `report_quota_observation` is a write operation, so only trusted local agents should be configured to use this server. Remote HTTP authentication remains the separate remote-access path.

Tool responses preserve Metewright's core discipline: facts are labeled as facts, predictions and picks are advisory inference, stale evidence is explicit, and unknowns remain null/unknown rather than becoming fabricated availability. Malformed observations return structured validation errors and do not enter the append-only journal. Malformed forecast or pick arguments return anticipated MCP tool errors.

## Validation

The validation harness starts the real stdio server with the official MCP client, checks initialize/tools-list, exercises all five tools, verifies idempotent ingestion, and checks negative input handling:

```bash
python scripts/validate_mcp.py
```
