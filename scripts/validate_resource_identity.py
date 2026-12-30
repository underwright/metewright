#!/usr/bin/env python3
"""Validator for gh-200: canonical resource identity and shared pools.

Spins `metewright serve` on a temporary SQLite store using only synthetic
tenants, entitlements, and quota observations. No live provider credentials or
network access beyond loopback are required.

Positive coverage:
- one entitlement observed through two harnesses and two hosts resolves to one
  canonical resource pool;
- overlapping windows remain separate constraints in that pool;
- duplicate same-window readings are counted once, with the same-timestamp
  higher-authority reading winning;
- genuinely distinct entitlements remain distinct resource pools.

Negative coverage:
- cross-tenant ambiguous identity evidence is unknown-scope and never merged;
- explicit identity evidence that contradicts provider/account facts conflicts;
- status does not expose summed/averaged percentages across distinct pools.
"""

import json
import os
import socket
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
WRITE_TOKEN = "resource-write-token-123"
READ_TOKEN = "resource-read-token-456"
TENANT = "factory"


def report(name, ok, detail=""):
    print(f"{'PASS' if ok else 'FAIL'} {name}{': ' + detail if detail else ''}")
    return ok


def cli_command():
    # Prefer module execution so the server imports the checkout under test rather
    # than an unrelated editable install behind a console script in another clone.
    checkout_python = ROOT / ".venv" / "bin" / "python"
    if checkout_python.is_file():
        return [str(checkout_python), "-m", "metewright"]
    return [sys.executable, "-m", "metewright"]


