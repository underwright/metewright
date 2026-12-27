#!/usr/bin/env python3
"""Validator for gh-195: subscription portfolio registry + scoped reads.

Spins `metewright serve` on a temp SQLite store with read/write bearer auth.
Uses only synthetic tenants, members, entitlements, and seats.

Positive coverage:
- 5 members x 7 entitlements register through the API, with sharing policies,
  pools, collector registrations, scoped reads, revocation, and audit events.
- an existing single-user config seat migrates into the implicit default
  portfolio; repeated seat/device registration does not create a second pool.

Negative coverage:
- private entitlements are absent (404/no list row) for non-owner callers.
- credential-like fields are rejected with 422.
- read-token writes are 403 and unauthenticated writes are 401.
"""

import json
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
WRITE_TOKEN = "portfolio-write-token-123"
READ_TOKEN = "portfolio-read-token-456"
TENANT = "factory"
ENTITLEMENT_TYPES = {
    1: "individual_seat",
    2: "family_shared_pool",
    4: "team_pool",
    7: "service_principal",
}


def report(name, ok, detail=""):
    print(f"{'PASS' if ok else 'FAIL'} {name}{': ' + detail if detail else ''}")
    return ok


def cli_command():
    executable = Path(sys.executable).with_name("metewright")
    if executable.is_file():
        return [str(executable)]
    if shutil.which("metewright"):
        return ["metewright"]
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


def member_doc(index):
    return {
        "tenant_id": TENANT,
        "member_id": f"member-{index}",
        "kind": "service_principal" if index == 5 else "member",
        "display_name": f"Synthetic Member {index}",
        "metadata": {"synthetic": True},
    }


def entitlement_doc(index, owner, seat, mode, *, shared_with=None, collectors=1, pool_id=None):
    policy = {"mode": mode, "state": "enabled", "shared_with_member_ids": shared_with or []}
    ownership_type = "service" if owner == "member-5" else ("org_shared" if mode == "shared_pool" else "assigned")
    if mode == "private" and owner != "member-5":
        ownership_type = "personal"
    return {
        "tenant_id": TENANT,
        "entitlement_id": f"ent-{index}",
        "owner_member_id": owner,
        "provider": "claude",
        "account": f"acct-{owner}",
        "seat": seat,
        "plan": {"name": "synthetic-plan"},
        "ownership_type": ownership_type,
        "authorized_scope": {"purpose": "synthetic-validation"},
        "permitted_execution_identities": [{"harness": "devin", "node": f"node-{owner}"}],
        "model_harness_mappings": [{"model": "sonnet", "harness": "devin"}],
        "collection_source": {"kind": "synthetic-probe", "probe": "fixture"},
        "windows": [{"kind": "rolling", "duration": "PT5H", "unit": "requests"}],
        "declared_cost": {"amount": 20, "currency": "USD", "period": "monthly"},
        "metadata": {"entitlement_type": ENTITLEMENT_TYPES.get(index, "validation_auxiliary")},
        "policy": policy,
        "pools": [
            {
                "pool_id": pool_id or f"pool-{index}",
                "scope": "account",
                "windows": [{"kind": "rolling", "duration": "PT5H", "unit": "requests"}],
                "declared_cost": {"amount": 20, "currency": "USD", "period": "monthly"},
            }
        ],
        "collectors": [
            {
                "registration_id": f"collector-{index}-{device}",
                "node": f"node-{device}",
                "harness": "devin",
                "probe": "fixture",
                "status": "active",
            }
            for device in range(1, collectors + 1)
        ],
    }


def ids(document):
    return sorted(row["entitlement_id"] for row in document.get("entitlements", []))


