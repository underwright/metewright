import argparse
import json
import logging
import os
import shlex
import signal
import sys
import threading
import time
import urllib.error
import urllib.request
from importlib.metadata import version
from pathlib import Path

from metewright.agents import (
    agents_status_document,
    load_required_file,
    parse_agent_arg,
    print_agents_status,
)
from metewright.alerts import resolve_alerts
from metewright.api import availability_response, pick_document, resolve_identity_key
from metewright.calibration import backtest, validate_calibration_artifact
from metewright.collection import configured_collections, run_collection_task
from metewright.config import load_config, normalize_probe_config
from metewright.derive import capacity_reading, format_time, utc_now
from metewright.ingest import ingest_validated
from metewright.mcp import serve_mcp
from metewright.metrics import compute_metrics, replay_from_journal
from metewright.preflight import preflight_document, validate_preflight_request
from metewright.probes import PROBES, base_observation
from metewright.registry import AGENT_BY_PROBE, CLI_FLAG_DESTS, CLI_FLAGS
from metewright.security import sanitize_observation, service_config, service_security_error
from metewright.server import serve
from metewright.service import quotas_document, status_document, window_label
from metewright.source_trust import support_summary
from metewright.store import IdempotencyConflictError, open_store
from metewright.telemetry import configure_logging, init_telemetry
from metewright.validation import validate_observation

log = logging.getLogger(__name__)

DEFAULT_DB = "~/.metewright/metewright.db"
DEFAULT_CONFIG = "~/.metewright/config.json"
# Task-class shorthand for pick requirements; config `workloads` overrides/extends.
DEFAULT_WORKLOAD_REQUIREMENTS = {
    "design": {"model_tier": "heavy"},
    "build": {"model_tier": "medium"},
    "validate": {"model_tier": "light"},
    "review": {"model_tier": "medium"},
}
STARTER_CONFIG = {
    "schema_version": "metewright.config.v1",
    "seats": [
        {
            "provider": "claude",
            "account": "work",
            "seat": "primary",
            "probes": [{"name": "claude-code-usage-probe", "config_ref": "harness-local/example"}],
        }
    ],
}


def _pick_exclusion_summary(document) -> str:
    """Aggregate why a pick found no candidates, plus earliest capacity reset."""
    counts: dict[str, int] = {}
    resets = []
    for item in document.get("excluded", []):
        for reason in item.get("reasons") or []:
            counts[reason] = counts.get(reason, 0) + 1
        if item.get("reset_at"):
            resets.append(item["reset_at"])
    parts = [f"{reason} x{n}" for reason, n in sorted(counts.items(), key=lambda kv: (-kv[1], kv[0]))]
    summary = "; ".join(parts)
    if resets:
        summary += f"{'; ' if summary else ''}earliest capacity reset at {min(resets)}"
    return f" ({summary})" if summary else ""


def print_json(document):
    print(json.dumps(document, indent=2))


def _history_readings(store, provider=None, account=None, seat=None, signal_type="quota_usage", since=None, until=None):
    from metewright.derive import parse_time

    lower = parse_time(since, "since") if since else None
    upper = parse_time(until, "until") if until else None
    readings = []
    for entry in store.journal():
        observation = entry["observation"]
        signal = observation.get("signal", {})
        identity = observation.get("identity", {})
        if signal_type and signal.get("type") != signal_type:
            continue
        if provider is not None and identity.get("provider") != provider:
            continue
        if account is not None and identity.get("account") != account:
            continue
        if seat is not None and identity.get("seat") != seat:
            continue
        captured_at = entry["ingested_at"]
        if lower is not None or upper is not None:
            captured = parse_time(captured_at, "captured_at")
            if lower is not None and captured < lower:
                continue
            if upper is not None and captured > upper:
                continue
        facts = signal.get("facts", {})
        reading = capacity_reading(observation)
        readings.append(
            {
                "sequence": entry["sequence"],
                "captured_at": captured_at,
                "observed_at": observation["observed_at"],
                "stale_after": observation["stale_after"],
                "observation_id": observation["observation_id"],
                "identity": {
                    "provider": identity.get("provider"),
                    "account": identity.get("account"),
                    "seat": identity.get("seat"),
                },
                "provenance": observation.get("provenance"),
                "unit": reading["unit"] if reading is not None else signal.get("unit"),
                "window": signal.get("window"),
                "window_label": window_label(signal),
                "used": reading["used"] if reading is not None else facts.get("used"),
                "limit": reading["limit"] if reading is not None else facts.get("limit"),
                "reset_at": reading["reset_at"] if reading is not None else facts.get("reset_at"),
                "facts": facts,
            }
        )
    return {
        "schema_version": "metewright.history.v1",
        "generated_at": format_time(utc_now()),
        "filters": {
            "provider": provider,
            "account": account,
            "seat": seat,
            "type": signal_type,
            "since": since,
            "until": until,
        },
        "count": len(readings),
        "readings": readings,
    }


def print_quotas(document):
    print(f"Metewright quotas @ {document['generated_at']}")
    if not document["seats"]:
        print("(no seats configured/observed)")
        return
    header = f"{'SEAT':<40} {'STATE':<12} {'WINDOW':<22} {'QUOTA':<28} {'RESET':<26} {'EXPIRY':<26} {'AVAIL':<26} FRESH"
    print(header)
    print("-" * len(header))
    for row in document["seats"]:
        print(
            f"{row['seat']:<40} {str(row['state']):<12} {str(row.get('window', '-')):<22} {str(row['quota']):<28} "
            f"{str(row['reset_at']):<26} {str(row.get('expires_at', '-')):<26} "
            f"{str(row.get('avail', '-')):<26} {row['freshness']}"
        )


def add_common_arguments(parser):
    parser.add_argument(
        "--db",
        default=None,
        help=f"Store database path (default: {DEFAULT_DB}; config store.db_path may override when omitted)",
    )
    parser.add_argument(
        "--config",
        default=os.environ.get("MW_CONFIG") or DEFAULT_CONFIG,
        help=f"metewright.config.v1 JSON file (default: $MW_CONFIG or {DEFAULT_CONFIG})",
    )
    parser.add_argument("-v", "--verbose", action="store_true", help="DEBUG-level logs on stderr")


