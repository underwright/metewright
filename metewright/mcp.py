from typing import Any

from mcp.server.auth.provider import AccessToken, TokenVerifier
from mcp.server.auth.settings import AuthSettings
from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError

from metewright import __version__
from metewright.agents import agents_status_document, validate_required
from metewright.api import (
    availability_response,
    disable_seat,
    forecast_document,
    parse_horizon,
    pick_document,
    register_seat,
    resolve_identity_key,
    validate_annotate_request,
    validate_pick_request,
)
from metewright.collection import collect_now
from metewright.derive import parse_time, utc_now
from metewright.ingest import ingest_validated
from metewright.security import configured_token, token_matches
from metewright.series import (
    parse_bucket_seconds,
    parse_range_param,
    series_document,
    snapshots_document,
)
from metewright.service import quotas_document, status_document

INSTRUCTIONS = (
    "Metewright exposes advisory agent-capacity facts and inference. Unknown and stale evidence are explicit; "
    "do not treat advisory picks as leases or guarantees."
)


class MetewrightTokenVerifier(TokenVerifier):
    """Bearer verifier mirroring the HTTP service's read/write token split.

    The write token carries scopes ["read", "write"]; the read token carries
    ["read"]. Write tools check the "write" scope at call time."""

    def __init__(self, config):
        self.read_token = configured_token(config, "read")
        self.write_token = configured_token(config, "write")

    async def verify_token(self, token: str) -> AccessToken | None:
        if token_matches(token, self.write_token):
            return AccessToken(token=token, client_id="metewright-write", scopes=["read", "write"])
        if token_matches(token, self.read_token):
            return AccessToken(token=token, client_id="metewright-read", scopes=["read"])
        return None


def _auth_active(config) -> bool:
    return bool(configured_token(config, "read") or configured_token(config, "write"))


def _require_write_scope() -> None:
    """Deny write tools to read-scoped callers. Only meaningful over HTTP auth;
    over stdio there is no access token and local calls are trusted."""
    from mcp.server.auth.middleware.auth_context import get_access_token

    access_token = get_access_token()
    if access_token is not None and "write" not in access_token.scopes:
        raise ToolError("write_forbidden: presented token is read-scoped")