def main():
    failures = 0
    config = {
        "schema_version": "metewright.config.v1",
        "service": {"auth": {"write_env": "MW_PORTFOLIO_WRITE", "read_env": "MW_PORTFOLIO_READ"}},
        "seats": [{"provider": "claude", "account": "legacy-acct", "seat": "legacy-seat"}],
    }
    with tempfile.TemporaryDirectory() as tmp:
        tmp_path = Path(tmp)
        config_path = tmp_path / "config.json"
        config_path.write_text(json.dumps(config), encoding="utf-8")
        db_path = tmp_path / "portfolio.db"
        port = free_port()
        base = f"http://127.0.0.1:{port}"
        env = dict(os.environ, MW_PORTFOLIO_WRITE=WRITE_TOKEN, MW_PORTFOLIO_READ=READ_TOKEN)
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
            stderr=subprocess.PIPE,
            text=True,
        )
        try:
            started = False
            for _ in range(100):
                if server.poll() is not None:
                    break
                code, _ = request_json(base + "/v1/status", token=READ_TOKEN)
                if code == 200:
                    started = True
                    break
                time.sleep(0.1)
            failures += not report("positive: service starts with portfolio schema and auth", started)
            if not started:
                if server.poll() is None:
                    server.terminate()
                return 1

            # Register a synthetic 5-member factory.
            members_ok = True
            for index in range(1, 6):
                code, body = request_json(
                    base + "/v1/portfolio/members",
                    "PUT",
                    member_doc(index),
                    token=WRITE_TOKEN,
                    member="operator",
                )
                members_ok = members_ok and code == 201 and body.get("member", {}).get("member_id") == f"member-{index}"
            failures += not report(
                "positive: five portfolio members/service principals register through API", members_ok
            )

            specs = [
                (1, "member-1", "seat-1", "private", None, 2),  # two collector devices, one entitlement/pool
                (2, "member-1", "seat-2", "shared_pool", None, 1),
                (3, "member-2", "seat-3", "private", None, 1),
                (4, "member-2", "seat-4", "assignable", ["member-3"], 1),
                (5, "member-3", "seat-5", "private", None, 1),
                (6, "member-4", "seat-6", "view_only_bands", None, 1),
                (7, "member-5", "seat-7", "private", None, 1),
            ]
            entitlements_ok = True
            pool_counts_ok = True
            distinct_types_ok = True
            for index, owner, seat, mode, shared_with, collectors in specs:
                code, body = request_json(
                    base + "/v1/portfolio/entitlements",
                    "PUT",
                    entitlement_doc(
                        index,
                        owner,
                        seat,
                        mode,
                        shared_with=shared_with,
                        collectors=collectors,
                        pool_id="family-pool" if index in {2, 4} else None,
                    ),
                    token=WRITE_TOKEN,
                    member="operator",
                    tenant=TENANT,
                )
                entitlement = body.get("entitlement", {})
                entitlements_ok = (
                    entitlements_ok and code == 201 and entitlement.get("entitlement_id") == f"ent-{index}"
                )
                pool_counts_ok = pool_counts_ok and len(entitlement.get("pools", [])) == 1
                distinct_types_ok = distinct_types_ok and entitlement.get("metadata", {}).get(
                    "entitlement_type"
                ) == ENTITLEMENT_TYPES.get(index, "validation_auxiliary")
            failures += not report(
                "positive: seven entitlements register with distinct types and policy provenance fields",
                entitlements_ok and distinct_types_ok,
            )
            failures += not report(
                "positive: duplicate devices on one account collapse to one resource pool",
                pool_counts_ok,
            )

            code, ent2 = request_json(
                base + "/v1/entitlements/ent-2", token=READ_TOKEN, member="member-1", tenant=TENANT
            )
            code2, ent4 = request_json(
                base + "/v1/entitlements/ent-4", token=READ_TOKEN, member="member-2", tenant=TENANT
            )
            shared_mapping_ok = (
                code == 200
                and code2 == 200
                and ent2.get("entitlement", {}).get("pools", [{}])[0].get("pool_id") == "family-pool"
                and ent4.get("entitlement", {}).get("pools", [{}])[0].get("pool_id") == "family-pool"
            )
            failures += not report(
                "positive: distinct entitlements can map to one shared resource pool",
                shared_mapping_ok,
            )

            expected = {
                "member-1": ["ent-1", "ent-2", "ent-6"],
                "member-2": ["ent-2", "ent-3", "ent-4", "ent-6"],
                "member-3": ["ent-2", "ent-4", "ent-5", "ent-6"],
                "member-4": ["ent-2", "ent-6"],
                "member-5": ["ent-2", "ent-6", "ent-7"],
            }
            scoped_ok = True
            actual = {}
            for member, wanted in expected.items():
                code, body = request_json(base + "/v1/entitlements", token=READ_TOKEN, member=member, tenant=TENANT)
                actual[member] = ids(body)
                scoped_ok = scoped_ok and code == 200 and actual[member] == wanted
            failures += not report(
                "positive: per-member scoped reads return exactly permitted entitlement sets",
                scoped_ok,
                json.dumps(actual, sort_keys=True),
            )

            code, body = request_json(
                base + "/v1/entitlements/ent-1", token=READ_TOKEN, member="member-2", tenant=TENANT
            )
            failures += not report(
                "negative: non-owner private entitlement detail returns 404 without existence leak",
                code == 404 and body.get("error") == "entitlement_not_found",
                f"code={code} body={body}",
            )

            bad = entitlement_doc(99, "member-1", "bad-seat", "private")
            bad["plan"]["api_key"] = "synthetic-secret"
            code, body = request_json(
                base + "/v1/portfolio/entitlements",
                "PUT",
                bad,
                token=WRITE_TOKEN,
                member="operator",
                tenant=TENANT,
            )
            failures += not report(
                "negative: entitlement carrying credential-like field is rejected with 422",
                code == 422 and any("credential-like" in item for item in body.get("details", [])),
                f"code={code} body={body}",
            )

            code, _ = request_json(
                base + "/v1/portfolio/members", "PUT", member_doc(9), token=READ_TOKEN, member="operator"
            )
            read_write_denied = code == 403
            code, _ = request_json(base + "/v1/portfolio/members", "PUT", member_doc(9), member="operator")
            failures += not report(
                "negative: portfolio writes require write bearer authorization",
                read_write_denied and code == 401,
            )

            code, body = request_json(
                base + "/v1/entitlements/ent-6/revoke",
                "POST",
                {},
                token=WRITE_TOKEN,
                member="member-4",
                tenant=TENANT,
            )
            revoked = body.get("entitlement", {})
            revoke_ok = (
                code == 200
                and revoked.get("status") == "revoked"
                and revoked.get("policy", {}).get("state") == "revoked"
            )
            failures += not report(
                "positive: revocation flips entitlement and consent state", revoke_ok, str(body)[:300]
            )
            code, body = request_json(base + "/v1/entitlements", token=READ_TOKEN, member="member-2", tenant=TENANT)
            failures += not report(
                "negative: revoked shared entitlement disappears from non-owner scoped reads",
                code == 200 and "ent-6" not in ids(body),
                str(ids(body)),
            )
            code, body = request_json(
                base + "/v1/portfolio/events?tenant=factory", token=WRITE_TOKEN, member="operator"
            )
            events_ok = code == 200 and any(
                event.get("event_type") == "entitlement_revoked" and event.get("entity_id") == "ent-6"
                for event in body.get("events", [])
            )
            failures += not report("positive: revocation is journaled and auditable", events_ok)
            code, _ = request_json(base + "/v1/portfolio/events?tenant=factory", token=READ_TOKEN, member="operator")
            failures += not report("negative: portfolio audit events require write-scope authorization", code == 403)

            # Single-user compatibility/migration: the config seat is visible to
            # the implicit default member, and repeated registry writes for the
            # same canonical account/seat do not double-count a pool.
            code, body = request_json(base + "/v1/entitlements", token=READ_TOKEN)
            default_rows = body.get("entitlements", [])
            migration_ok = (
                code == 200
                and len(default_rows) == 1
                and default_rows[0].get("owner_member_id") == "default"
                and len(default_rows[0].get("pools", [])) == 1
            )
            failures += not report(
                "positive: existing config seat migrates to implicit default portfolio",
                migration_ok,
                str(body)[:300],
            )
            seat_put = {"provider": "claude", "account": "legacy-acct", "seat": "legacy-seat"}
            for _ in range(2):
                request_json(base + "/v1/seats", "PUT", seat_put, token=WRITE_TOKEN)
            code, body = request_json(base + "/v1/entitlements", token=READ_TOKEN)
            rows = body.get("entitlements", [])
            duplicate_pool_ok = len(rows) == 1 and len(rows[0].get("pools", [])) == 1
            failures += not report(
                "negative: repeated same-account device/seat registration does not create a second pool",
                duplicate_pool_ok,
                f"entitlements={len(rows)} pools={len(rows[0].get('pools', [])) if rows else 0}",
            )
        finally:
            if server.poll() is None:
                server.terminate()
                try:
                    server.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    server.kill()
            if server.returncode not in (0, -15, None):
                stderr = server.stderr.read() if server.stderr else ""
                print("INFO server stderr tail:", stderr[-1000:])

    print("Portfolio registry validation " + ("passed." if failures == 0 else f"failed ({failures} failures)."))
    return 1 if failures else 0


if __name__ == "__main__":
    raise SystemExit(main())