def build_parser():
    parser = argparse.ArgumentParser(prog="metewright", description="Measure, predict, and allocate agent capacity.")
    parser.add_argument("--version", action="version", version=f"%(prog)s {version('metewright')}")
    subparsers = parser.add_subparsers(dest="command", required=True)

    serve_parser = subparsers.add_parser("serve", help="start the local HTTP service")
    add_common_arguments(serve_parser)
    serve_parser.add_argument("--host")
    serve_parser.add_argument("--port", type=int)

    init_parser = subparsers.add_parser("init", help="write a starter local operator config")
    init_parser.add_argument("--config", default=DEFAULT_CONFIG, help=f"config path (default: {DEFAULT_CONFIG})")
    init_parser.add_argument("--force", action="store_true", help="overwrite an existing config")

    status_parser = subparsers.add_parser("status", help="print fleet status")
    add_common_arguments(status_parser)

    availability_parser = subparsers.add_parser("availability", help="print derived availability for one seat")
    add_common_arguments(availability_parser)
    availability_parser.add_argument("--provider", required=True)
    availability_parser.add_argument("--account")
    availability_parser.add_argument("--seat", required=True)

    ingest_parser = subparsers.add_parser("ingest", help="validate and append one observation")
    add_common_arguments(ingest_parser)
    ingest_parser.add_argument("file", help="observation JSON file, or '-' for stdin")

    journal_parser = subparsers.add_parser("journal", help="print the append-only observation journal")
    add_common_arguments(journal_parser)

    metrics_parser = subparsers.add_parser(
        "metrics", help="compute validation metrics from a replay fixture or journal"
    )
    add_common_arguments(metrics_parser)
    metrics_parser.add_argument("--replay", help="metewright.metrics-replay.v1 JSON file")

    calibrate_parser = subparsers.add_parser(
        "calibrate", help="backtest forecast burn-rate predictions over the journal (gh-190)"
    )
    add_common_arguments(calibrate_parser)
    calibrate_parser.add_argument("--out", help="write the calibration artifact JSON to this path")
    calibrate_parser.add_argument(
        "--floor-mape", type=float, default=0.35, help="quality floor recorded in the artifact"
    )

    mcp_parser = subparsers.add_parser("mcp", help="serve the MCP tool surface")
    add_common_arguments(mcp_parser)
    mcp_parser.add_argument(
        "--http",
        metavar="HOST:PORT",
        help="serve over streamable-HTTP at HOST:PORT instead of stdio (bearer auth applies)",
    )

    probes_parser = subparsers.add_parser("probes", help="list probe discovery status")
    add_common_arguments(probes_parser)
    add_probe_arguments(probes_parser)

    collect_parser = subparsers.add_parser("collect", help="run a probe and ingest sanitized observations")
    add_common_arguments(collect_parser)
    add_probe_arguments(collect_parser)
    collect_parser.add_argument("--probe", choices=sorted(PROBES))
    collect_parser.add_argument(
        "--from-config", action="store_true", help="collect all probes configured in config seats"
    )
    collect_parser.add_argument("--iterations", type=int, default=1)
    collect_parser.add_argument("--interval-seconds", type=float, default=0)

    monitor_parser = subparsers.add_parser(
        "monitor", help="collect configured subscription probes and print fleet status"
    )
    add_common_arguments(monitor_parser)
    monitor_parser.add_argument("--iterations", type=int, default=1)
    monitor_parser.add_argument("--interval-seconds", type=float, default=300)
    monitor_parser.add_argument(
        "--collect-only", action="store_true", help="print collection results instead of status"
    )
    monitor_parser.add_argument(
        "--health-file",
        help="write a liveness JSON document (last cycle/success timestamps, consecutive failures) after every cycle",
    )
    monitor_parser.add_argument(
        "--prune-interval-seconds",
        type=float,
        default=86400,
        help="auto-apply the retention policy at most once per this interval (default: 86400 = daily)",
    )

    canary_parser = subparsers.add_parser(
        "canary", help="run functional canary calls against configured seats (proves a seat actually works)"
    )
    add_common_arguments(canary_parser)
    canary_parser.add_argument("--probe", help="canary only this configured probe")
    canary_parser.add_argument(
        "--max-per-day", type=int, default=3, help="max canary calls per seat per 24h (default: 3)"
    )

    quotas_parser = subparsers.add_parser("quotas", help="collect configured probes and display quota summary (MVP)")
    add_common_arguments(quotas_parser)
    quotas_parser.add_argument("--no-collect", action="store_true", help="display from existing journal only")
    quotas_parser.add_argument("--json", action="store_true", help="emit JSON instead of human-readable summary")

    history_parser = subparsers.add_parser("history", help="print each stored quota reading as a timestamped series")
    add_common_arguments(history_parser)
    history_parser.add_argument("--provider")
    history_parser.add_argument("--account")
    history_parser.add_argument("--seat")
    history_parser.add_argument("--type", default="quota_usage", help="observation signal type (default: quota_usage)")
    history_parser.add_argument("--since", help="ISO-8601 lower bound on capture time (inclusive)")
    history_parser.add_argument("--until", help="ISO-8601 upper bound on capture time (inclusive)")

    agents_parser = subparsers.add_parser(
        "agents-status", help="report launch readiness for an explicit list of required harness@node agents"
    )
    add_common_arguments(agents_parser)
    agents_parser.add_argument(
        "--required-file", help="required-agent JSON document ({\"required\": [...]}); use '-' for stdin"
    )
    agents_parser.add_argument(
        "--agent",
        action="append",
        default=[],
        metavar="AGENT_ID=PROVIDER/SEAT",
        help="required agent mapping AGENT_ID=PROVIDER/SEAT or AGENT_ID=PROVIDER/ACCOUNT/SEAT (repeatable)",
    )
    agents_parser.add_argument("--json", action="store_true", help="emit JSON instead of a human-readable table")
    agents_parser.add_argument("--strict", action="store_true", help="exit 2 unless every required agent is launchable")

    attest_parser = subparsers.add_parser("attest", help="record a manual operator seat-state attestation")
    add_common_arguments(attest_parser)
    attest_parser.add_argument("--provider", required=True)
    attest_parser.add_argument("--account")
    attest_parser.add_argument("--seat", required=True)
    attest_parser.add_argument(
        "--signal-type",
        choices=["seat_state", "credit_balance"],
        default="seat_state",
        help="signal to attest (default: seat_state)",
    )
    attest_parser.add_argument(
        "--state", choices=["available", "constrained", "exhausted", "expired", "disabled", "unknown"]
    )
    attest_parser.add_argument("--reset-at")
    attest_parser.add_argument("--remaining", type=float, help="credit_balance: unspent credit balance")
    attest_parser.add_argument("--expires-at", help="credit_balance: ISO timestamp when unspent credits evaporate")
    attest_parser.add_argument("--pool", help="credit_balance: credit grant/wallet label")
    attest_parser.add_argument(
        "--unit", choices=["credits", "usd"], default="credits", help="credit_balance: balance unit (default: credits)"
    )
    attest_parser.add_argument("--stale-seconds", type=int, default=3600)
    attest_parser.add_argument("--reason", default="operator attestation")

    budget_parser = subparsers.add_parser(
        "attest-budget",
        help="record a manual cost_budget attestation (metered key spend vs its cap; capacity, not billing)",
    )
    add_common_arguments(budget_parser)
    budget_parser.add_argument("--provider", required=True)
    budget_parser.add_argument("--account")
    budget_parser.add_argument("--seat", required=True)
    budget_parser.add_argument("--spent", type=float, help="spend to date this period; omit when unknown")
    budget_parser.add_argument("--cap", type=float, help="budget cap for the period; omit when unknown")
    budget_parser.add_argument("--currency", default="usd", help="ISO-4217 currency (default usd)")
    budget_parser.add_argument("--reset-at", help="budget period end (RFC 3339)")
    budget_parser.add_argument("--stale-seconds", type=int, default=3600)
    budget_parser.add_argument("--reason", default="operator budget attestation")

    prune_parser = subparsers.add_parser(
        "prune", help="apply retention policy: roll up old quota series, delete expired rows"
    )
    add_common_arguments(prune_parser)
    prune_parser.add_argument("--dry-run", action="store_true", help="report what would be pruned without deleting")
    prune_parser.add_argument(
        "--export-pruned", metavar="FILE", help="write pruned observations to JSONL before deleting"
    )

    forecast_parser = subparsers.add_parser(
        "forecast", help="project burn rate and time-to-exhaustion from journaled quota series"
    )
    add_common_arguments(forecast_parser)
    forecast_parser.add_argument(
        "--emit", action="store_true", help="journal quota_forecast observations for each computed forecast"
    )

    pick_parser = subparsers.add_parser(
        "pick", help="advisory seat pick; --command prints the launch command for the top candidate"
    )
    add_common_arguments(pick_parser)
    pick_parser.add_argument("--providers", help="comma-separated provider allowlist for the pick")
    pick_parser.add_argument(
        "--workload",
        help="task class to satisfy: built-in design|build|validate|review, or a name from config workloads",
    )
    pick_parser.add_argument("--model-tier", choices=["light", "medium", "heavy"], help="minimum seat model tier")
    pick_parser.add_argument("--min-context", type=int, metavar="TOKENS", help="minimum seat context_tokens")
    pick_parser.add_argument("--features", help="comma-separated required seat features")
    pick_parser.add_argument(
        "--command",
        dest="pick_command",
        action="store_true",
        help="print the seat's partyline launch command instead of the pick document",
    )
    pick_parser.add_argument("--json", action="store_true", help="emit the full pick document as JSON")

    catalog_parser = subparsers.add_parser(
        "catalog", help="versioned model/provider/harness catalog: import, list, override, diff"
    )
    catalog_subparsers = catalog_parser.add_subparsers(dest="catalog_command", required=True)

    catalog_import = catalog_subparsers.add_parser("import", help="import a pinned catalog snapshot JSON file")
    add_common_arguments(catalog_import)
    catalog_import.add_argument("file", help="catalog import JSON file, or '-' for stdin")
    catalog_import.add_argument(
        "--adapter",
        choices=["normalized", "provider-docs", "litellm"],
        default="normalized",
        help="offline adapter for the pinned fixture shape (default: normalized)",
    )
    catalog_import.add_argument("--source-url", help="litellm adapter: pinned source URL")
    catalog_import.add_argument("--fetched-at", help="litellm adapter: pinned snapshot fetch timestamp")
    catalog_import.add_argument("--effective-date", help="litellm adapter: pricing effective date")
    catalog_import.add_argument("--json", action="store_true", help="emit the import result as JSON")

    catalog_list = catalog_subparsers.add_parser("list", help="list overlaid catalog candidates")
    add_common_arguments(catalog_list)
    catalog_list.add_argument("--snapshot", default="current", help="snapshot id or current/latest (default)")
    catalog_list.add_argument("--provider")
    catalog_list.add_argument("--harness")
    catalog_list.add_argument("--tenant", default="default")
    catalog_list.add_argument("--member", default="default")
    catalog_list.add_argument("--json", action="store_true", help="emit the full catalog list document as JSON")

    catalog_override = catalog_subparsers.add_parser("override", help="append a tenant/org catalog override JSON file")
    add_common_arguments(catalog_override)
    catalog_override.add_argument("file", help="catalog override JSON file, or '-' for stdin")
    catalog_override.add_argument("--json", action="store_true", help="emit the override result as JSON")

    catalog_diff = catalog_subparsers.add_parser("diff", help="export a raw diff between two catalog snapshots")
    add_common_arguments(catalog_diff)
    catalog_diff.add_argument("--from", dest="from_snapshot", required=True)
    catalog_diff.add_argument("--to", dest="to_snapshot", required=True)
    catalog_diff.add_argument("--json", action="store_true", help="emit the full diff document as JSON")
    preflight_parser = subparsers.add_parser(
        "preflight", help="deterministically evaluate a typed demand before dispatch"
    )
    add_common_arguments(preflight_parser)
    preflight_parser.add_argument("--demand", required=True, help="path to a metewright.demand.v1 JSON document")
    preflight_parser.add_argument(
        "--candidates", help="optional path to a JSON array of candidate identities {provider,account,seat}"
    )
    preflight_parser.add_argument("--mode", choices=["strict", "advisory"], default="strict")
    preflight_parser.add_argument("--policy", help="optional path to a JSON preflight policy object")
    preflight_parser.add_argument("--base-url", help="evaluate through a running service instead of the local store")
    preflight_parser.add_argument("--token", help="bearer token for --base-url (default: MW_READ_TOKEN)")
    preflight_parser.add_argument("--json", action="store_true", help="emit the full preflight decision as JSON")

    ship_parser = subparsers.add_parser(
        "ship", help="ship journaled observations to a central aggregation endpoint (outbox-style)"
    )
    add_common_arguments(ship_parser)
    ship_parser.add_argument(
        "--endpoint",
        action="append",
        help="sink URL; repeat for HA member failover (default: config ship.endpoints or ship.endpoint)",
    )
    ship_parser.add_argument("--batch-size", type=int, default=200)
    ship_parser.add_argument("--timeout", type=float, default=15)
    return parser