def free_port():
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def request_json(url, method="GET", payload=None, token=None, member=None, tenant=None):
    data = None if payload is None else json.dumps(payload).encode("utf-8")
    headers = {"Content-Type": "application/json"}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    if member:
        headers["X-Metewright-Member"] = member
    if tenant:
        headers["X-Metewright-Tenant"] = tenant
    request = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(request, timeout=5) as response:
            return response.status, json.loads(response.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        try:
            return exc.code, json.loads(exc.read().decode("utf-8"))
        except json.JSONDecodeError:
            return exc.code, {}
    except (OSError, TimeoutError):
        return 0, {}


def iso(dt):
    return dt.astimezone(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")


def member_doc(tenant, member="owner"):
    return {
        "tenant_id": tenant,
        "member_id": member,
        "kind": "member",
        "display_name": f"Synthetic owner {tenant}",
        "metadata": {"synthetic": True},
    }


def entitlement_doc(
    tenant,
    entitlement_id,
    provider,
    account,
    seat,
    pool_id,
    *,
    owner="owner",
    collectors=None,
):
    return {
        "tenant_id": tenant,
        "entitlement_id": entitlement_id,
        "owner_member_id": owner,
        "provider": provider,
        "account": account,
        "seat": seat,
        "plan": {"name": "synthetic-plan"},
        "ownership_type": "personal",
        "authorized_scope": {"purpose": "synthetic-resource-identity-validation"},
        "permitted_execution_identities": [],
        "model_harness_mappings": [],
        "collection_source": {"kind": "synthetic-probe", "probe": "fixture"},
        "windows": [],
        "pools": [
            {
                "pool_id": pool_id,
                "scope": "account",
                "windows": [],
                "declared_cost": {"amount": 20, "currency": "USD", "period": "monthly"},
            }
        ],
        "collectors": collectors or [],
        "policy": {"mode": "private", "state": "enabled", "shared_with_member_ids": []},
        "metadata": {"synthetic": True},
    }


def quota_observation(
    observation_id,
    provider,
    account,
    seat,
    *,
    node,
    harness,
    source,
    kind,
    duration,
    used,
    limit,
    observed_at,
    stale_after,
    reset_at,
    provenance_kind="probe",
    resource=None,
):
    identity = {
        "provider": provider,
        "account": account,
        "seat": seat,
        "observer": {"node": node, "harness": harness},
    }
    if resource is not None:
        identity["resource"] = resource
    return {
        "schema_version": "metewright.observation.v1",
        "observation_id": observation_id,
        "idempotency_key": observation_id,
        "identity": identity,
        "provenance": {"kind": provenance_kind, "source": source},
        "observed_at": iso(observed_at),
        "stale_after": iso(stale_after),
        "signal": {
            "type": "quota_usage",
            "unit": "requests",
            "window": {"kind": kind, "duration": duration},
            "facts": {"used": used, "limit": limit, "reset_at": iso(reset_at)},
        },
    }


def find_pool(status, pool_id):
    return [pool for pool in status.get("resource_pools", []) if pool.get("pool_id") == pool_id]


def forbidden_percentage_keys(value, path="status"):
    found = []
    forbidden = {
        "summed_remaining_ratio",
        "aggregate_remaining_ratio",
        "total_remaining_ratio",
        "fleet_remaining_ratio",
    }
    if isinstance(value, dict):
        for key, child in value.items():
            child_path = f"{path}.{key}"
            if key in forbidden:
                found.append(child_path)
            found.extend(forbidden_percentage_keys(child, child_path))
    elif isinstance(value, list):
        for index, child in enumerate(value):
            found.extend(forbidden_percentage_keys(child, f"{path}[{index}]"))
    return found


def main():
    failures = 0
    config = {
        "schema_version": "metewright.config.v1",
        "service": {"auth": {"write_env": "MW_RESOURCE_WRITE", "read_env": "MW_RESOURCE_READ"}},
        "seats": [],
    }
    with tempfile.TemporaryDirectory() as tmp:
        tmp_path = Path(tmp)
        config_path = tmp_path / "config.json"
        config_path.write_text(json.dumps(config), encoding="utf-8")
        db_path = tmp_path / "resource-identity.db"
        port = free_port()
        base = f"http://127.0.0.1:{port}"
        env = dict(os.environ, MW_RESOURCE_WRITE=WRITE_TOKEN, MW_RESOURCE_READ=READ_TOKEN)
        server = subprocess.Popen(
            [
                *cli_command(),
                "serve",
                "--db",
                str(db_path),
                "--config",
                str(config_path),
                "--host",
                "127.0.0.1",
                "--port",
                str(port),
            ],
            cwd=ROOT,
            env=env,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
        )
        try:
            ready = False
            for _ in range(80):
                if server.poll() is not None:
                    break
                status_code, _body = request_json(f"{base}/v1/status", token=READ_TOKEN)
                if status_code == 200:
                    ready = True
                    break
                time.sleep(0.1)
            if not ready:
                output = server.stdout.read() if server.stdout else ""
                failures += not report(
                    "service starts for synthetic resource identity validation", False, output[-500:]
                )
                return 1

            for tenant in (TENANT, "tenant-x", "tenant-y"):
                status_code, body = request_json(
                    f"{base}/v1/portfolio/members",
                    "PUT",
                    member_doc(tenant),
                    token=WRITE_TOKEN,
                    member="owner",
                    tenant=tenant,
                )
                failures += not report(f"member registers in {tenant}", status_code in {200, 201}, json.dumps(body))

            shared_collectors = [
                {
                    "registration_id": "collector-node-a-devin",
                    "node": "node-a",
                    "harness": "devin",
                    "probe": "fixture-a",
                    "status": "active",
                },
                {
                    "registration_id": "collector-node-b-claude",
                    "node": "node-b",
                    "harness": "claude-code",
                    "probe": "fixture-b",
                    "status": "active",
                },
            ]
            entitlements = [
                entitlement_doc(
                    TENANT,
                    "ent-shared",
                    "claude",
                    "acct-shared",
                    "canonical",
                    "pool-shared",
                    collectors=shared_collectors,
                ),
                entitlement_doc(TENANT, "ent-a", "copilot", "acct-person", "seat-a", "pool-a"),
                entitlement_doc(TENANT, "ent-b", "copilot", "acct-person", "seat-b", "pool-b"),
                entitlement_doc("tenant-x", "ent-x", "codex", "acct-ambiguous", "ambiguous-seat", "pool-x"),
                entitlement_doc("tenant-y", "ent-y", "codex", "acct-ambiguous", "ambiguous-seat", "pool-y"),
            ]
            for document in entitlements:
                status_code, body = request_json(
                    f"{base}/v1/portfolio/entitlements",
                    "PUT",
                    document,
                    token=WRITE_TOKEN,
                    member=document["owner_member_id"],
                    tenant=document["tenant_id"],
                )
                failures += not report(
                    f"entitlement {document['entitlement_id']} registers",
                    status_code in {200, 201},
                    json.dumps(body),
                )

            now = datetime.now(timezone.utc).replace(microsecond=0)
            stale = now + timedelta(minutes=20)
            reset_short = now + timedelta(hours=4)
            reset_week = now + timedelta(days=6)
            shared_resource = {"tenant_id": TENANT, "entitlement_id": "ent-shared", "pool_id": "pool-shared"}
            observations = [
                # Same window observed twice at the same instant. The lower-authority
                # probe row is intentionally ingested after the official-api row; the
                # canonical pool must still select the authoritative same-scope row.
                quota_observation(
                    "shared-5h-authoritative",
                    "claude",
                    "acct-shared",
                    "canonical",
                    node="node-a",
                    harness="devin",
                    source="fixture-a",
                    kind="rolling",
                    duration="PT5H",
                    used=85,
                    limit=100,
                    observed_at=now,
                    stale_after=stale,
                    reset_at=reset_short,
                    provenance_kind="official-api",
                    resource=shared_resource,
                ),
                quota_observation(
                    "shared-5h-lower-authority",
                    "claude",
                    "acct-shared",
                    "canonical",
                    node="node-b",
                    harness="claude-code",
                    source="fixture-b",
                    kind="rolling",
                    duration="PT5H",
                    used=70,
                    limit=100,
                    observed_at=now,
                    stale_after=stale,
                    reset_at=reset_short,
                    provenance_kind="probe",
                    resource=shared_resource,
                ),
                quota_observation(
                    "shared-weekly",
                    "claude",
                    "acct-shared",
                    "canonical",
                    node="node-b",
                    harness="claude-code",
                    source="fixture-b",
                    kind="rolling",
                    duration="P7D",
                    used=190,
                    limit=200,
                    observed_at=now,
                    stale_after=stale,
                    reset_at=reset_week,
                    resource=shared_resource,
                ),
                quota_observation(
                    "distinct-a",
                    "copilot",
                    "acct-person",
                    "seat-a",
                    node="node-a",
                    harness="devin",
                    source="fixture-a",
                    kind="rolling",
                    duration="PT5H",
                    used=10,
                    limit=100,
                    observed_at=now,
                    stale_after=stale,
                    reset_at=reset_short,
                ),
                quota_observation(
                    "distinct-b",
                    "copilot",
                    "acct-person",
                    "seat-b",
                    node="node-b",
                    harness="claude-code",
                    source="fixture-b",
                    kind="rolling",
                    duration="PT5H",
                    used=20,
                    limit=100,
                    observed_at=now,
                    stale_after=stale,
                    reset_at=reset_short,
                ),
                quota_observation(
                    "ambiguous-no-hint",
                    "codex",
                    "acct-ambiguous",
                    "ambiguous-seat",
                    node="node-c",
                    harness="codex-cli",
                    source="fixture-c",
                    kind="rolling",
                    duration="PT5H",
                    used=1,
                    limit=100,
                    observed_at=now,
                    stale_after=stale,
                    reset_at=reset_short,
                ),
                quota_observation(
                    "conflicting-explicit-hint",
                    "copilot",
                    "wrong-acct",
                    "seat-a",
                    node="node-a",
                    harness="devin",
                    source="fixture-a",
                    kind="rolling",
                    duration="PT5H",
                    used=1,
                    limit=100,
                    observed_at=now,
                    stale_after=stale,
                    reset_at=reset_short,
                    resource={"tenant_id": TENANT, "entitlement_id": "ent-a", "pool_id": "pool-a"},
                ),
            ]
            for observation in observations:
                status_code, body = request_json(f"{base}/v1/observations", "POST", observation, token=WRITE_TOKEN)
                failures += not report(
                    f"observation {observation['observation_id']} ingests",
                    status_code == 201,
                    json.dumps(body),
                )

            status_code, status = request_json(f"{base}/v1/status", token=READ_TOKEN)
            failures += not report("status is readable", status_code == 200, json.dumps(status)[:300])
            pools = status.get("resource_pools", [])
            failures += not report("status exposes canonical resource_pools", isinstance(pools, list) and bool(pools))

            shared = find_pool(status, "pool-shared")
            failures += not report(
                "dual harness/host observations resolve to exactly one shared pool", len(shared) == 1
            )
            if shared:
                pool = shared[0]
                failures += not report(
                    "shared pool resolution is resolved-scope", pool.get("strict_scope") == "resolved"
                )
                failures += not report(
                    "shared pool has both harness/host observer dimensions",
                    {(item.get("node"), item.get("harness")) for item in pool.get("observers", [])}
                    == {("node-a", "devin"), ("node-b", "claude-code")},
                    json.dumps(pool.get("observers")),
                )
                windows = {(item.get("window") or {}).get("duration"): item for item in pool.get("windows", [])}
                failures += not report(
                    "overlapping session and weekly windows remain separate constraints",
                    set(windows) == {"PT5H", "P7D"}
                    and all(item.get("state") == "constrained" for item in windows.values()),
                    json.dumps(pool.get("windows")),
                )
                failures += not report(
                    "duplicate same-window readings are counted once",
                    sum(1 for item in pool.get("windows", []) if (item.get("window") or {}).get("duration") == "PT5H")
                    == 1,
                )
                failures += not report(
                    "same-timestamp authoritative same-scope reading wins",
                    windows.get("PT5H", {}).get("used") == 85
                    and windows.get("PT5H", {}).get("provenance", {}).get("kind") == "official-api",
                    json.dumps(windows.get("PT5H")),
                )
                failures += not report(
                    "shared pool is counted once for canonical capacity",
                    pool.get("capacity_accounting", {}).get("counted_once") is True,
                )

            pool_a = find_pool(status, "pool-a")
            pool_b = find_pool(status, "pool-b")
            failures += not report("distinct entitlement A remains its own pool", len(pool_a) == 1)
            failures += not report("distinct entitlement B remains its own pool", len(pool_b) == 1)
            if pool_a and pool_b:
                failures += not report(
                    "distinct same-provider/person entitlements do not merge",
                    pool_a[0].get("resource_key") != pool_b[0].get("resource_key")
                    and pool_a[0].get("entitlement_ids") == ["ent-a"]
                    and pool_b[0].get("entitlement_ids") == ["ent-b"],
                )

            ambiguous = [
                pool
                for pool in pools
                if pool.get("resolution", {}).get("status") == "ambiguous"
                and pool.get("identity", {}).get("seat") == "ambiguous-seat"
            ]
            failures += not report("cross-tenant duplicate identity mapping is ambiguous", len(ambiguous) == 1)
            if ambiguous:
                pool = ambiguous[0]
                failures += not report(
                    "ambiguous mapping is unknown-scope, not exhausted or merged headroom",
                    pool.get("strict_scope") == "unknown"
                    and pool.get("state") == "unknown"
                    and pool.get("state") != "exhausted"
                    and pool.get("resolution", {}).get("reason"),
                    json.dumps(pool.get("resolution")),
                )
                failures += not report(
                    "strict consumers receive a machine-readable unknown-scope reason",
                    pool.get("strict_evidence", {}).get("strict_eligible") is False
                    and "resource identity" in pool.get("strict_evidence", {}).get("reason", ""),
                    json.dumps(pool.get("strict_evidence")),
                )

            conflicting = [pool for pool in pools if pool.get("resolution", {}).get("status") == "conflict"]
            failures += not report("explicit contradictory identity evidence is a conflict", len(conflicting) == 1)
            if conflicting:
                failures += not report(
                    "conflicting identity evidence is unknown-scope",
                    conflicting[0].get("strict_scope") == "unknown" and conflicting[0].get("state") == "unknown",
                )

            forbidden = forbidden_percentage_keys(status)
            failures += not report(
                "status never sums percentages across distinct pools", not forbidden, ",".join(forbidden)
            )
        finally:
            server.terminate()
            try:
                server.wait(timeout=5)
            except subprocess.TimeoutExpired:
                server.kill()
                server.wait(timeout=5)

    outcome = "PASS" if failures == 0 else "FAIL"
    detail = "0 failures" if failures == 0 else f"{failures} failures"
    print(f"{outcome} resource identity validation ({detail})")
    return 0 if failures == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
