import argparse
import json
import logging
import os
import signal
import sys
import threading
import time
from importlib.metadata import version
from pathlib import Path

from metewright.agents import (
    agents_status_document,
    load_required_file,
    parse_agent_arg,
    print_agents_status,
)
from metewright.alerts import emit_alerts, resolve_alerts, retry_pending_alerts
from metewright.api import availability_response, resolve_identity_key
from metewright.config import load_config, normalize_probe_config
from metewright.derive import format_time, utc_now
from metewright.ingest import ingest_validated
from metewright.mcp import parse_http_bind, serve_mcp, serve_mcp_http
from metewright.metrics import compute_metrics, replay_from_journal
from metewright.probes import PROBES, ProbeResult, base_observation, failure_observation, health_observation
from metewright.registry import AGENT_BY_PROBE, CLI_FLAG_DESTS, CLI_FLAGS
from metewright.security import redact_text, sanitize_observation, service_config, service_security_error
from metewright.server import serve
from metewright.service import status_document
from metewright.store import IdempotencyConflictError, open_store
from metewright.telemetry import configure_logging, init_telemetry, span_status
from metewright.validation import validate_observation

log = logging.getLogger(__name__)

DEFAULT_DB = "~/.metewright/metewright.db"
DEFAULT_CONFIG = "~/.metewright/config.json"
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


def print_json(document):
    print(json.dumps(document, indent=2))


def _window_label(signal):
    window = signal.get("window") or {}
    facts = signal.get("facts", {})
    duration = window.get("duration") or window.get("kind") or "-"
    kind = facts.get("limit_kind") or facts.get("model")
    return f"{duration}/{kind}" if kind else str(duration)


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
                "unit": signal.get("unit"),
                "window": signal.get("window"),
                "window_label": _window_label(signal),
                "used": facts.get("used"),
                "limit": facts.get("limit"),
                "reset_at": facts.get("reset_at"),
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


def _quota_lines(store, config):
    from metewright.derive import latest_capacity_signals

    status = status_document(store, config)
    lines = []
    for seat in status["seats"]:
        ident = seat["identity"]
        label = "/".join([x for x in [ident.get("provider"), ident.get("account"), ident.get("seat")] if x])
        obs = store.observations_for_identity(ident["provider"], ident.get("account"), ident["seat"])
        signals = latest_capacity_signals(obs)
        quotas = [s for s in signals if s["signal"]["type"] == "quota_usage"]
        freshness = seat.get("freshness", {})
        fresh = "fresh" if freshness.get("fresh") else ("stale" if freshness.get("stale") else "unknown")
        availability = seat.get("availability") or {}
        avail = availability.get("at") or availability.get("basis") or "-"

        if quotas:
            for quota in quotas:
                facts = quota["signal"].get("facts", {})
                used = facts.get("used")
                limit = facts.get("limit")
                unit = quota["signal"].get("unit") or facts.get("unit") or ""
                pct = ""
                if isinstance(used, (int, float)) and isinstance(limit, (int, float)) and limit:
                    remaining = facts.get("remaining")
                    if not isinstance(remaining, (int, float)):
                        remaining = limit - used
                    rem_str = f"{remaining:,.0f}" if abs(remaining) >= 1000 else f"{remaining:g}"
                    left = f", {rem_str} left" if unit != "percent" else ""
                    pct = f" ({(used / limit) * 100:.0f}% used{left})"
                quota_str = f"{used}/{limit} {unit}{pct}".strip()
                reset = facts.get("reset_at") or seat.get("reset_at") or "-"
                lines.append(
                    {
                        "seat": label,
                        "state": seat.get("state"),
                        "window": _window_label(quota["signal"]),
                        "quota": quota_str,
                        "reset_at": reset,
                        "avail": avail,
                        "freshness": fresh,
                        "observations": seat.get("observation_count", 0),
                    }
                )
        else:
            lines.append(
                {
                    "seat": label,
                    "state": seat.get("state"),
                    "window": "-",
                    "quota": "-",
                    "reset_at": seat.get("reset_at") or "-",
                    "avail": avail,
                    "freshness": fresh,
                    "observations": seat.get("observation_count", 0),
                }
            )
    return {
        "schema_version": "metewright.quotas.v1",
        "generated_at": status["generated_at"],
        "seats": lines,
        "status": status,
    }