def resolve_retention(config: dict) -> dict:
    retention = config.get("retention") or {}
    env_days = os.environ.get("MW_RETENTION_DAYS")
    return {
        "observation_days": int(env_days) if env_days else int(retention.get("max_observation_age_days") or 90),
        "health_days": int(retention.get("health_days") or 7),
        "rollup_days": int(retention.get("rollup_days") or 30),
    }


def prune_audit_observation(summary: dict, policy: dict) -> dict:
    return base_observation(
        {"provider": "metewright", "seat": "collector"},
        {"type": "prune_run", "unit": None, "window": None, "facts": {"summary": summary, "policy": policy}},
        "inferred",
        "retention",
    )


def add_probe_arguments(parser):
    parser.add_argument("--provider")
    parser.add_argument("--account")
    parser.add_argument("--seat")
    parser.add_argument("--node")
    parser.add_argument("--harness")
    parser.add_argument("--stale-seconds", type=int, default=900)
    parser.add_argument("--timeout", type=float, default=10)
    # Per-agent flags are generated from the agents.json manifest (gh-65).
    for flag in CLI_FLAGS:
        parser.add_argument(
            "--" + flag["name"].replace("_", "-"),
            help=argparse.SUPPRESS if flag.get("suppress") else None,
        )


def load_config_or_exit(path):
    try:
        return load_config(path)
    except ValueError as exc:
        print(f"FAIL config: {exc}", file=sys.stderr)
        raise SystemExit(2) from exc


