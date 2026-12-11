from typing import Any

from mcp.server.mcpserver import Context, MCPServer
from mcp.server.mcpserver.exceptions import ToolError

from metewright import __version__
from metewright.agents import agents_status_document, validate_required
from metewright.api import (
    availability_response,
    forecast_document,
    parse_horizon,
    pick_document,
    resolve_identity_key,
    validate_pick_request,
)
from metewright.derive import utc_now
from metewright.ingest import ingest_validated
from metewright.security import read_authorized, write_authorization
from metewright.service import status_document

INSTRUCTIONS = (
    "Metewright exposes advisory agent-capacity facts and inference. Unknown and stale evidence are explicit; "
    "do not treat advisory picks as leases or guarantees."
)


def _authorization_header(ctx: Context | None) -> tuple[bool, str | None]:
    """Return (is_http, Authorization header). Stdio requests carry no headers."""
    if ctx is None:
        return False, None
    try:
        headers = ctx.headers
    except (LookupError, ValueError, AttributeError):
        return False, None
    if headers is None:
        return False, None
    return True, headers.get("authorization")


def _require_read(config, ctx: Context | None) -> None:
    is_http, header = _authorization_header(ctx)
    if is_http and not read_authorized(config, header):
        raise ToolError("unauthenticated: a valid read or write bearer token is required")


def _require_write(config, ctx: Context | None) -> None:
    is_http, header = _authorization_header(ctx)
    if not is_http:
        return
    decision = write_authorization(config, header)
    if decision == "forbidden":
        raise ToolError("forbidden: report_quota_observation requires the write token")
    if decision != "allowed":
        raise ToolError("unauthenticated: report_quota_observation requires the write token")


def create_mcp_server(store, config) -> MCPServer:
    server = MCPServer(name="metewright", version=__version__, instructions=INSTRUCTIONS)

    @server.tool(
        name="quota_status",
        description="Read current fleet status, or derived availability for one provider/account/seat.",
        structured_output=True,
    )
    async def quota_status(
        provider: str | None = None,
        seat: str | None = None,
        account: str | None = None,
        ctx: Context | None = None,
    ) -> dict[str, Any]:
        _require_read(config, ctx)
        now = utc_now()
        if provider is None and seat is None:
            return status_document(store, config)
        if not provider or not seat:
            raise ToolError("provider and seat must be supplied together")
        key, identity_error = resolve_identity_key(store, config, provider, seat, account)
        if identity_error:
            raise ToolError(identity_error)
        resolved_provider, resolved_account, resolved_seat = key
        return availability_response(store, config, resolved_provider, resolved_seat, resolved_account, now)

    @server.tool(
        name="quota_forecast",
        description="Project quota resets and deterministic exhaustion risk over a horizon such as 24h or PT24H.",
        structured_output=True,
    )
    async def quota_forecast(horizon: str = "24h", ctx: Context | None = None) -> dict[str, Any]:
        _require_read(config, ctx)
        try:
            horizon_seconds = parse_horizon(horizon)
        except ValueError as exc:
            raise ToolError(str(exc)) from exc
        return forecast_document(store, config, horizon_seconds, utc_now())

    @server.tool(
        name="agents_status",
        description="Report launch readiness for an explicit required list of harness@node agents, mapped to a seat.",
        structured_output=True,
    )
    async def agents_status(required: list[dict[str, Any]], ctx: Context | None = None) -> dict[str, Any]:
        _require_read(config, ctx)
        document = {"required": required}
        errors = validate_required(document)
        if errors:
            raise ToolError("invalid required agents: " + "; ".join(errors))
        return agents_status_document(store, config, document, utc_now())

    @server.tool(
        name="report_quota_observation",
        description="Validate and append a passive metewright.observation.v1 capacity observation.",
        structured_output=True,
    )
    async def report_quota_observation(observation: dict[str, Any], ctx: Context | None = None) -> dict[str, Any]:
        _require_write(config, ctx)
        return ingest_validated(store, observation)

    @server.tool(
        name="pick_capacity",
        description="Rank configured seats for pre-flight advisory capacity allocation; this is not a lease.",
        structured_output=True,
    )
    async def pick_capacity(
        requirements: dict[str, Any],
        estimated_cost: dict[str, Any] | None = None,
        constraints: dict[str, Any] | None = None,
        ctx: Context | None = None,
    ) -> dict[str, Any]:
        _require_read(config, ctx)
        request: dict[str, Any] = {"requirements": requirements}
        if estimated_cost is not None:
            request["estimated_cost"] = estimated_cost
        if constraints is not None:
            request["constraints"] = constraints
        errors = validate_pick_request(request)
        if errors:
            raise ToolError("invalid pick request: " + "; ".join(errors))
        return pick_document(store, config, request, utc_now())

    return server


class BearerReadGate:
    """ASGI gate: when read/write tokens are configured, every HTTP MCP request needs one of them.

    Write-only tools are additionally gated per call (see `_require_write`)."""

    def __init__(self, app, config):
        self.app = app
        self.config = config

    async def __call__(self, scope, receive, send):
        if scope["type"] == "http":
            header = None
            for key, value in scope.get("headers", []):
                if key.lower() == b"authorization":
                    header = value.decode("latin-1")
                    break
            if not read_authorized(self.config, header):
                body = b'{"error":"unauthenticated","detail":"a valid bearer token is required"}'
                await send(
                    {
                        "type": "http.response.start",
                        "status": 401,
                        "headers": [
                            (b"content-type", b"application/json"),
                            (b"content-length", str(len(body)).encode()),
                            (b"www-authenticate", b"Bearer"),
                        ],
                    }
                )
                await send({"type": "http.response.body", "body": body})
                return
        await self.app(scope, receive, send)


def parse_http_bind(value: str) -> tuple[str, int]:
    host, separator, port = value.rpartition(":")
    if not separator or not host or not port.isdigit():
        raise ValueError(f"--http expects HOST:PORT, got {value!r}")
    port_number = int(port)
    if not 0 < port_number < 65536:
        raise ValueError(f"--http port out of range: {port_number}")
    return host.strip("[]"), port_number


def mcp_http_app(store, config, host: str = "127.0.0.1"):
    server = create_mcp_server(store, config)
    app = server.streamable_http_app(streamable_http_path="/mcp", host=host)
    return BearerReadGate(app, config)


def serve_mcp_http(store, config, host: str, port: int):
    import uvicorn

    uvicorn.run(mcp_http_app(store, config, host), host=host, port=port, log_level="warning")


def serve_mcp(store, config):
    create_mcp_server(store, config).run("stdio")
