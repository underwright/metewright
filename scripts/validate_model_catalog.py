#!/usr/bin/env python3
"""Validator for gh-203: versioned model/provider/harness entitlement catalog.

Spins `metewright serve` on a temp SQLite store with read/write bearer auth and
uses only pinned synthetic catalog fixtures. The fixtures model two providers,
API-vs-subscription routes, a priced model, an unpriced model, and a retired
model.

Positive coverage:
- imports pinned fixtures for two providers and lists candidates with
  accessible/not-accessible/unknown overlay states;
- every priced field carries source URL, fetched-at, effective-date, and
  declared/observed provenance;
- a synthetic subscription entitlement makes the subscription-route candidate
  accessible while the same model's API route remains not-accessible under that
  entitlement;
- snapshot diff/export compares N and N+1;
- org override applies to the current view immediately, survives a
  public-catalog refresh, and does not rewrite a named historical snapshot;
- retired model remains queryable historically but is not offered as current.

Negative coverage:
- an unknown price stays unknown/null end-to-end in API and CLI and is never
  rendered as zero;
- public refresh does not clobber the tenant/org override;
- malformed provenance and credential-like fields are rejected with 422;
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
import urllib.parse
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
WRITE_TOKEN = "catalog-write-token-123"
READ_TOKEN = "catalog-read-token-456"
TENANT = "factory"
MEMBER = "member-catalog"
SOURCE_URL = "https://example.invalid/pinned-model-catalog"
FETCHED_AT = "2026-12-01T00:00:00Z"
EFFECTIVE_DATE = "2026-12-01"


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


def request_json(url, method="GET", payload=None, token=None, tenant=TENANT, member=MEMBER):
    data = None if payload is None else json.dumps(payload).encode("utf-8")
    headers = {"Content-Type": "application/json"}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    if tenant:
        headers["X-Metewright-Tenant"] = tenant
    if member:
        headers["X-Metewright-Member"] = member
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


def provenance(kind="declared", source_url=SOURCE_URL):
    return {
        "kind": kind,
        "source": "synthetic-provider-docs",
        "source_url": source_url,
        "fetched_at": FETCHED_AT,
        "effective_date": EFFECTIVE_DATE,
    }


def field(value, kind="declared"):
    return {"value": value, "provenance": provenance(kind)}


def candidate(provider, route, model, harness, account, seat, lifecycle, fields, *, version="2026-01"):
    return {
        "provider": provider,
        "route": route,
        "deployment": "pinned-fixture-deployment",
        "model": {"id": model, "version": version},
        "harness": {"id": harness, "version": "1.0"},
        "entitlement": {"provider": provider, "account": account, "seat": seat},
        "configuration": {"region": "us-test-1"},
        "lifecycle": lifecycle,
        "fields": fields,
    }


def catalog_document(price=3.5, include_retired=True):
    alpha_fields = {
        "context_tokens": field(200000),
        "output_tokens": field(8192),
        "modalities": field(["text", "image"]),
        "tool_support": field(True),
        "reasoning_levels": field(["low", "medium", "high"]),
        "caching": field({"supported": True, "mode": "explicit"}),
        "price_input_usd_per_mtok": field(price),
        "price_output_usd_per_mtok": field(15.0),
    }
    beta_fields = {
        "context_tokens": field(128000),
        "output_tokens": field(4096),
        "modalities": field(["text"]),
        "tool_support": field(False),
        "reasoning_levels": field(["standard"]),
        "caching": field({"supported": False}),
        # Deliberately no price fields: the provider has not published pricing.
    }
    candidates = [
        candidate("alpha", "subscription", "alpha-pro", "alpha-cli", "acct-alpha", "primary", "current", alpha_fields),
        candidate("alpha", "api", "alpha-pro", "alpha-cli", "acct-alpha", "primary", "current", alpha_fields),
        candidate("beta", "subscription", "beta-max", "beta-cli", "acct-beta", "primary", "current", beta_fields),
    ]
    if include_retired:
        candidates.append(
            candidate(
                "alpha",
                "subscription",
                "alpha-old",
                "alpha-cli",
                "acct-alpha",
                "primary",
                "retired",
                alpha_fields,
                version="2025-06",
            )
        )
    return {
        "schema_version": "metewright.model-catalog-import.v1",
        "source": {
            "adapter": "provider-docs",
            "source_url": SOURCE_URL,
            "license": "synthetic-fixture",
            "fetched_at": FETCHED_AT,
        },
        "candidates": candidates,
    }


def entitlement_doc():
    return {
        "tenant_id": TENANT,
        "entitlement_id": "ent-alpha-catalog",
        "owner_member_id": MEMBER,
        "provider": "alpha",
        "account": "acct-alpha",
        "seat": "primary",
        "plan": {"name": "synthetic-subscription"},
        "ownership_type": "personal",
        "authorized_scope": {"purpose": "synthetic-validation"},
        "permitted_execution_identities": [{"harness": "alpha-cli", "node": "node-a"}],
        "model_harness_mappings": [{"model": "alpha-pro", "harness": "alpha-cli"}],
        "collection_source": {"kind": "synthetic-probe", "probe": "fixture"},
        "windows": [],
        "declared_cost": {"amount": 20, "currency": "USD", "period": "monthly"},
        "policy": {"mode": "private", "state": "enabled", "shared_with_member_ids": []},
    }


def member_doc():
    return {
        "tenant_id": TENANT,
        "member_id": MEMBER,
        "kind": "member",
        "display_name": "Synthetic Catalog Member",
        "metadata": {"synthetic": True},
    }


def run_cli(args, cwd=ROOT):
    completed = subprocess.run(
        [*cli_command(), *args],
        cwd=cwd,
        text=True,
        capture_output=True,
        timeout=20,
    )
    return completed.returncode, completed.stdout, completed.stderr


def candidate_by(candidates, provider, route, model):
    for row in candidates:
        if row.get("provider") == provider and row.get("route") == route and row.get("model", {}).get("id") == model:
            return row
    return None


def field_entries_provenanced(row):
    fields = row.get("fields") or {}
    required = {"kind", "source_url", "fetched_at", "effective_date"}
    return all(
        isinstance(entry, dict)
        and isinstance(entry.get("provenance"), dict)
        and required <= set(entry["provenance"])
        and entry["provenance"]["kind"] in {"declared", "observed", "override"}
        for entry in fields.values()
    )


def pricing_unknown(row):
    pricing = row.get("pricing") or {}
    input_price = pricing.get("input_usd_per_mtok") or {}
    output_price = pricing.get("output_usd_per_mtok") or {}
    return (
        input_price.get("status") == "unknown"
        and input_price.get("value") is None
        and input_price.get("value") != 0
        and output_price.get("status") == "unknown"
        and output_price.get("value") is None
    )


def main():
    failures = 0
    config = {
        "schema_version": "metewright.config.v1",
        "service": {"auth": {"write_env": "MW_CATALOG_WRITE", "read_env": "MW_CATALOG_READ"}},
        "seats": [],
    }
    with tempfile.TemporaryDirectory() as tmp:
        tmp_path = Path(tmp)
        config_path = tmp_path / "config.json"
        config_path.write_text(json.dumps(config), encoding="utf-8")
        db_path = tmp_path / "catalog.db"
        port = free_port()
        base = f"http://127.0.0.1:{port}"
        env = dict(os.environ, MW_CATALOG_WRITE=WRITE_TOKEN, MW_CATALOG_READ=READ_TOKEN)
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
                code, _ = request_json(f"{base}/v1/status", token=READ_TOKEN)
                if code == 200:
                    started = True
                    break
                time.sleep(0.05)
            if not report("server starts", started):
                failures += 1
                return 1

            code, body = request_json(
                f"{base}/v1/catalog/import", method="POST", payload=catalog_document(), token=None
            )
            if not report("unauthenticated catalog import rejected", code == 401, f"HTTP {code}"):
                failures += 1
            code, body = request_json(
                f"{base}/v1/catalog/import", method="POST", payload=catalog_document(), token=READ_TOKEN
            )
            if not report("read token cannot import catalog", code == 403, f"HTTP {code}"):
                failures += 1

            malformed = catalog_document()
            del malformed["candidates"][0]["fields"]["context_tokens"]["provenance"]["source_url"]
            code, body = request_json(f"{base}/v1/catalog/import", method="POST", payload=malformed, token=WRITE_TOKEN)
            if not report("catalog import without complete provenance rejected", code == 422, f"HTTP {code}"):
                failures += 1
            secretbearing = catalog_document()
            secretbearing["candidates"][0]["configuration"]["api_key"] = "synthetic-not-a-real-secret"
            code, body = request_json(
                f"{base}/v1/catalog/import", method="POST", payload=secretbearing, token=WRITE_TOKEN
            )
            if not report("catalog import with credential-like field rejected", code == 422, f"HTTP {code}"):
                failures += 1

            snapshot_n = catalog_document(price=3.5, include_retired=True)
            code, body = request_json(f"{base}/v1/catalog/import", method="POST", payload=snapshot_n, token=WRITE_TOKEN)
            ok = code in {200, 201} and body.get("snapshot_id") and body.get("candidate_count") == 4
            if not report("pinned catalog snapshot imports for two providers", ok, f"HTTP {code}"):
                failures += 1
                return 1
            snapshot_n_id = body["snapshot_id"]

            code, body = request_json(
                f"{base}/v1/portfolio/members", method="PUT", payload=member_doc(), token=WRITE_TOKEN
            )
            if not report("synthetic portfolio member registers", code in {200, 201}, f"HTTP {code}"):
                failures += 1
            code, body = request_json(
                f"{base}/v1/portfolio/entitlements", method="PUT", payload=entitlement_doc(), token=WRITE_TOKEN
            )
            if not report("synthetic entitlement overlay registers", code in {200, 201}, f"HTTP {code}"):
                failures += 1

            query = urllib.parse.urlencode({"snapshot": snapshot_n_id})
            code, body = request_json(f"{base}/v1/catalog/candidates?{query}", token=READ_TOKEN)
            candidates = body.get("candidates", [])
            alpha_sub = candidate_by(candidates, "alpha", "subscription", "alpha-pro")
            alpha_api = candidate_by(candidates, "alpha", "api", "alpha-pro")
            beta_sub = candidate_by(candidates, "beta", "subscription", "beta-max")
            alpha_old = candidate_by(candidates, "alpha", "subscription", "alpha-old")
            ok = (
                code == 200
                and len(candidates) == 4
                and alpha_sub is not None
                and alpha_api is not None
                and beta_sub is not None
            )
            if not report("catalog candidates list through API", ok, f"HTTP {code}, count={len(candidates)}"):
                failures += 1
                return 1

            ok = alpha_sub.get("accessibility", {}).get("status") == "accessible"
            if not report("subscription-route candidate is accessible", ok, str(alpha_sub.get("accessibility"))):
                failures += 1
            ok = alpha_api.get("accessibility", {}).get("status") == "not-accessible"
            if not report(
                "API-route candidate is not accessible under subscription", ok, str(alpha_api.get("accessibility"))
            ):
                failures += 1
            ok = beta_sub.get("accessibility", {}).get("status") == "unknown"
            if not report("candidate without entitlement stays unknown", ok, str(beta_sub.get("accessibility"))):
                failures += 1

            if not report("every catalog field has provenance", field_entries_provenanced(alpha_sub)):
                failures += 1
            if not report(
                "unknown price remains unknown in API", pricing_unknown(beta_sub), str(beta_sub.get("pricing"))
            ):
                failures += 1
            if not report(
                "retired model is not offered as current", alpha_old is not None and alpha_old.get("offerable") is False
            ):
                failures += 1

            cli_code, stdout, stderr = run_cli(
                [
                    "catalog",
                    "list",
                    "--db",
                    str(db_path),
                    "--config",
                    str(config_path),
                    "--snapshot",
                    snapshot_n_id,
                    "--json",
                ]
            )
            cli_doc = json.loads(stdout) if cli_code == 0 and stdout.strip() else {}
            cli_beta = candidate_by(cli_doc.get("candidates", []), "beta", "subscription", "beta-max")
            ok = cli_code == 0 and cli_beta is not None and pricing_unknown(cli_beta)
            if not report("unknown price remains unknown in CLI", ok, f"rc={cli_code} stderr={stderr.strip()}"):
                failures += 1

            alpha_candidate_key = alpha_sub["candidate_id"]
            override_doc = {
                "schema_version": "metewright.model-catalog-override.v1",
                "tenant_id": TENANT,
                "candidate_key": alpha_candidate_key,
                "fields": {
                    "price_input_usd_per_mtok": {
                        "value": 7.77,
                        "provenance": {
                            "kind": "override",
                            "source": "synthetic-operator",
                            "source_url": "operator://synthetic-override",
                            "fetched_at": "2026-12-02T00:00:00Z",
                            "effective_date": "2026-12-02",
                        },
                    }
                },
                "reason": "synthetic negotiated price",
            }
            wrong_tenant = json.loads(json.dumps(override_doc))
            wrong_tenant["tenant_id"] = "other-tenant"
            code, body = request_json(
                f"{base}/v1/catalog/overrides", method="POST", payload=wrong_tenant, token=WRITE_TOKEN
            )
            if not report("cross-tenant catalog override rejected", code == 403, f"HTTP {code}"):
                failures += 1

            time.sleep(0.02)
            code, body = request_json(
                f"{base}/v1/catalog/overrides", method="POST", payload=override_doc, token=WRITE_TOKEN
            )
            if not report("tenant/org override appends", code in {200, 201}, f"HTTP {code}"):
                failures += 1

            code, body = request_json(f"{base}/v1/catalog/candidates", token=READ_TOKEN)
            current = candidate_by(body.get("candidates", []), "alpha", "subscription", "alpha-pro") or {}
            current_price = (current.get("fields", {}).get("price_input_usd_per_mtok") or {}).get("value")
            if not report(
                "tenant/org override applies to current view immediately",
                code == 200 and current_price == 7.77,
                f"HTTP {code} value={current_price}",
            ):
                failures += 1

            query = urllib.parse.urlencode({"snapshot": snapshot_n_id})
            code, body = request_json(f"{base}/v1/catalog/candidates?{query}", token=READ_TOKEN)
            historical_pricing = candidate_by(body.get("candidates", []), "alpha", "subscription", "alpha-pro") or {}
            historical_price = (historical_pricing.get("fields", {}).get("price_input_usd_per_mtok") or {}).get("value")
            if not report(
                "newer override does not rewrite named historical snapshot",
                code == 200 and historical_price == 3.5,
                f"HTTP {code} value={historical_price}",
            ):
                failures += 1

            time.sleep(0.02)
            snapshot_n1 = catalog_document(price=4.25, include_retired=False)
            code, body = request_json(
                f"{base}/v1/catalog/import", method="POST", payload=snapshot_n1, token=WRITE_TOKEN
            )
            ok = code in {200, 201} and body.get("snapshot_id") and body.get("snapshot_id") != snapshot_n_id
            if not report("public catalog refresh imports as new snapshot", ok, f"HTTP {code}"):
                failures += 1
                return 1
            snapshot_n1_id = body["snapshot_id"]

            query = urllib.parse.urlencode({"snapshot": snapshot_n1_id})
            code, body = request_json(f"{base}/v1/catalog/candidates?{query}", token=READ_TOKEN)
            refreshed = candidate_by(body.get("candidates", []), "alpha", "subscription", "alpha-pro") or {}
            overridden = (refreshed.get("fields", {}).get("price_input_usd_per_mtok") or {}).get("value") == 7.77
            provenance_kind = (
                (refreshed.get("fields", {}).get("price_input_usd_per_mtok") or {}).get("provenance") or {}
            ).get("kind")
            ok = code == 200 and overridden and provenance_kind == "override"
            if not report(
                "public refresh does not clobber org override",
                ok,
                str(refreshed.get("fields", {}).get("price_input_usd_per_mtok")),
            ):
                failures += 1

            query = urllib.parse.urlencode({"snapshot": snapshot_n_id})
            code, body = request_json(f"{base}/v1/catalog/candidates?{query}", token=READ_TOKEN)
            historical = candidate_by(body.get("candidates", []), "alpha", "subscription", "alpha-old")
            ok = code == 200 and historical is not None and historical.get("lifecycle") == "retired"
            if not report("retired model remains queryable in historical snapshot", ok, f"HTTP {code}"):
                failures += 1

            query = urllib.parse.urlencode({"from": snapshot_n_id, "to": snapshot_n1_id})
            code, body = request_json(f"{base}/v1/catalog/diff?{query}", token=READ_TOKEN)
            changed_keys = {row.get("candidate_key") for row in body.get("changed", [])}
            removed_keys = {row.get("candidate_key") for row in body.get("removed", [])}
            ok = (
                code == 200
                and alpha_candidate_key in changed_keys
                and any(alpha_candidate_key not in key for key in removed_keys)
            )
            if not report(
                "snapshot diff/export identifies price change and retired removal",
                ok,
                f"HTTP {code} summary={body.get('summary')}",
            ):
                failures += 1

            cli_code, stdout, stderr = run_cli(
                [
                    "catalog",
                    "diff",
                    "--db",
                    str(db_path),
                    "--config",
                    str(config_path),
                    "--from",
                    snapshot_n_id,
                    "--to",
                    snapshot_n1_id,
                    "--json",
                ]
            )
            cli_diff = json.loads(stdout) if cli_code == 0 and stdout.strip() else {}
            ok = (
                cli_code == 0
                and cli_diff.get("from_snapshot") == snapshot_n_id
                and cli_diff.get("to_snapshot") == snapshot_n1_id
            )
            if not report("CLI snapshot diff export works", ok, f"rc={cli_code} stderr={stderr.strip()}"):
                failures += 1

            code, body = request_json(f"{base}/v1/catalog/snapshots", token=READ_TOKEN)
            ids = {row.get("snapshot_id") for row in body.get("snapshots", [])}
            ok = code == 200 and {snapshot_n_id, snapshot_n1_id} <= ids
            if not report("historical snapshots are retained", ok, f"HTTP {code}"):
                failures += 1
        finally:
            server.terminate()
            try:
                server.wait(timeout=5)
            except subprocess.TimeoutExpired:
                server.kill()
    print(f"Model catalog validation {'passed' if failures == 0 else 'failed'}.")
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())