def probe_options(args, config: dict | None = None) -> dict:
    provider = args.provider
    if provider is None and getattr(args, "probe", None) in AGENT_BY_PROBE:
        provider = AGENT_BY_PROBE[args.probe]["provider"]
    seat = args.seat
    account = args.account
    if config and provider:
        seats = [item for item in config.get("seats", []) if item.get("provider") == provider]
        if seat is None:
            if len(seats) == 1:
                seat = seats[0]["seat"]
                if account is None:
                    account = seats[0].get("account")
        elif account is None:
            matched = [item for item in seats if item.get("seat") == seat]
            if len(matched) == 1:
                account = matched[0].get("account")
    options = {
        "provider": provider,
        "account": account,
        "seat": seat or "default",
        "node": args.node,
        "harness": args.harness,
        "stale_seconds": args.stale_seconds,
        "timeout": args.timeout,
    }
    probe_name = getattr(args, "probe", None)
    if config and provider and probe_name:
        matched = [
            item
            for item in config.get("seats", [])
            if item.get("provider") == provider
            and item.get("seat") == options["seat"]
            and (account is None or item.get("account") == account)
        ]
        if len(matched) == 1:
            for probe in matched[0].get("probes", []):
                if probe.get("name") == probe_name:
                    options.update(normalize_probe_config(probe))
    for dest in CLI_FLAG_DESTS:
        value = getattr(args, dest, None)
        if value is not None:
            options[dest] = value
    return options


def _write_health_file(path: str, document: dict) -> None:
    target = Path(path).expanduser()
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp = target.with_name(target.name + ".tmp")
    tmp.write_text(json.dumps(document, indent=2) + "\n", encoding="utf-8")
    tmp.replace(target)


def reload_config_or_keep(path, current: dict, last_error: str | None, label: str) -> tuple[dict, str | None]:
    """Reload operator config for a long-running collector.

    A torn or invalid manual edit must not kill the collector: keep the last
    valid document and log the transition rather than fabricating a seat set.
    API writes are validated before they replace the file, so the normal path
    is a clean reload.
    """
    try:
        reloaded = load_config(path)
    except ValueError as exc:
        message = str(exc)
        if message != last_error:
            log.warning("%s config reload failed; keeping last valid config: %s", label, message)
        return current, message
    if last_error is not None:
        log.info("%s config reload recovered", label)
    return reloaded, None


def run_collection(store, args, config: dict | None = None) -> dict:
    if config is None:
        config = load_config(args.config)
    return run_collection_task(store, args.probe, probe_options(args, config), resolve_alerts(config))


def write_starter_config(path, force=False):
    config_path = Path(path).expanduser()
    if config_path.exists() and not force:
        raise ValueError(f"config already exists at {config_path}; pass --force to overwrite")
    config_path.parent.mkdir(parents=True, exist_ok=True)
    config_path.write_text(json.dumps(STARTER_CONFIG, indent=2) + "\n", encoding="utf-8")
    load_config(str(config_path))
    return config_path


