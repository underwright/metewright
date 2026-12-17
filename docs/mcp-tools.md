# MCP tool surface

Metewright exposes the same capacity intelligence available over HTTP as a local MCP stdio server:

```bash
metewright mcp --db ~/.metewright/metewright.db --config ~/.metewright/config.json
```

The server uses the official Python MCP SDK and exposes these tools:

| Tool | Purpose |
| --- | --- |
| `quota_status(provider?, seat?, account?)` | Fleet status when identity is omitted; shared derived availability when provider and seat are supplied |
| `quota_forecast(horizon)` | Shared deterministic forecast for a horizon such as `24h` or `PT24H` |
| `agents_status(required)` | Launch readiness for an explicit required `harness@node` list mapped to seats (`metewright.agents-status.v1`) |
| `report_quota_observation(observation)` | Validate, sanitize, and append one passive `metewright.observation.v1` observation |
| `pick_capacity(requirements, estimated_cost?, constraints?)` | Shared advisory pre-flight seat ranking; this is not a lease or guarantee |
| `seat_series(provider, seat, account?, from_time?, to_time?, window?, bucket?)` | Per-window usage time series for one seat (mirrors `GET /v1/seats/{p}/{s}/series`) |
| `fleet_snapshots(from_time?, to_time?, at?)` | Reconstructed fleet state per instant in a range, or one instant (mirrors `GET /v1/snapshots`) |
| `register_seat(provider, seat, account?, capabilities?, plan?)` | Register or update a seat's capabilities/plan (write; mirrors `PUT /v1/seats`) |
| `disable_seat(provider, seat, account?)` | Disable a seat, keeping history queryable (write; mirrors `DELETE /v1/seats/{p}/{s}`) |
| `annotate_observation(observation_id, note)` | Attach an operator note to an observation (write; mirrors `POST /v1/observations/annotate`) |
| `current_quotas()` | Current per-seat quota windows and derived state from journaled evidence (`metewright.quotas.v1`) |
| `collect_now(probe?)` | Run the configured probe cycle now and return per-probe outcomes plus refreshed quotas (`metewright.collect.v1`) |

The tools are thin wrappers over the same store and service functions as the HTTP API. They do not implement separate derivation, prediction, validation, or ranking logic.

## Streamable-HTTP transport

For remote consumers (harnesses on other hosts, anything that cannot spawn the process):

```bash
metewright mcp --http 127.0.0.1:8781 --db ~/.metewright/metewright.db --config ~/.metewright/config.json
```

The MCP endpoint is `http://HOST:PORT/mcp`. A harness MCP config points at that URL with a bearer token:

```json
{"mcpServers": {"metewright": {"url": "http://127.0.0.1:8781/mcp", "headers": {"Authorization": "Bearer $METEWRIGHT_READ_TOKEN"}}}}
```

Auth mirrors the HTTP service's split: when `service.auth.read_env` is configured, requests without a valid bearer token are refused for read tools, which accept either the read- or write-scoped token; write tools (`report_quota_observation`, `register_seat`, `disable_seat`, `annotate_observation`, `collect_now`) require the write-scoped token whenever `service.auth.write_env` is configured and return a `write_forbidden` tool error otherwise. With no tokens configured, the listener is open — keep it loopback-bound. The same secure-default remote-bind policy as `metewright serve` applies: non-loopback binds require `service.allow_remote` (and `service.tls_terminating_proxy` + `service.auth.write_env`).

## Trust and security boundary

Over stdio the server opens no network listener; access is controlled by the local MCP client configuration and operating-system user boundary. Over streamable-HTTP the bearer-token split above applies — `report_quota_observation`, the seat-registry tools, and `collect_now` are write operations (collecting invokes provider binaries), so only trusted agents should hold the write token.

Tool responses preserve Metewright's core discipline: facts are labeled as facts, predictions and picks are advisory inference, stale evidence is explicit, and unknowns remain null/unknown rather than becoming fabricated availability. Malformed observations return structured validation errors and do not enter the append-only journal. Malformed forecast or pick arguments return anticipated MCP tool errors.

## Validation

The validation harness starts the real stdio server with the official MCP client, checks initialize/tools-list, exercises the full tool surface, verifies idempotent ingestion, and checks negative input handling:

```bash
python scripts/validate_mcp.py
```

The HTTP transport harness starts `metewright mcp --http` with read/write tokens configured and drives a real streamable-HTTP client: handshake + tools/list parity, read tools under both tokens, write denial with the read token, and unauthenticated refusal:

```bash
python scripts/validate_mcp_http.py
```