def print_quotas(document):
    print(f"Metewright quotas @ {document['generated_at']}")
    if not document["seats"]:
        print("(no seats configured/observed)")
        return
    header = f"{'SEAT':<40} {'STATE':<12} {'WINDOW':<22} {'QUOTA':<28} {'RESET':<26} {'AVAIL':<26} FRESH"
    print(header)
    print("-" * len(header))
    for row in document["seats"]:
        print(
            f"{row['seat']:<40} {str(row['state']):<12} {str(row.get('window', '-')):<22} {str(row['quota']):<28} "
            f"{str(row['reset_at']):<26} {str(row.get('avail', '-')):<26} {row['freshness']}"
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

    mcp_parser = subparsers.add_parser(
        "mcp", help="serve the MCP stdio tool surface (or streamable HTTP with --http HOST:PORT)"
    )
    add_common_arguments(mcp_parser)
    mcp_parser.add_argument(
        "--http",
        metavar="HOST:PORT",
        help="serve MCP over streamable HTTP at http://HOST:PORT/mcp instead of stdio",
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
        "--state", choices=["available", "constrained", "exhausted", "expired", "disabled", "unknown"], required=True
    )
    attest_parser.add_argument("--reset-at")
    attest_parser.add_argument("--stale-seconds", type=int, default=3600)
    attest_parser.add_argument("--reason", default="operator attestation")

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


def configured_collections(config: dict) -> list[dict]:
    tasks = []
    for seat in config.get("seats", []):
        for probe in seat.get("probes", []):
            options = {
                "provider": seat["provider"],
                "account": seat.get("account"),
                "seat": seat["seat"],
                "node": seat.get("node"),
                "harness": seat.get("harness"),
                "stale_seconds": probe.get("stale_seconds") or 900,
                "timeout": probe.get("timeout") or 10,
            }
            options.update(normalize_probe_config(probe))
            options.setdefault("node", seat.get("node"))
            options.setdefault("harness", seat.get("harness"))
            tasks.append(
                {"probe": probe["name"], "options": options, "seat": seat, "alerts": resolve_alerts(config, seat)}
            )
    return tasks


def _write_health_file(path: str, document: dict) -> None:
    target = Path(path).expanduser()
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp = target.with_name(target.name + ".tmp")
    tmp.write_text(json.dumps(document, indent=2) + "\n", encoding="utf-8")
    tmp.replace(target)


def _emit_alert_observation(store, options: dict, signal: dict, source: str) -> None:
    outcome = ingest_validated(store, base_observation(options, signal, "inferred", source))
    if not outcome["accepted"]:
        log.warning("alert_emit observation rejected: %s", outcome)


def run_collection_task(
    store, probe_name: str, options: dict, alerts: dict | None = None, method: str = "collect"
) -> dict:
    tracer = init_telemetry()
    probe_class = PROBES[probe_name]
    probe = probe_class()
    agent = AGENT_BY_PROBE.get(probe_name) or {}
    if not options.get("provider") or options.get("provider") == "unknown":
        options = {**options, "provider": agent.get("provider")}
    if not options.get("harness"):
        options = {**options, "harness": agent.get("harness")}
    with tracer.start_as_current_span("probe.collect") as span:
        span.set_attributes(
            {
                "probe.name": probe.name,
                "probe.method": method,
                "provider": str(options.get("provider") or ""),
                "account": str(options.get("account") or ""),
                "seat": str(options.get("seat") or ""),
                "node": str(options.get("node") or ""),
            }
        )
        try:
            discovery = probe.discover(options)
        except Exception as exc:
            span.record_exception(exc)
            log.exception("probe %s discover raised", probe.name)
            discovery = {"available": False, "detail": f"discover crashed: {exc}"}
        span.set_attribute("discovery.available", bool(discovery["available"]))
        log.info(
            "probe %s discovery available=%s detail=%s", probe.name, discovery["available"], discovery.get("detail")
        )
        if not discovery["available"]:
            log.warning("probe %s unavailable: %s", probe.name, discovery["detail"])
            result = ProbeResult(
                [failure_observation(options, probe.name, "misconfigured", discovery["detail"])],
                "error",
                "misconfigured",
                discovery["detail"],
                0,
            )
        else:
            try:
                result = probe.canary(options) if method == "canary" else probe.collect(options)
            except Exception as exc:
                span.record_exception(exc)
                log.exception("probe %s collect raised", probe.name)
                result = ProbeResult(
                    [failure_observation(options, probe.name, "unknown", str(exc))],
                    "error",
                    "unknown",
                    str(exc),
                    0,
                )
        span.set_attributes(
            {
                "probe.status": result.status,
                "probe.error_class": result.error_class or "",
                "observations.seen": len(result.observations),
            }
        )
        span_status(span, result.status, result.error_class)
        emitted_alerts = []
        if alerts is not None:
            emitted_alerts = emit_alerts(store, options, result.observations, alerts, _emit_alert_observation)
        if result.status != "ok":
            log.warning(
                "probe %s finished status=%s error_class=%s detail=%s",
                probe.name,
                result.status,
                result.error_class,
                redact_text(str(result.detail))[:200] if result.detail else "",
            )
        else:
            log.info("probe %s ok observations=%d method=%s", probe.name, len(result.observations), result.detail)
    outcomes = []
    rejected = 0
    try:
        for observation in [*result.observations, health_observation(options, probe, result)]:
            outcome = ingest_validated(store, observation)
            if not outcome["accepted"]:
                rejected += 1
                log.warning("ingest rejected observation for probe %s: %s", probe.name, outcome)
            outcomes.append(outcome)
    except Exception as exc:
        log.exception("probe %s post-collect ingest/health path raised", probe.name)
        outcomes.append({"accepted": False, "error": f"{type(exc).__name__}: {exc}"})
        rejected += 1
    if alerts is not None:
        still_pending = retry_pending_alerts(store, alerts)
        if still_pending:
            log.warning("probe %s: %d alert delivery(ies) still pending", probe.name, still_pending)
    if rejected:
        log.warning("probe %s: %d observation(s) rejected on ingest", probe.name, rejected)
    safe_discovery = dict(discovery)
    if safe_discovery.get("detail"):
        safe_discovery["detail"] = redact_text(str(safe_discovery["detail"]))
    return {
        "probe": probe.name,
        "probe_version": probe.version,
        "provider": options.get("provider"),
        "account": options.get("account"),
        "seat": options.get("seat"),
        "discovery": safe_discovery,
        "status": result.status,
        "error_class": result.error_class,
        "detail": redact_text(result.detail) if result.detail else result.detail,
        "observations_seen": len(result.observations),
        "ingest_outcomes": outcomes,
        "alerts": emitted_alerts,
    }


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
            serve(store, config, host, port)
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
        if args.command == "metrics":
            if args.replay:
                try:
                    replay = json.loads(Path(args.replay).read_text(encoding="utf-8"))
                except (OSError, json.JSONDecodeError) as exc:
                    print(f"FAIL metrics: cannot load replay JSON: {exc}", file=sys.stderr)
                    return 2
            else:
                replay = replay_from_journal(
                    [entry["observation"] for entry in store.journal()],
                    utc_now(),
                )
            try:
                print_json(compute_metrics(replay))
            except ValueError as exc:
                print(f"FAIL metrics: {exc}", file=sys.stderr)
                return 2
            return 0
        if args.command == "mcp":
            if args.http:
                try:
                    host, port = parse_http_bind(args.http)
                except ValueError as exc:
                    print(f"FAIL mcp: {exc}", file=sys.stderr)
                    return 2
                security_error = service_security_error(config, host)
                if security_error:
                    print(f"FAIL mcp: {security_error}", file=sys.stderr)
                    return 2
                serve_mcp_http(store, config, host, port)
                return 0
            serve_mcp(store, config)
            return 0
        if args.command == "probes":
            options = probe_options(args, config)
            print_json(
                [
                    {
                        "name": cls().name,
                        "version": cls().version,
                        "cost_class": cls().cost_class,
                        "discovery": cls().discover(options),
                    }
                    for cls in PROBES.values()
                ]
            )
            return 0
        if args.command == "collect":
            iterations = args.iterations if args.iterations > 0 else 10**9
            if args.from_config:
                tasks = configured_collections(config)
                if not tasks:
                    print("FAIL collect: no configured probes found in config", file=sys.stderr)
                    return 2
                summaries = []
                for index in range(iterations):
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
            tasks = configured_collections(config)
            if not tasks:
                print("FAIL monitor: no configured probes found in config", file=sys.stderr)
                return 2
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
            while index < iterations and not stop.is_set():
                last_cycle = []
                for task in tasks:
                    if stop.is_set():
                        break
                    last_cycle.append(run_collection_task(store, task["probe"], task["options"], task.get("alerts")))
                ok_count = sum(1 for item in last_cycle if item["status"] == "ok")
                consecutive_failures = 0 if ok_count else consecutive_failures + 1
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
            tasks = configured_collections(config)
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
                tasks = configured_collections(config)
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
            document = _quota_lines(store, config)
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
            observation = base_observation(
                options,
                {
                    "type": "seat_state",
                    "unit": None,
                    "window": None,
                    "facts": {"state": args.state, "reset_at": args.reset_at, "reason": args.reason},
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
            from metewright.forecast import compute_forecast, forecast_observation, forecast_series, series_window_key

            identities = sorted(store.seat_observations())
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
                            "window": {"unit": key[0], "kind": key[1], "duration": key[2]},
                            **result,
                        }
                    )
                    if args.emit:
                        ingest_validated(
                            store,
                            forecast_observation({"provider": provider, "account": account, "seat": seat}, key, result),
                        )
            print_json(forecasts)
            return 0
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