def run(argv=None) -> int:
    args = build_parser().parse_args(argv)
    configure_logging("DEBUG" if getattr(args, "verbose", False) else None)
    tracer = init_telemetry()
    command = args.command or "none"
    log.debug("command=%s db=%s config=%s", command, getattr(args, "db", None), getattr(args, "config", None))
    if args.command == "init":
        try:
            config_path = write_starter_config(args.config, args.force)
        except (OSError, ValueError) as exc:
            print(f"FAIL init: {exc}", file=sys.stderr)
            return 2
        print_json({"created": str(config_path), "schema_version": STARTER_CONFIG["schema_version"]})
        return 0
    config = load_config_or_exit(args.config)
    # --db overrides config store.db_path; when omitted let config/default decide.
    store = open_store(config, db_path=args.db)
    span = tracer.start_span(f"cli.{command}")
    try:
        if args.command == "serve":
            service = service_config(config)
            host = args.host or service.get("host", "127.0.0.1")
            port = args.port or service.get("port", 8780)
            security_error = service_security_error(config, host)
            if security_error:
                print(f"FAIL serve: {security_error}", file=sys.stderr)
                return 2
            serve(store, config, host, port, config_path=args.config)
            return 0
        if args.command == "status":
            print_json(status_document(store, config))
            return 0
        if args.command == "availability":
            key, identity_error = resolve_identity_key(store, config, args.provider, args.seat, args.account)
            if identity_error:
                print(f"FAIL availability: {identity_error}", file=sys.stderr)
                return 2
            provider, account, seat = key
            print_json(availability_response(store, config, provider, seat, account, utc_now()))
            return 0
        if args.command == "journal":
            print_json(store.journal())
            return 0
        if args.command == "calibrate":
            artifact = backtest(
                [entry["observation"] for entry in store.journal()], utc_now(), floor_mape=args.floor_mape
            )
            errors = validate_calibration_artifact(artifact)
            if errors:
                print(f"FAIL calibrate: artifact invalid: {errors}", file=sys.stderr)
                return 2
            if args.out:
                Path(args.out).write_text(json.dumps(artifact, indent=2) + "\n", encoding="utf-8")
            print_json(artifact)
            return 0
        if args.command == "metrics":
            if args.replay:
                try:
                    replay = json.loads(Path(args.replay).read_text(encoding="utf-8"))
                except (OSError, json.JSONDecodeError) as exc:
                    print(f"FAIL metrics: cannot load replay JSON: {exc}", file=sys.stderr)
                    return 2
                deep_validate = True  # external file: untrusted input, full schema validation
            else:
                replay = replay_from_journal(store, utc_now())
                deep_validate = False  # journal rows were schema-validated at ingest time
            try:
                print_json(compute_metrics(replay, deep_validate_observations=deep_validate))
            except ValueError as exc:
                print(f"FAIL metrics: {exc}", file=sys.stderr)
                return 2
            return 0
        if args.command == "mcp":
            http = None
            if args.http:
                host, _, port_text = args.http.rpartition(":")
                host = host or "127.0.0.1"
                try:
                    http = (host, int(port_text))
                except ValueError:
                    print("FAIL mcp: --http must be HOST:PORT", file=sys.stderr)
                    return 2
                security_error = service_security_error(config, host)
                if security_error:
                    print(f"FAIL mcp: {security_error}", file=sys.stderr)
                    return 2
            serve_mcp(store, config, http=http)
            return 0
        if args.command == "probes":
            options = probe_options(args, config)
            rows = []
            for cls in PROBES.values():
                probe = cls()
                support = support_summary(probe.name)
                rows.append(
                    {
                        "name": probe.name,
                        "version": probe.version,
                        "cost_class": probe.cost_class,
                        "support": support,
                        "support_class": support["decision_class"],
                        "verified_at": support["verified_at"],
                        "discovery": probe.discover(options),
                    }
                )
            print_json(rows)
            return 0
        if args.command == "collect":
            iterations = args.iterations if args.iterations > 0 else 10**9
            if args.from_config:
                tasks = configured_collections(config, store)
                if not tasks:
                    print("FAIL collect: no configured probes found in config", file=sys.stderr)
                    return 2
                summaries = []
                last_reload_error = None
                for index in range(iterations):
                    config, last_reload_error = reload_config_or_keep(args.config, config, last_reload_error, "collect")
                    tasks = configured_collections(config, store)
                    cycle = [
                        run_collection_task(store, task["probe"], task["options"], task.get("alerts")) for task in tasks
                    ]
                    summaries.append(cycle)
                    if index + 1 < iterations and args.interval_seconds > 0:
                        time.sleep(args.interval_seconds)
                flat = [item for cycle in summaries for item in cycle]
                print_json(cycle if len(summaries) == 1 else summaries)
                ingest_ok = all(outcome["accepted"] for item in flat for outcome in item["ingest_outcomes"])
                probes_ok = all(item["status"] == "ok" for item in flat)
                return 0 if ingest_ok and probes_ok else 2
            if not args.probe:
                print("FAIL collect: --probe is required unless --from-config is set", file=sys.stderr)
                return 2
            summaries = []
            for index in range(iterations):
                summaries.append(run_collection(store, args, config))
                if index + 1 < iterations and args.interval_seconds > 0:
                    time.sleep(args.interval_seconds)
            print_json(summaries[0] if len(summaries) == 1 else summaries)
            ingest_ok = all(outcome["accepted"] for item in summaries for outcome in item["ingest_outcomes"])
            probes_ok = all(item["status"] == "ok" for item in summaries)
            return 0 if ingest_ok and probes_ok else 2
        if args.command == "monitor":
            iterations = args.iterations if args.iterations > 0 else 10**9
            stop = threading.Event()

            def _request_stop(signum, _frame):
                log.info("monitor received signal %d; finishing in-flight probe then exiting", signum)
                stop.set()

            signal.signal(signal.SIGTERM, _request_stop)
            signal.signal(signal.SIGINT, _request_stop)
            consecutive_failures = 0
            last_success_at = None
            last_cycle = []
            index = 0
            last_prune_at = None
            last_reload_error = None
            idle_notice = False
            while index < iterations and not stop.is_set():
                config, last_reload_error = reload_config_or_keep(args.config, config, last_reload_error, "monitor")
                tasks = configured_collections(config, store)
                if tasks:
                    idle_notice = False
                elif not idle_notice:
                    log.warning("monitor has no configured/enabled probe tasks; collector is idle")
                    idle_notice = True
                last_cycle = []
                for task in tasks:
                    if stop.is_set():
                        break
                    last_cycle.append(run_collection_task(store, task["probe"], task["options"], task.get("alerts")))
                ok_count = sum(1 for item in last_cycle if item["status"] == "ok")
                if tasks:
                    consecutive_failures = 0 if ok_count else consecutive_failures + 1
                else:
                    consecutive_failures = 0
                if ok_count:
                    last_success_at = format_time(utc_now())
                index += 1
                log.info(
                    "monitor cycle %d complete: %d ok, %d error, consecutive_failure_cycles=%d",
                    index,
                    ok_count,
                    len(last_cycle) - ok_count,
                    consecutive_failures,
                )
                if args.health_file:
                    _write_health_file(
                        args.health_file,
                        {
                            "schema_version": "metewright.monitor-health.v1",
                            "cycles": index,
                            "last_cycle_at": format_time(utc_now()),
                            "last_success_at": last_success_at,
                            "consecutive_failure_cycles": consecutive_failures,
                            "probes_ok": ok_count,
                            "probes_error": len(last_cycle) - ok_count,
                            "configured_tasks": len(tasks),
                            "stopping": stop.is_set(),
                            # gh-101: ship backpressure — journal depth vs the
                            # furthest sequence any sink has consumed.
                            "ship": {
                                "journal_depth": store.observation_count(),
                                "shipped_sequence": store.ship_high_water(),
                                "backlog": max(0, store.observation_count() - store.ship_high_water()),
                            },
                        },
                    )
                if args.prune_interval_seconds > 0 and (
                    last_prune_at is None or time.monotonic() - last_prune_at >= args.prune_interval_seconds
                ):
                    policy = resolve_retention(config)
                    summary = store.prune(
                        health_days=policy["health_days"],
                        observation_days=policy["observation_days"],
                        rollup_days=policy["rollup_days"],
                    )
                    last_prune_at = time.monotonic()
                    if summary["health_deleted"] or summary["observations_deleted"] or summary["rollups_written"]:
                        ingest_validated(store, prune_audit_observation(summary, policy))
                        log.info(
                            "monitor prune: %d health, %d observations deleted, %d rollups written",
                            summary["health_deleted"],
                            summary["observations_deleted"],
                            summary["rollups_written"],
                        )
                if index < iterations and not stop.is_set() and args.interval_seconds > 0:
                    delay = args.interval_seconds * min(2**consecutive_failures, 16)
                    if consecutive_failures:
                        log.warning(
                            "monitor backing off %.0fs after %d consecutive failed cycle(s)",
                            delay,
                            consecutive_failures,
                        )
                    stop.wait(delay)
            if args.collect_only:
                print_json(last_cycle)
            else:
                print_json({"collections": last_cycle, "status": status_document(store, config)})
            ingest_ok = all(outcome["accepted"] for item in last_cycle for outcome in item["ingest_outcomes"])
            probes_ok = all(item["status"] == "ok" for item in last_cycle)
            if stop.is_set():
                log.info("monitor drained on signal after %d cycle(s)", index)
                return 0
            return 0 if ingest_ok and probes_ok else 2
        if args.command == "canary":
            tasks = configured_collections(config, store)
            if args.probe:
                tasks = [task for task in tasks if task["probe"] == args.probe]
            if not tasks:
                print("FAIL canary: no configured probes found", file=sys.stderr)
                return 2
            results = []
            any_error = False
            for task in tasks:
                probe = PROBES[task["probe"]]()
                options = task["options"]
                if probe.canary_args is None:
                    results.append(
                        {"probe": probe.name, "status": "skipped", "detail": probe.canary_unsupported_reason}
                    )
                    continue
                if probe.canary_billing and not options.get("canary"):
                    results.append(
                        {
                            "probe": probe.name,
                            "status": "skipped",
                            "detail": "per-request billing canary requires 'canary': true in probe options",
                        }
                    )
                    continue
                try:
                    cap = int(options.get("canary_max_calls_per_day") or args.max_per_day)
                except (TypeError, ValueError):
                    cap = args.max_per_day
                recent = store.count_canary_observations(
                    options.get("provider"), options.get("account"), options.get("seat")
                )
                if recent >= cap:
                    results.append(
                        {
                            "probe": probe.name,
                            "status": "skipped",
                            "detail": f"daily canary budget reached ({recent}/{cap} in 24h)",
                        }
                    )
                    continue
                outcome = run_collection_task(store, task["probe"], options, task.get("alerts"), method="canary")
                any_error = any_error or outcome["status"] == "error"
                results.append(outcome)
            print_json(results)
            return 2 if any_error else 0

        if args.command == "quotas":
            if not args.no_collect:
                tasks = configured_collections(config, store)
                if not tasks:
                    print(
                        "FAIL quotas: no configured probes found in config "
                        "(use --no-collect to display existing journal)",
                        file=sys.stderr,
                    )
                    return 2
                last_cycle = [
                    run_collection_task(store, task["probe"], task["options"], task.get("alerts")) for task in tasks
                ]
            else:
                last_cycle = []
            document = quotas_document(store, config)
            if args.json:
                print_json({"collections": last_cycle, "quotas": document})
            else:
                if last_cycle:
                    failures = [
                        f"{item['provider']}/{item.get('account') or '-'}/{item['seat']}"
                        for item in last_cycle
                        if item["status"] != "ok"
                    ]
                    if failures:
                        print(f"WARN collect failed for: {', '.join(failures)}")
                print_quotas(document)
            ingest_ok = all(outcome["accepted"] for item in last_cycle for outcome in item["ingest_outcomes"])
            probes_ok = all(item["status"] == "ok" for item in last_cycle)
            return 0 if ingest_ok and probes_ok else 2
        if args.command == "history":
            try:
                document = _history_readings(
                    store,
                    provider=args.provider,
                    account=args.account,
                    seat=args.seat,
                    signal_type=args.type,
                    since=args.since,
                    until=args.until,
                )
            except ValueError as exc:
                print(f"FAIL history: {exc}", file=sys.stderr)
                return 2
            print_json(document)
            return 0
        if args.command == "agents-status":
            items = []
            if args.required_file:
                try:
                    loaded = load_required_file(args.required_file)
                except (OSError, ValueError) as exc:
                    print(f"FAIL agents-status: cannot load required file: {exc}", file=sys.stderr)
                    return 2
                if isinstance(loaded, list):
                    items.extend(loaded)
                elif isinstance(loaded, dict):
                    value = loaded.get("required", loaded.get("agents", []))
                    if not isinstance(value, list):
                        print("FAIL agents-status: required file must contain a 'required' array", file=sys.stderr)
                        return 2
                    items.extend(value)
                else:
                    print("FAIL agents-status: required file must be an object or array", file=sys.stderr)
                    return 2
            try:
                items.extend(parse_agent_arg(value) for value in args.agent)
            except ValueError as exc:
                print(f"FAIL agents-status: {exc}", file=sys.stderr)
                return 2
            if not items:
                print("FAIL agents-status: provide --required-file and/or --agent", file=sys.stderr)
                return 2
            try:
                document = agents_status_document(store, config, {"required": items})
            except ValueError as exc:
                print(f"FAIL agents-status: {exc}", file=sys.stderr)
                return 2
            if args.json:
                print_json(document)
            else:
                print_agents_status(document)
            if args.strict and not all(agent["launchable"] for agent in document["agents"]):
                return 2
            return 0
        if args.command == "attest":
            options = {
                "provider": args.provider,
                "account": args.account,
                "seat": args.seat,
                "node": None,
                "harness": None,
                "stale_seconds": args.stale_seconds,
            }
            if args.signal_type == "seat_state":
                if args.state is None:
                    print("FAIL attest: --state is required for --signal-type seat_state", file=sys.stderr)
                    return 2
                signal_doc = {
                    "type": "seat_state",
                    "unit": None,
                    "window": None,
                    "facts": {"state": args.state, "reset_at": args.reset_at, "reason": args.reason},
                }
            else:
                if args.remaining is None:
                    print("FAIL attest: --remaining is required for --signal-type credit_balance", file=sys.stderr)
                    return 2
                signal_doc = {
                    "type": "credit_balance",
                    "unit": args.unit,
                    "window": {"kind": "unknown", "duration": None},
                    "facts": {
                        "remaining": args.remaining,
                        "expires_at": args.expires_at,
                        "pool": args.pool,
                        "reason": args.reason,
                    },
                }
            observation = base_observation(options, signal_doc, "manual", "operator-cli")
            outcome = ingest_validated(store, observation)
            print_json(outcome)
            return 0 if outcome["accepted"] else 2
        if args.command == "attest-budget":
            options = {
                "provider": args.provider,
                "account": args.account,
                "seat": args.seat,
                "node": None,
                "harness": None,
                "stale_seconds": args.stale_seconds,
            }
            observation = base_observation(
                options,
                {
                    "type": "cost_budget",
                    "unit": args.currency.lower(),
                    "window": {"kind": "billing_period", "duration": None},
                    "facts": {
                        "spent": args.spent,
                        "cap": args.cap,
                        "reset_at": args.reset_at,
                        "currency": args.currency.upper(),
                        "reason": args.reason,
                    },
                },
                "manual",
                "operator-cli",
            )
            outcome = ingest_validated(store, observation)
            print_json(outcome)
            return 0 if outcome["accepted"] else 2
        if args.command == "ingest":
            try:
                raw = sys.stdin.read() if args.file == "-" else Path(args.file).read_text(encoding="utf-8")
                observation = json.loads(raw)
            except (OSError, json.JSONDecodeError) as exc:
                print(f"FAIL ingest: cannot load observation JSON: {exc}", file=sys.stderr)
                return 2
            observation = sanitize_observation(observation)
            errors = validate_observation(observation)
            if errors:
                for error in errors:
                    print(f"FAIL ingest: {error}", file=sys.stderr)
                return 2
            try:
                result = store.ingest(observation)
            except IdempotencyConflictError as exc:
                print(f"FAIL ingest: {exc}", file=sys.stderr)
                return 2
            print_json({"status": "duplicate" if result["duplicate"] else "ingested", **result})
            return 0
        if args.command == "prune":
            policy = resolve_retention(config)
            summary = store.prune(
                health_days=policy["health_days"],
                observation_days=policy["observation_days"],
                rollup_days=policy["rollup_days"],
                dry_run=args.dry_run,
                export_path=args.export_pruned,
            )
            if not args.dry_run and (
                summary["health_deleted"] or summary["observations_deleted"] or summary["rollups_written"]
            ):
                audit = ingest_validated(store, prune_audit_observation(summary, policy))
                summary["audit"] = "journaled" if audit["accepted"] else "rejected"
            print_json({"policy": policy, **summary})
            return 0
        if args.command == "forecast":
            from metewright.forecast import (
                compute_forecast,
                credit_forecast,
                forecast_observation,
                forecast_series,
                series_window_key,
            )

            identities = sorted(
                store.seat_observations(),
                key=lambda key: (key[0], "" if key[1] is None else key[1], key[2]),
            )
            forecasts = []
            for provider, account, seat in identities:
                observations = store.observations_for_identity(provider, account, seat)
                for series in forecast_series(observations):
                    key = series_window_key(series)
                    result = compute_forecast(series)
                    forecasts.append(
                        {
                            "provider": provider,
                            "account": account,
                            "seat": seat,
                            **(
                                {"signal_type": series[0]["signal"]["type"]}
                                if series[0]["signal"]["type"] != "quota_usage"
                                else {}
                            ),
                            "window": {
                                "unit": key[0],
                                "kind": key[1],
                                "duration": key[2],
                                **({"label": key[3]} if len(key) > 3 else {}),
                            },
                            **result,
                        }
                    )
                    if args.emit:
                        ingest_validated(
                            store,
                            forecast_observation({"provider": provider, "account": account, "seat": seat}, key, result),
                        )
                for credit in credit_forecast(observations):
                    forecasts.append(
                        {
                            "provider": provider,
                            "account": account,
                            "seat": seat,
                            "window": {"unit": credit.get("unit"), "kind": "credit_expiry", "duration": None},
                            **credit,
                        }
                    )
            print_json(forecasts)
            return 0
        if args.command == "pick":
            request = {}
            if args.providers:
                providers = [item.strip() for item in args.providers.split(",") if item.strip()]
                request["constraints"] = {"providers": providers}
            requirements = {}
            if args.workload:
                named = config.get("workloads") or {}
                if args.workload in named:
                    requirements = dict(named[args.workload])
                elif args.workload in DEFAULT_WORKLOAD_REQUIREMENTS:
                    requirements = dict(DEFAULT_WORKLOAD_REQUIREMENTS[args.workload])
                else:
                    known = sorted(set(DEFAULT_WORKLOAD_REQUIREMENTS) | set(named))
                    print(
                        f"FAIL pick: unknown workload {args.workload!r}; known: {', '.join(known)}",
                        file=sys.stderr,
                    )
                    return 2
            if args.model_tier:
                requirements["model_tier"] = args.model_tier
            if args.min_context is not None:
                requirements["min_context_tokens"] = args.min_context
            if args.features:
                requirements["features"] = [item.strip() for item in args.features.split(",") if item.strip()]
            if requirements:
                request["requirements"] = requirements
            document = pick_document(store, config, request, utc_now())
            if args.pick_command:
                if not document["candidates"]:
                    print(
                        f"FAIL pick: no eligible candidates{_pick_exclusion_summary(document)}",
                        file=sys.stderr,
                    )
                    return 2
                top = document["candidates"][0]
                partyline = top.get("partyline") or {}
                command = partyline.get("command")
                if not command:
                    ident = top["identity"]
                    print(
                        "FAIL pick --command: seat "
                        f"{ident['provider']}/{ident.get('account') or 'default'}/{ident['seat']}"
                        " has no partyline.command configured",
                        file=sys.stderr,
                    )
                    return 2
                args_part = " ".join(shlex.quote(arg) for arg in partyline.get("unrestricted_args") or [])
                print(f"{command} {args_part}".rstrip())
                return 0
            if args.json:
                print_json(document)
                return 0
            for candidate in document["candidates"]:
                ident = candidate["identity"]
                partyline = candidate.get("partyline") or {}
                command = (
                    " ".join(
                        [partyline["command"]] + [shlex.quote(arg) for arg in partyline.get("unrestricted_args") or []]
                    )
                    if partyline.get("command")
                    else "-"
                )
                print(
                    f"{candidate['rank']}. {ident['provider']}/{ident.get('account') or 'default'}/{ident['seat']}"
                    f" score={candidate['score']} state={candidate['facts']['state']} command={command}"
                )
            if not document["candidates"]:
                print(f"no eligible candidates{_pick_exclusion_summary(document)}")
            return 0
        if args.command == "catalog":
            from metewright.api import (
                append_catalog_override_document,
                catalog_candidates_response,
                catalog_diff_response,
                import_catalog_document,
            )
            from metewright.model_catalog import adapt_litellm_cost_map, adapt_provider_docs

            def read_json_document(path):
                text = sys.stdin.read() if path == "-" else Path(path).read_text(encoding="utf-8")
                return json.loads(text)

            if args.catalog_command == "import":
                try:
                    payload = read_json_document(args.file)
                except (OSError, json.JSONDecodeError) as exc:
                    print(f"FAIL catalog import: {exc}", file=sys.stderr)
                    return 2
                if args.adapter == "provider-docs":
                    payload = adapt_provider_docs(payload)
                elif args.adapter == "litellm":
                    missing = [
                        name
                        for name, value in (
                            ("--source-url", args.source_url),
                            ("--fetched-at", args.fetched_at),
                            ("--effective-date", args.effective_date),
                        )
                        if not value
                    ]
                    if missing:
                        print(f"FAIL catalog import: litellm adapter requires {', '.join(missing)}", file=sys.stderr)
                        return 2
                    payload = adapt_litellm_cost_map(
                        payload,
                        source_url=args.source_url,
                        fetched_at=args.fetched_at,
                        effective_date=args.effective_date,
                    )
                response, status_code, error = import_catalog_document(store, payload)
                if error is not None:
                    print_json(error)
                    return 2
                if args.json:
                    print_json(response)
                else:
                    state = "duplicate" if response.get("duplicate") else "imported"
                    print(f"{state} {response['snapshot_id']} candidates={response['candidate_count']}")
                return 0 if status_code in {200, 201} else 2
            if args.catalog_command == "list":
                response, status_code, error = catalog_candidates_response(
                    store,
                    args.tenant,
                    snapshot_value=args.snapshot,
                    member_id=args.member,
                    provider=args.provider,
                    harness=args.harness,
                )
                if error is not None:
                    print_json(error)
                    return 2
                if args.json:
                    print_json(response)
                else:
                    print(f"catalog snapshot {response.get('snapshot_id') or '(none)'}")
                    for row in response.get("candidates", []):
                        price = (row.get("pricing") or {}).get("input_usd_per_mtok") or {}
                        price_text = "unknown" if price.get("status") == "unknown" else str(price.get("value"))
                        print(
                            f"{row['provider']}/{row['route']}/{row['model']['id']} harness={row['harness']['id']} "
                            f"access={row['accessibility']['status']} price_in={price_text} "
                            f"lifecycle={row.get('lifecycle')} offerable={row.get('offerable')}"
                        )
                return 0
            if args.catalog_command == "override":
                try:
                    payload = read_json_document(args.file)
                except (OSError, json.JSONDecodeError) as exc:
                    print(f"FAIL catalog override: {exc}", file=sys.stderr)
                    return 2
                response, status_code, error = append_catalog_override_document(store, payload)
                if error is not None:
                    print_json(error)
                    return 2
                if args.json:
                    print_json(response)
                else:
                    print(f"override sequence={response.get('sequence')} candidate={response.get('candidate_key')}")
                return 0 if status_code == 201 else 2
            if args.catalog_command == "diff":
                response, status_code, error = catalog_diff_response(store, args.from_snapshot, args.to_snapshot)
                if error is not None:
                    print_json(error)
                    return 2
                if args.json:
                    print_json(response)
                else:
                    summary = response.get("summary", {})
                    print(
                        f"catalog diff {response['from_snapshot']} -> {response['to_snapshot']}: "
                        f"added={summary.get('added', 0)} removed={summary.get('removed', 0)} "
                        f"changed={summary.get('changed', 0)}"
                    )
                return 0
            raise AssertionError(f"unhandled catalog command {args.catalog_command}")
        if args.command == "preflight":
            try:
                demand = json.loads(Path(args.demand).expanduser().read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError) as exc:
                print(f"FAIL preflight: cannot read demand JSON: {exc}", file=sys.stderr)
                return 4
            candidates = None
            if args.candidates:
                try:
                    candidates = json.loads(Path(args.candidates).expanduser().read_text(encoding="utf-8"))
                except (OSError, json.JSONDecodeError) as exc:
                    print(f"FAIL preflight: cannot read candidates JSON: {exc}", file=sys.stderr)
                    return 4
            request = {
                "schema_version": "metewright.preflight-request.v1",
                "mode": args.mode,
                "demand": demand,
            }
            if candidates is not None:
                request["candidates"] = candidates
            if args.policy:
                try:
                    request["policy"] = json.loads(Path(args.policy).expanduser().read_text(encoding="utf-8"))
                except (OSError, json.JSONDecodeError) as exc:
                    print(f"FAIL preflight: cannot read policy JSON: {exc}", file=sys.stderr)
                    return 4
            errors = validate_preflight_request(request)
            if errors:
                print_json({"error": "invalid_preflight_request", "details": errors})
                return 4
            if args.base_url:
                token = args.token or os.environ.get("MW_READ_TOKEN")
                headers = {"Content-Type": "application/json"}
                if token:
                    headers["Authorization"] = f"Bearer {token}"
                http_request = urllib.request.Request(
                    args.base_url.rstrip("/") + "/v1/preflight",
                    data=json.dumps(request).encode("utf-8"),
                    headers=headers,
                    method="POST",
                )
                try:
                    with urllib.request.urlopen(http_request, timeout=10) as response:
                        document = json.loads(response.read().decode("utf-8"))
                except urllib.error.HTTPError as exc:
                    try:
                        body = json.loads(exc.read().decode("utf-8"))
                    except (json.JSONDecodeError, UnicodeDecodeError):
                        body = {"error": f"http_{exc.code}"}
                    if exc.code == 422:
                        print_json(body)
                        return 4
                    print(f"FAIL preflight: service returned HTTP {exc.code}: {body}", file=sys.stderr)
                    return 5
                except (urllib.error.URLError, OSError, TimeoutError, json.JSONDecodeError) as exc:
                    print(f"FAIL preflight: service request failed: {exc}", file=sys.stderr)
                    return 5
            else:
                document = preflight_document(store, config, request, utc_now())
            if args.json:
                print_json(document)
            else:
                print(
                    f"{document['outcome']} {document['decision_id']} "
                    f"({document['summary']['available_count']}/{document['summary']['candidate_count']} available)"
                )
                for candidate in document["candidates"]:
                    ident = candidate["identity"]
                    rank = f"#{candidate['rank']} " if candidate.get("rank") else ""
                    print(
                        f"{rank}{ident['provider']}/{ident.get('account') or 'default'}/{ident['seat']}"
                        f" {candidate['outcome']} reasons={','.join(candidate.get('reason_codes') or [])}"
                    )
            if document.get("outcome") == "AVAILABLE":
                return 0
            if args.mode == "strict" and any(
                candidate.get("outcome") == "UNKNOWN" for candidate in document.get("candidates", [])
            ):
                return 3
            return 2
        if args.command == "ship":
            from metewright.ship import ship_observations

            ship_cfg = config.get("ship") or {}
            endpoints = (
                args.endpoint
                or ship_cfg.get("endpoints")
                or ([ship_cfg["endpoint"]] if ship_cfg.get("endpoint") else [])
            )
            if not endpoints:
                print(
                    "FAIL ship: no endpoint — pass --endpoint or set ship.endpoints/ship.endpoint in config",
                    file=sys.stderr,
                )
                return 2
            token = os.environ.get("MW_SHIP_TOKEN") or ship_cfg.get("token")
            summary = ship_observations(store, endpoints, batch_size=args.batch_size, timeout=args.timeout, token=token)
            print_json(summary)
            return 0 if summary["status"] == "ok" else 2
        raise AssertionError(f"unhandled command {args.command}")
    except KeyboardInterrupt:
        log.info("interrupted")
        return 130
    finally:
        span.end()
        store.close()


def main():
    raise SystemExit(run())


if __name__ == "__main__":
    main()
