#!/usr/bin/env python3
import json
import shutil
import socket
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path

from jsonschema import Draft202012Validator, FormatChecker

ROOT = Path(__file__).resolve().parents[1]


def report(name, ok, detail=""):
    print(f"{'PASS' if ok else 'FAIL'} {name}{': ' + detail if detail else ''}")
    return ok


def cli_command():
    executable = Path(sys.executable).with_name("metewright")
    if executable.is_file():
        return [str(executable)]
    if shutil.which("metewright"):
        return ["metewright"]
    raise RuntimeError("metewright console script is not installed")


def free_port():
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def request_full(url, method="GET", payload=None):
    data = None if payload is None else json.dumps(payload).encode("utf-8")
    request = urllib.request.Request(url, data=data, headers={"Content-Type": "application/json"}, method=method)
    try:
        with urllib.request.urlopen(request, timeout=2) as response:
            return response.status, json.loads(response.read().decode("utf-8")), dict(response.headers)
    except urllib.error.HTTPError as exc:
        return exc.code, json.loads(exc.read().decode("utf-8")), dict(exc.headers)


def request_json(url, method="GET", payload=None):
    code, body, _ = request_full(url, method, payload)
    return code, body


def iso(value):
    return value.astimezone(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")


def quota_observation(provider, account, seat, observed_at, used, limit, reset_at, suffix, stale_minutes=60):
    return {
        "schema_version": "metewright.observation.v1",
        "observation_id": f"obs-api-{suffix}",
        "idempotency_key": f"api-validation/{suffix}",
        "identity": {
            "provider": provider,
            "account": account,
            "seat": seat,
            "observer": {"node": "node-a", "harness": "fixture-harness"},
        },
        "provenance": {"kind": "probe", "source": "api-validation-probe"},
        "observed_at": iso(observed_at),
        "stale_after": iso(observed_at + timedelta(minutes=stale_minutes)),
        "signal": {
            "type": "quota_usage",
            "unit": "requests",
            "window": {"kind": "rolling", "duration": "PT5H"},
            "facts": {"used": used, "limit": limit, "reset_at": iso(reset_at)},
        },
    }


def openapi_contract_errors():
    path = ROOT / "schemas" / "http-api.openapi.json"
    if not path.is_file():
        return ["schemas/http-api.openapi.json is missing"]
    document = json.loads(path.read_text(encoding="utf-8"))
    errors = []
    if document.get("openapi") != "3.1.0":
        errors.append("openapi version is not 3.1.0")
    if not document.get("info", {}).get("version"):
        errors.append("info.version is missing")
    expected = {
        "/v1/availability",
        "/v1/observations",
        "/v1/forecast",
        "/v1/pick",
        "/v1/preflight",
        "/v1/status",
        "/v1/agents/status",
        "/v1/seats",
        "/v1/seats/{provider}/{seat}",
        "/v1/seats/{provider}/{seat}/series",
        "/v1/snapshots",
        "/v1/history",
        "/v1/observations/annotate",
        "/v1/probes",
        "/v1/portfolio/members",
        "/v1/portfolio/entitlements",
        "/v1/portfolio/events",
        "/v1/entitlements",
        "/v1/entitlements/{entitlement_id}",
        "/v1/entitlements/{entitlement_id}/revoke",
        "/v1/catalog/import",
        "/v1/catalog/snapshots",
        "/v1/catalog/candidates",
        "/v1/catalog/overrides",
        "/v1/catalog/diff",
    }
    actual = set(document.get("paths", {}))
    if not expected <= actual:
        errors.append(f"missing paths: {sorted(expected - actual)}")
    methods = {
        "/v1/availability": "get",
        "/v1/observations": "post",
        "/v1/forecast": "get",
        "/v1/pick": "post",
        "/v1/preflight": "post",
        "/v1/status": "get",
        "/v1/agents/status": "post",
        "/v1/seats": "get",
        "/v1/seats/{provider}/{seat}": "get",
        "/v1/seats/{provider}/{seat}/series": "get",
        "/v1/snapshots": "get",
        "/v1/history": "get",
        "/v1/observations/annotate": "post",
        "/v1/probes": "get",
        "/v1/portfolio/members": "get",
        "/v1/portfolio/entitlements": "put",
        "/v1/portfolio/events": "get",
        "/v1/entitlements": "get",
        "/v1/entitlements/{entitlement_id}": "get",
        "/v1/entitlements/{entitlement_id}/revoke": "post",
        "/v1/catalog/import": "post",
        "/v1/catalog/snapshots": "get",
        "/v1/catalog/candidates": "get",
        "/v1/catalog/overrides": "post",
        "/v1/catalog/diff": "get",
    }
    for path_name, method in methods.items():
        if method not in document.get("paths", {}).get(path_name, {}):
            errors.append(f"{path_name} missing {method.upper()}")
    if "bearerAuth" not in document.get("components", {}).get("securitySchemes", {}):
        errors.append("bearerAuth security scheme missing")
    if '"const": "deterministic-burn-rate/v1"' not in json.dumps(document):
        errors.append("forecast inference model contract missing deterministic-burn-rate/v1")
    status_schema = (
        document.get("paths", {})
        .get("/v1/status", {})
        .get("get", {})
        .get("responses", {})
        .get("200", {})
        .get("content", {})
        .get("application/json", {})
        .get("schema", {})
    )
    status_text = json.dumps(status_schema)
    if "latest_provenance" not in status_text:
        errors.append("status contract missing latest_provenance")
    if '"disabled"' not in status_text:
        errors.append("status contract missing disabled seat state")
    if '"credits"' not in status_text or "credits_expired" not in status_text:
        errors.append("status contract missing distinct credit expiry/depletion state")
    forecast_text = json.dumps(document.get("components", {}).get("schemas", {}).get("ForecastResponse", {}))
    if "credit_evaporation" not in forecast_text or "credit_expiry" not in forecast_text:
        errors.append("forecast contract missing credit evaporation inference or credit_expiry timeline event")
    quotas_text = json.dumps(
        document.get("paths", {})
        .get("/v1/quotas", {})
        .get("get", {})
        .get("responses", {})
        .get("200", {})
        .get("content", {})
        .get("application/json", {})
        .get("schema", {})
    )
    if "expires_at" not in quotas_text or '"credit"' not in quotas_text:
        errors.append("quotas contract missing distinct credit rows/expiry field")
    pick = document.get("components", {}).get("schemas", {}).get("PickRequest", {})
    requirement_properties = pick.get("properties", {}).get("requirements", {}).get("properties", {})
    for field in ["min_context_tokens", "model_tier", "features"]:
        if field not in requirement_properties:
            errors.append(f"PickRequest requirements missing {field}")
    preflight = document.get("components", {}).get("schemas", {}).get("PreflightResponse", {})
    preflight_text = json.dumps(preflight)
    for marker in ["decision_id", "preflight-policy-v1", "WAIT_CAPACITY", "evidence_refs", "resource"]:
        if marker not in preflight_text:
            errors.append(f"PreflightResponse missing {marker}")
    preflight_request = document.get("components", {}).get("schemas", {}).get("PreflightRequest", {})
    if "metewright.demand.v1" not in json.dumps(preflight_request):
        errors.append("PreflightRequest missing typed demand contract reference")
    candidate_identity = document.get("components", {}).get("schemas", {}).get("CandidateIdentity", {})
    if "account" in candidate_identity.get("required", []):
        errors.append("CandidateIdentity must keep account optional for legacy seat bindings")
    if "#/components/schemas/CandidateIdentity" not in json.dumps(preflight_request):
        errors.append("PreflightRequest candidates must use CandidateIdentity")
    return errors


def main():
    failures = 0
    contract_errors = openapi_contract_errors()
    failures += not report(
        "positive: versioned machine-readable OpenAPI contract covers the v1 endpoints",
        not contract_errors,
        "; ".join(contract_errors),
    )

    now = datetime.now(timezone.utc).replace(microsecond=0)
    reset_at = now + timedelta(hours=10)
    observations = [
        quota_observation("claude", "work", "primary", now - timedelta(hours=2), 10, 100, reset_at, "primary-1", 130),
        quota_observation("claude", "work", "primary", now - timedelta(hours=1), 20, 100, reset_at, "primary-2", 120),
        quota_observation("claude", "work", "primary", now - timedelta(minutes=30), 25, 100, reset_at, "primary-3", 90),
        quota_observation("claude", "work", "primary", now, 30, 100, reset_at, "primary-4", 60),
        quota_observation(
            "claude",
            "work",
            "secondary",
            now - timedelta(hours=3),
            4,
            100,
            now - timedelta(hours=1),
            "secondary-stale",
            60,
        ),
    ]
    config = {
        "schema_version": "metewright.config.v1",
        "seats": [
            {
                "provider": "claude",
                "account": "work",
                "seat": "primary",
                "capabilities": {"context_tokens": 200000, "model_tier": "heavy", "features": ["vision", "tools"]},
            },
            {
                "provider": "claude",
                "account": "work",
                "seat": "secondary",
                "capabilities": {"context_tokens": 32000, "model_tier": "light", "features": []},
            },
        ],
    }

    snapshot_schema = json.loads((ROOT / "schemas" / "snapshot.schema.json").read_text(encoding="utf-8"))
    snapshot_validator = Draft202012Validator(snapshot_schema, format_checker=FormatChecker())

    with tempfile.TemporaryDirectory() as tmp:
        tmp_path = Path(tmp)
        config_path = tmp_path / "config.json"
        config_path.write_text(json.dumps(config), encoding="utf-8")
        port = free_port()
        base = f"http://127.0.0.1:{port}"
        server = subprocess.Popen(
            [
                *cli_command(),
                "serve",
                "--db",
                str(tmp_path / "api.db"),
                "--config",
                str(config_path),
                "--host",
                "127.0.0.1",
                "--port",
                str(port),
            ],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        try:
            started = False
            for _ in range(150):
                if server.poll() is not None:
                    break
                try:
                    code, _ = request_json(base + "/v1/status")
                    started = code == 200
                    break
                except (OSError, json.JSONDecodeError):
                    time.sleep(0.1)
            failures += not report("positive: API service starts against fixture config", started)

            probes = request_json(base + "/v1/probes") if started else (0, {})
            probes_ok = probes[0] == 200
            if probes_ok:
                rows = probes[1].get("probes", [])
                probes_ok = bool(rows) and all(
                    row.get("support_class") in {"strict-capable", "advisory-only", "display-only"}
                    and row.get("verified_at")
                    and row.get("support", {}).get("decision_class") == row.get("support_class")
                    for row in rows
                )
            failures += not report(
                "positive: GET /v1/probes exposes source-trust support class and verification date",
                probes_ok,
                str(probes)[:500],
            )

            ingest_results = []
            if started:
                for observation in observations:
                    ingest_results.append(request_json(base + "/v1/observations", "POST", observation))
            ingest_ok = bool(ingest_results) and all(code == 201 for code, _ in ingest_results)
            failures += not report(
                "positive: POST /v1/observations ingests fixture data", ingest_ok, str(ingest_results)
            )

            query = urllib.parse.urlencode({"provider": "claude", "seat": "primary"})
            availability = request_full(base + "/v1/availability?" + query)
            availability_ok = availability[0] == 200
            snapshot_errors = []
            if availability_ok:
                body = availability[1]
                snapshot = body.get("snapshot", {})
                snapshot_errors = sorted(error.message for error in snapshot_validator.iter_errors(snapshot))
                availability_ok = (
                    body.get("schema_version") == "metewright.availability.v1"
                    and body["freshness"]["fresh"] is True
                    and body["freshness"]["stale"] is False
                    and snapshot["state"]["value"] == "available"
                    and snapshot["state"]["provenance"]["kind"] == "probe"
                    and not snapshot_errors
                    and availability[2].get("Cache-Control", "").startswith("private, max-age=")
                )
            failures += not report(
                "positive: GET /v1/availability returns fresh factual state and schema-valid snapshot",
                availability_ok,
                "; ".join(snapshot_errors) or str(availability),
            )

            stale_query = urllib.parse.urlencode({"provider": "claude", "account": "work", "seat": "secondary"})
            stale = request_full(base + "/v1/availability?" + stale_query)
            stale_ok = (
                stale[0] == 200
                and stale[1]["snapshot"]["state"]["value"] == "unknown"
                and stale[1]["freshness"]["fresh"] is False
                and stale[1]["freshness"]["stale"] is True
                and stale[2].get("Cache-Control") == "private, no-cache"
            )
            failures += not report(
                "negative: stale evidence is labeled stale and never served as fresh current state",
                stale_ok,
                str(stale),
            )

            missing_query = request_json(base + "/v1/availability?provider=claude")
            failures += not report(
                "negative: availability without required seat is rejected",
                missing_query[0] == 400 and missing_query[1].get("error") == "provider_and_seat_required",
                str(missing_query),
            )

            forecast = request_json(base + "/v1/forecast?horizon=24h")
            forecast_ok = forecast[0] == 200
            detail = str(forecast)
            if forecast_ok:
                seats = {item["identity"]["seat"]: item for item in forecast[1]["seats"]}
                primary = seats.get("primary", {})
                secondary = seats.get("secondary", {})
                projected = primary.get("inference", {}).get("projected_exhausted_at")
                projection_delta = None
                if projected:
                    projection_delta = (
                        datetime.fromisoformat(projected.replace("Z", "+00:00")) - now
                    ).total_seconds() / 3600
                event_types = {item["type"] for item in primary.get("timeline", [])}
                forecast_ok = (
                    projected is not None
                    and projection_delta is not None
                    and 6.8 <= projection_delta <= 7.2
                    and {"fact", "inference"} <= event_types
                    and primary["inference"]["confidence"] == "high"
                    and secondary["inference"]["projected_exhausted_at"] is None
                    and secondary["inference"]["confidence"] == "low"
                )
                detail = f"projection_delta={projection_delta}; events={event_types}; forecast={forecast[1]}"
            failures += not report(
                "positive: GET /v1/forecast projects burn-rate exhaustion and reset timeline",
                forecast_ok,
                detail,
            )

            bad_horizon = request_json(base + "/v1/forecast?horizon=bogus")
            failures += not report(
                "negative: malformed forecast horizon is rejected",
                bad_horizon[0] == 400 and bad_horizon[1].get("error") == "invalid_horizon",
                str(bad_horizon),
            )

            wide_window = request_json(base + "/v1/forecast?horizon=24h&window=3h")
            wide_ok = wide_window[0] == 200
            wide_detail = str(wide_window)
            if wide_ok:
                seats = {item["identity"]["seat"]: item for item in wide_window[1]["seats"]}
                inference = seats.get("primary", {}).get("inference", {})
                wide_ok = (
                    inference.get("window_seconds") == 10800 and inference.get("projected_exhausted_at") is not None
                )
                wide_detail = f"inference={inference}"
            failures += not report(
                "positive: forecast window=3h recomputes the burn trend over a 3-hour lookback",
                wide_ok,
                wide_detail,
            )

            narrow_window = request_json(base + "/v1/forecast?horizon=24h&window=10m")
            narrow_ok = narrow_window[0] == 200
            narrow_detail = str(narrow_window)
            if narrow_ok:
                seats = {item["identity"]["seat"]: item for item in narrow_window[1]["seats"]}
                inference = seats.get("primary", {}).get("inference", {})
                narrow_ok = (
                    inference.get("window_seconds") == 600
                    and inference.get("projected_exhausted_at") is None
                    and inference.get("confidence") == "low"
                )
                narrow_detail = f"inference={inference}"
            failures += not report(
                "negative: forecast window too narrow to hold history yields no projection (window honored)",
                narrow_ok,
                narrow_detail,
            )

            bad_window = request_json(base + "/v1/forecast?horizon=24h&window=bogus")
            failures += not report(
                "negative: malformed forecast window is rejected",
                bad_window[0] == 400 and bad_window[1].get("error") == "invalid_window",
                str(bad_window),
            )

            pick_request = {
                "estimated_cost": {"unit": "requests", "amount": 10},
                "requirements": {"min_context_tokens": 100000, "model_tier": "heavy", "features": ["vision"]},
                "constraints": {"providers": ["claude"]},
            }
            pick = request_full(base + "/v1/pick", "POST", pick_request)
            pick_ok = pick[0] == 200
            pick_detail = str(pick)
            if pick_ok:
                body = pick[1]
                candidates = body.get("candidates", [])
                excluded = body.get("excluded", [])
                primary = next((item for item in candidates if item["identity"]["seat"] == "primary"), None)
                secondary = next((item for item in excluded if item["identity"]["seat"] == "secondary"), None)
                pick_ok = (
                    body.get("schema_version") == "metewright.pick.v1"
                    and body.get("advisory") is True
                    and primary is not None
                    and primary["rank"] == 1
                    and primary["inference"]["confidence"] in {"medium", "high"}
                    and secondary is not None
                    and "context_size_below_requirement" in secondary["reasons"]
                    and "model_tier_below_requirement" in secondary["reasons"]
                    and pick[2].get("Cache-Control") == "no-store"
                )
            failures += not report(
                "positive: POST /v1/pick ranks capable seat and excludes context/model mismatches",
                pick_ok,
                pick_detail,
            )

            bad_pick = request_json(base + "/v1/pick", "POST", {"estimated_cost": {"unit": "requests", "amount": 0}})
            failures += not report(
                "negative: invalid pick estimated cost is rejected",
                bad_pick[0] == 422 and bad_pick[1].get("error") == "invalid_pick_request",
                str(bad_pick),
            )

            topology_pick = request_json(base + "/v1/pick", "POST", {"constraints": {"nodes": ["node-a"]}})
            topology_ok = topology_pick[0] == 200
            if topology_ok:
                body = topology_pick[1]
                primary = next(
                    (item for item in body.get("candidates", []) if item["identity"]["seat"] == "primary"), None
                )
                topology_ok = (
                    primary is not None
                    and primary["facts"].get("topology_nodes") == ["node-a"]
                    and "topology_node_attested" in primary["inference"]["reasons"]
                )
            failures += not report(
                "positive: topology-constrained pick includes seats attested on a requested node",
                topology_ok,
                str(topology_pick),
            )

            topology_miss = request_json(base + "/v1/pick", "POST", {"constraints": {"nodes": ["node-z"]}})
            topology_miss_ok = (
                topology_miss[0] == 200
                and topology_miss[1].get("candidates") == []
                and bool(topology_miss[1].get("excluded"))
                and all(
                    "topology_node_not_attested" in item["reasons"] for item in topology_miss[1].get("excluded", [])
                )
            )
            failures += not report(
                "negative: topology-constrained pick excludes seats with no attestation on any requested node",
                topology_miss_ok,
                str(topology_miss),
            )

            bad_nodes = request_json(base + "/v1/pick", "POST", {"constraints": {"nodes": ["node-a", "node-a"]}})
            failures += not report(
                "negative: duplicate pick topology nodes are rejected",
                bad_nodes[0] == 422 and bad_nodes[1].get("error") == "invalid_pick_request",
                str(bad_nodes),
            )

            agents_request = {
                "required": [
                    {
                        "agent_id": "claude@node-a",
                        "harness": "claude",
                        "provider": "claude",
                        "account": "work",
                        "seat": "primary",
                    }
                ]
            }
            agents = request_full(base + "/v1/agents/status", "POST", agents_request)
            agents_ok = agents[0] == 200
            if agents_ok:
                body = agents[1]
                agent = (body.get("agents") or [{}])[0]
                agents_ok = (
                    body.get("schema_version") == "metewright.agents-status.v1"
                    and agent.get("status") == "ready"
                    and agent.get("launchable") is True
                    and agents[2].get("Cache-Control") == "no-store"
                )
            failures += not report(
                "positive: POST /v1/agents/status reports ready launchable required agents",
                agents_ok,
                str(agents),
            )

            bad_agents = request_json(base + "/v1/agents/status", "POST", {"required": []})
            failures += not report(
                "negative: POST /v1/agents/status rejects an empty required list",
                bad_agents[0] == 422 and bad_agents[1].get("error") == "invalid_required_agents",
                str(bad_agents),
            )

            invalid_observation = json.loads(json.dumps(observations[0]))
            invalid_observation.pop("provenance")
            invalid_observation["observation_id"] = "obs-api-invalid"
            invalid_observation["idempotency_key"] = "api-validation/invalid"
            invalid = request_json(base + "/v1/observations", "POST", invalid_observation)
            failures += not report(
                "negative: POST /v1/observations rejects schema-invalid fixture data",
                invalid[0] == 422 and invalid[1].get("error") == "invalid_observation",
                str(invalid),
            )
        finally:
            server.terminate()
            try:
                server.communicate(timeout=5)
            except subprocess.TimeoutExpired:
                server.kill()
                server.communicate(timeout=5)

    if failures:
        print(f"FAIL: {failures} API validation case(s) failed")
        return 1
    print("PASS: all API validation cases passed")
    return 0


if __name__ == "__main__":
    sys.exit(main())
