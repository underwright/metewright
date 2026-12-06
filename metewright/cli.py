import argparse
import json
import sys
import time
from importlib.metadata import version
from pathlib import Path

from metewright.agents import (
    agents_status_document,
    load_required_file,
    parse_agent_arg,
    print_agents_status,
)
from metewright.api import availability_response, resolve_identity_key
from metewright.config import load_config, normalize_probe_config
from metewright.derive import format_time, utc_now
from metewright.ingest import ingest_validated
from metewright.mcp import serve_mcp
from metewright.metrics import compute_metrics, replay_from_journal
from metewright.probes import PROBES, ProbeResult, base_observation, failure_observation, health_observation
from metewright.security import redact_text, sanitize_observation, service_config, service_security_error
from metewright.server import serve
from metewright.service import status_document
from metewright.store import IdempotencyConflictError, open_store
from metewright.validation import validate_observation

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
    facts = signal.get("facts", {})
    window = signal.get("window") or {}
    return str(facts.get("limit_kind") or facts.get("model") or window.get("duration") or window.get("kind") or "quota")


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
        if quotas:
            for quota in quotas:
                facts = quota["signal"].get("facts", {})
                used = facts.get("used")
                limit = facts.get("limit")
                unit = quota["signal"].get("unit") or facts.get("unit") or ""
                pct = ""
                if isinstance(used, (int, float)) and isinstance(limit, (int, float)) and limit:
                    pct = f" ({(used / limit) * 100:.0f}% used)"
                quota_str = f"{used}/{limit} {unit}{pct}".strip()
                reset = facts.get("reset_at") or seat.get("reset_at") or "-"
                window_label = _window_label(quota["signal"])
                lines.append(
                    {
                        "seat": label,
                        "window": str(window_label),
                        "state": seat.get("state"),
                        "quota": quota_str,
                        "reset_at": reset,
                        "freshness": fresh,
                        "observations": seat.get("observation_count", 0),
                    }
                )
        else:
            lines.append(
                {
                    "seat": label,
                    "window": "-",
                    "state": seat.get("state"),
                    "quota": "-",
                    "reset_at": seat.get("reset_at") or "-",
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
    header = f"{'SEAT':<40} {'WINDOW':<16} {'STATE':<12} {'QUOTA':<28} {'RESET':<26} FRESH"
    print(header)
    print("-" * len(header))
    for row in document["seats"]:
        print(
            f"{row['seat']:<40} {str(row.get('window', '-')):<16} {str(row['state']):<12} "
            f"{str(row['quota']):<28} {str(row['reset_at']):<26} {row['freshness']}"
        )


def add_common_arguments(parser):
    parser.add_argument(
        "--db",
        default=None,
        help=f"Store database path (default: {DEFAULT_DB}; config store.db_path may override when omitted)",
    )
    parser.add_argument(
        "--config", default=DEFAULT_CONFIG, help=f"metewright.config.v1 JSON file (default: {DEFAULT_CONFIG})"
    )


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

    mcp_parser = subparsers.add_parser("mcp", help="serve the MCP stdio tool surface")
    add_common_arguments(mcp_parser)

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
    return parser


def add_probe_arguments(parser):
    parser.add_argument("--provider", default="unknown")
    parser.add_argument("--account")
    parser.add_argument("--seat", default="default")
    parser.add_argument("--node")
    parser.add_argument("--harness")
    parser.add_argument("--stale-seconds", type=int, default=900)
    parser.add_argument("--timeout", type=float, default=10)
    parser.add_argument("--fixture-file")
    parser.add_argument("--agy-bin")
    parser.add_argument("--agy-recorded-response")
    parser.add_argument("--claude-config-dir")
    parser.add_argument("--claude-recorded-response")
    parser.add_argument("--claude-usage-url", help=argparse.SUPPRESS)
    parser.add_argument("--codex-bin")
    parser.add_argument("--codex-home")
    parser.add_argument("--codex-recorded-response")
    parser.add_argument("--copilot-token-env")
    parser.add_argument("--copilot-user-url", help=argparse.SUPPRESS)
    parser.add_argument("--copilot-recorded-response")
    parser.add_argument("--muse-bin")
    parser.add_argument("--muse-recorded-response")
    parser.add_argument("--probe-bin")
    parser.add_argument("--probe-recorded-response")


def load_config_or_exit(path):
    try:
        return load_config(path)
    except ValueError as exc:
        print(f"FAIL config: {exc}", file=sys.stderr)
        raise SystemExit(2) from exc


def probe_options(args) -> dict:
    return {
        "provider": args.provider,
        "account": args.account,
        "seat": args.seat,
        "node": args.node,
        "harness": args.harness,
        "stale_seconds": args.stale_seconds,
        "timeout": args.timeout,
        "fixture_file": getattr(args, "fixture_file", None),
        "agy_bin": getattr(args, "agy_bin", None),
        "agy_recorded_response": getattr(args, "agy_recorded_response", None),
        "claude_config_dir": getattr(args, "claude_config_dir", None),
        "claude_recorded_response": getattr(args, "claude_recorded_response", None),
        "claude_usage_url": getattr(args, "claude_usage_url", None),
        "codex_bin": getattr(args, "codex_bin", None),
        "codex_home": getattr(args, "codex_home", None),
        "codex_recorded_response": getattr(args, "codex_recorded_response", None),
        "copilot_token_env": getattr(args, "copilot_token_env", None),
        "copilot_user_url": getattr(args, "copilot_user_url", None),
        "copilot_recorded_response": getattr(args, "copilot_recorded_response", None),
        "muse_bin": getattr(args, "muse_bin", None),
        "muse_recorded_response": getattr(args, "muse_recorded_response", None),
        "probe_bin": getattr(args, "probe_bin", None),
        "probe_recorded_response": getattr(args, "probe_recorded_response", None),
    }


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
                "stale_seconds": probe.get("stale_seconds", 900),
                "timeout": probe.get("timeout", 10),
            }
            options.update(normalize_probe_config(probe))
            options.setdefault("node", seat.get("node"))
            options.setdefault("harness", seat.get("harness"))
            tasks.append({"probe": probe["name"], "options": options, "seat": seat})
    return tasks


def run_collection_task(store, probe_name: str, options: dict) -> dict:
    probe_class = PROBES[probe_name]
    probe = probe_class()
    discovery = probe.discover(options)
    if not discovery["available"]:
        result = ProbeResult(
            [failure_observation(options, probe.name, "misconfigured", discovery["detail"])],
            "error",
            "misconfigured",
            discovery["detail"],
            0,
        )
    else:
        try:
            result = probe.collect(options)
        except Exception as exc:
            result = ProbeResult(
                [failure_observation(options, probe.name, "unknown", str(exc))],
                "error",
                "unknown",
                str(exc),
                0,
            )
    outcomes = []
    for observation in [*result.observations, health_observation(options, probe, result)]:
        outcomes.append(ingest_validated(store, observation))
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
    }


