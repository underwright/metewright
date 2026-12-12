from typing import Any

from mcp.server.mcpserver import MCPServer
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
from metewright.collection import collect_now
from metewright.derive import utc_now
from metewright.ingest import ingest_validated
from metewright.service import quotas_document, status_document

INSTRUCTIONS = (
    "Metewright exposes advisory agent-capacity facts and inference. Unknown and stale evidence are explicit; "
    "do not treat advisory picks as leases or guarantees."
)


def _require_write_scope() -> None:
    """Deny write tools to read-scoped callers. Only meaningful over HTTP auth;
    over stdio there is no access token and local calls are trusted."""
    from mcp.server.auth.middleware.auth_context import get_access_token

    access_token = get_access_token()
    if access_token is not None and "write" not in access_token.scopes:
        raise ToolError("write_forbidden: presented token is read-scoped")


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
    ) -> dict[str, Any]:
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
    async def quota_forecast(horizon: str = "24h") -> dict[str, Any]:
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
    async def agents_status(required: list[dict[str, Any]]) -> dict[str, Any]:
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
    async def report_quota_observation(observation: dict[str, Any]) -> dict[str, Any]:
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
    ) -> dict[str, Any]:
        request: dict[str, Any] = {"requirements": requirements}
        if estimated_cost is not None:
            request["estimated_cost"] = estimated_cost
        if constraints is not None:
            request["constraints"] = constraints
        errors = validate_pick_request(request)
        if errors:
            raise ToolError("invalid pick request: " + "; ".join(errors))
        return pick_document(store, config, request, utc_now())

    @server.tool(
        name="current_quotas",
        description="Current per-seat quota windows and derived state from the journaled evidence.",
        structured_output=True,
    )
    async def current_quotas() -> dict[str, Any]:
        return quotas_document(store, config)

    @server.tool(
        name="collect_now",
        description="Run the configured probe cycle now and return per-probe outcomes plus refreshed quotas (write).",
        structured_output=True,
    )
    async def collect_now_tool(probe: str | None = None) -> dict[str, Any]:
        _require_write_scope()
        try:
            return collect_now(store, config, probe)
        except ValueError as exc:
            raise ToolError(str(exc)) from exc

    return server


def serve_mcp(store, config):
    create_mcp_server(store, config).run("stdio")