def create_mcp_server(store, config, http: bool = False) -> MCPServer:
    kwargs: dict[str, Any] = {"name": "metewright", "version": __version__, "instructions": INSTRUCTIONS}
    if http and _auth_active(config):
        kwargs["token_verifier"] = MetewrightTokenVerifier(config)
        kwargs["auth"] = AuthSettings(
            issuer_url="http://metewright.local",
            resource_server_url="http://metewright.local/mcp",
        )
    server = MCPServer(**kwargs)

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
        name="seat_series",
        description="Per-window usage time series for one seat: used/limit/reset_at/state over a time range.",
        structured_output=True,
    )
    async def seat_series(
        provider: str,
        seat: str,
        account: str | None = None,
        from_time: str | None = None,
        to_time: str | None = None,
        window: str | None = None,
        bucket: str | None = None,
    ) -> dict[str, Any]:
        key, identity_error = resolve_identity_key(store, config, provider, seat, account)
        if identity_error:
            raise ToolError(identity_error)
        resolved_provider, resolved_account, resolved_seat = key
        configured = {(s["provider"], s.get("account"), s["seat"]) for s in config.get("seats", [])}
        if (
            resolved_provider,
            resolved_account,
            resolved_seat,
        ) not in configured and not store.observations_for_identity(resolved_provider, resolved_account, resolved_seat):
            raise ToolError(f"seat_not_found: {resolved_provider}/{resolved_account or 'no-account'}/{resolved_seat}")
        try:
            from_dt = parse_range_param(from_time, "from_time") if from_time else None
            to_dt = parse_range_param(to_time, "to_time") if to_time else None
            bucket_seconds = parse_bucket_seconds(bucket) if bucket else None
        except ValueError as exc:
            raise ToolError(str(exc)) from exc
        if from_dt and to_dt and from_dt > to_dt:
            raise ToolError("invalid_time_range: from_time must not be after to_time")
        return series_document(
            store,
            resolved_provider,
            resolved_account,
            resolved_seat,
            window_filter=window,
            from_dt=from_dt,
            to_dt=to_dt,
            bucket_seconds=bucket_seconds,
        )

    @server.tool(
        name="fleet_snapshots",
        description="Fleet snapshots: reconstructed state for every seat at each instant in a range, or one instant.",
        structured_output=True,
    )
    async def fleet_snapshots(
        from_time: str | None = None,
        to_time: str | None = None,
        at: str | None = None,
    ) -> dict[str, Any]:
        try:
            from_dt = parse_range_param(from_time, "from_time") if from_time else None
            to_dt = parse_range_param(to_time, "to_time") if to_time else None
            at_dt = parse_time(at) if at else None
        except ValueError as exc:
            raise ToolError(str(exc)) from exc
        if at_dt and (from_dt or to_dt):
            raise ToolError("invalid_time_range: at cannot be combined with from_time/to_time")
        if from_dt and to_dt and from_dt > to_dt:
            raise ToolError("invalid_time_range: from_time must not be after to_time")
        return snapshots_document(store, config, at=at_dt, from_dt=from_dt, to_dt=to_dt)

    @server.tool(
        name="register_seat",
        description="Register or update a seat's capabilities/plan in the seat registry (write).",
        structured_output=True,
    )
    async def register_seat_tool(
        provider: str,
        seat: str,
        account: str | None = None,
        capabilities: dict[str, Any] | None = None,
        plan: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        _require_write_scope()
        document: dict[str, Any] = {"provider": provider, "seat": seat}
        if account is not None:
            document["account"] = account
        if capabilities is not None:
            document["capabilities"] = capabilities
        if plan is not None:
            document["plan"] = plan
        response, _, error = register_seat(store, config, document)
        if error is not None:
            raise ToolError(f"{error['error']}: {'; '.join(error.get('details', []))}")
        return response

    @server.tool(
        name="disable_seat",
        description="Disable a seat (soft delete; history stays queryable) or hard-delete a registry-only seat.",
        structured_output=True,
    )
    async def disable_seat_tool(
        provider: str,
        seat: str,
        account: str | None = None,
    ) -> dict[str, Any]:
        _require_write_scope()
        response, _, error = disable_seat(store, config, provider, seat, account)
        if error is not None:
            raise ToolError(f"{error['error']}: {error.get('detail', '')}".rstrip(": "))
        return response

    @server.tool(
        name="annotate_observation",
        description="Attach an operator note to an existing observation (write).",
        structured_output=True,
    )
    async def annotate_observation(observation_id: str, note: str) -> dict[str, Any]:
        _require_write_scope()
        errors = validate_annotate_request({"observation_id": observation_id, "note": note})
        if errors:
            raise ToolError("invalid_annotation_request: " + "; ".join(errors))
        if not store.annotate_observation(observation_id, note):
            raise ToolError(f"observation_not_found: {observation_id}")
        return {
            "schema_version": "metewright.annotation.v1",
            "observation_id": observation_id,
            "note": note,
        }

    @server.tool(
        name="report_quota_observation",
        description="Validate and append a passive metewright.observation.v1 capacity observation.",
        structured_output=True,
    )
    async def report_quota_observation(observation: dict[str, Any]) -> dict[str, Any]:
        _require_write_scope()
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
        consumer: str | None = None,
    ) -> dict[str, Any]:
        request: dict[str, Any] = {"requirements": requirements}
        if estimated_cost is not None:
            request["estimated_cost"] = estimated_cost
        if constraints is not None:
            request["constraints"] = constraints
        if consumer is not None:
            # gh-161: fair-share de-ranking for seats with a fair_share config block.
            request["consumer"] = consumer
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


def serve_mcp(store, config, http: tuple[str, int] | None = None):
    """Serve the MCP tool surface.

    http=None -> stdio (local harness). http=(host, port) -> streamable-HTTP at
    /mcp with the service's read/write bearer split enforced."""
    server = create_mcp_server(store, config, http=http is not None)
    if http is None:
        server.run("stdio")
        return
    host, port = http
    server.run("streamable-http", host=host, port=port)