def run_collection(store, args) -> dict:
    return run_collection_task(store, args.probe, probe_options(args))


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
            serve_mcp(store, config)
            return 0
        if args.command == "probes":
            options = probe_options(args)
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
                    cycle = [run_collection_task(store, task["probe"], task["options"]) for task in tasks]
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
                summaries.append(run_collection(store, args))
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
            last_cycle = []
            for index in range(iterations):
                last_cycle = [run_collection_task(store, task["probe"], task["options"]) for task in tasks]
                if index + 1 < iterations and args.interval_seconds > 0:
                    time.sleep(args.interval_seconds)
            if args.collect_only:
                print_json(last_cycle)
            else:
                print_json({"collections": last_cycle, "status": status_document(store, config)})
            ingest_ok = all(outcome["accepted"] for item in last_cycle for outcome in item["ingest_outcomes"])
            probes_ok = all(item["status"] == "ok" for item in last_cycle)
            return 0 if ingest_ok and probes_ok else 2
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
                last_cycle = [run_collection_task(store, task["probe"], task["options"]) for task in tasks]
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
        raise AssertionError(f"unhandled command {args.command}")
    except KeyboardInterrupt:
        return 130
    finally:
        store.close()


def main():
    raise SystemExit(run())


if __name__ == "__main__":
    main()
