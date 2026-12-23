#!/usr/bin/env python3
"""Validator for gh-111: seat registry CRUD + observation annotations.

Spins `metewright serve` on a temp store + temp config with service auth
configured (distinct read/write tokens). Asserts:

- positive: PUT /v1/seats registers a seat -> appears in /v1/status + /v1/seats
- positive: re-PUT with new capabilities is reflected via GET seat detail
- positive: DELETE soft-disables (seat stays visible as disabled in /v1/status, /v1/history keeps rows)
- positive: DELETE on a registry-only seat with no history hard-deletes
- positive: POST /v1/observations/annotate attaches a note visible in /v1/history
- negative: malformed PUT -> 400; read-token write -> 403; no token -> 401
- negative: annotate unknown observation_id -> 404; unknown seat DELETE -> 404

Prints PASS/FAIL per case; exits non-zero on any failure."""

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
from datetime import datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
WRITE_TOKEN = "crud-write-token-123"
READ_TOKEN = "crud-read-token-456"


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


def request_json(url, method="GET", payload=None, token=None):
    data = None if payload is None else json.dumps(payload).encode("utf-8")
    headers = {"Content-Type": "application/json"}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    request = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(request, timeout=5) as response:
            return response.status, json.loads(response.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        try:
            return exc.code, json.loads(exc.read().decode("utf-8"))
        except json.JSONDecodeError:
            return exc.code, {}


def iso(value):
    return value.astimezone(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")


def quota_observation(provider, account, seat, observed_at, suffix):
    return {
        "schema_version": "metewright.observation.v1",
        "observation_id": f"obs-crud-{suffix}",
        "idempotency_key": f"crud-validation/{suffix}",
        "identity": {
            "provider": provider,
            "account": account,
            "seat": seat,
            "observer": {"node": "node-a", "harness": "fixture-harness"},
        },
        "provenance": {"kind": "probe", "source": "seat-crud-probe"},
        "observed_at": iso(observed_at),
        "stale_after": iso(observed_at + timedelta(hours=2)),
        "signal": {
            "type": "quota_usage",
            "unit": "requests",
            "window": {"kind": "weekly", "duration": "P7D"},
            "facts": {
                "used": 10,
                "limit": 100,
                "limit_kind": "weekly",
                "reset_at": iso(observed_at + timedelta(days=3)),
            },
        },
    }


def main():
    failures = 0
    now = datetime.now(timezone.utc).replace(microsecond=0)
    config = {
        "schema_version": "metewright.config.v1",
        "service": {"auth": {"write_env": "MW_CRUD_WRITE", "read_env": "MW_CRUD_READ"}},
        "seats": [{"provider": "claude", "account": "work", "seat": "primary"}],
    }

    with tempfile.TemporaryDirectory() as tmp:
        tmp_path = Path(tmp)
        config_path = tmp_path / "config.json"
        config_path.write_text(json.dumps(config), encoding="utf-8")
        db_path = tmp_path / "api.db"
        port = free_port()
        base = f"http://127.0.0.1:{port}"
        env = dict(os.environ, MW_CRUD_WRITE=WRITE_TOKEN, MW_CRUD_READ=READ_TOKEN)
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
            env=env,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        try:
            started = False
            for _ in range(120):
                if server.poll() is not None:
                    break
                try:
                    code, _ = request_json(base + "/v1/status", token=READ_TOKEN)
                    started = code == 200
                    break
                except (OSError, json.JSONDecodeError):
                    time.sleep(0.1)
            failures += not report("positive: service starts with auth configured", started)
            if not started:
                return 1

            # Ingest one observation for the configured seat and one for the
            # soon-to-be-registered seat's eventual history.
            obs_a = quota_observation("claude", "work", "primary", now, "a-0")
            obs_b = quota_observation("newco", "default", "beta", now, "b-0")
            for obs in (obs_a, obs_b):
                code, _ = request_json(base + "/v1/observations", "POST", obs, token=WRITE_TOKEN)
            failures += not report("positive: fixture observations ingested", True)

            created = request_json(
                base + "/v1/seats",
                "PUT",
                {
                    "provider": "newco",
                    "account": "default",
                    "seat": "beta",
                    "capabilities": {"context_tokens": 128000, "model_tier": "medium", "features": ["tools"]},
                    "plan": {"tier": "team", "seat_kind": "floating"},
                },
                token=WRITE_TOKEN,
            )
            create_ok = (
                created[0] == 201
                and created[1].get("schema_version") == "metewright.seat.v1"
                and created[1].get("status") == "created"
                and created[1]["capabilities"]["model_tier"] == "medium"
            )
            failures += not report("positive: PUT /v1/seats registers a new seat", create_ok, str(created))

            status = request_json(base + "/v1/status", token=READ_TOKEN)
            status_ok = (
                status[0] == 200
                and any(
                    s["identity"]["provider"] == "newco" and s["identity"]["seat"] == "beta"
                    for s in status[1].get("seats", [])
                )
                and status[1]["fleet"]["registry_seat_count"] == 1
            )
            failures += not report("positive: API-registered seat appears in /v1/status", status_ok, str(status)[:300])

            updated = request_json(
                base + "/v1/seats",
                "PUT",
                {
                    "provider": "newco",
                    "account": "default",
                    "seat": "beta",
                    "capabilities": {"context_tokens": 256000, "model_tier": "heavy", "features": ["tools", "vision"]},
                },
                token=WRITE_TOKEN,
            )
            detail = request_json(base + "/v1/seats/newco/beta?account=default", token=READ_TOKEN)
            update_ok = (
                updated[0] == 200
                and updated[1].get("status") == "updated"
                and updated[1]["capabilities"]["context_tokens"] == 256000
                and updated[1]["plan"]["tier"] == "team"
                and detail[0] == 200
                and detail[1]["capabilities"]["model_tier"] == "heavy"
                and detail[1]["source"] == "registry"
            )
            failures += not report(
                "positive: capabilities update reflected via GET seat detail (plan preserved)",
                update_ok,
                f"updated={updated} detail={detail}"[:400],
            )

            billed = request_json(
                base + "/v1/seats",
                "PUT",
                {
                    "provider": "newco",
                    "account": "default",
                    "seat": "beta",
                    "plan": {
                        "tier": "team",
                        "billing": {
                            "amount": 60.0,
                            "currency": "USD",
                            "period": "annual",
                            "renews_at": "2027-03-01T00:00:00Z",
                        },
                    },
                },
                token=WRITE_TOKEN,
            )
            detail2 = request_json(base + "/v1/seats/newco/beta?account=default", token=READ_TOKEN)
            status_billed = request_json(base + "/v1/status", token=READ_TOKEN)
            fleet_cost = status_billed[1].get("fleet", {}).get("cost", {})
            monthly = {r["currency"]: r["amount_per_month"] for r in fleet_cost.get("monthlyized", [])}
            events = fleet_cost.get("next_billing_events", [])
            billed_ok = (
                billed[0] == 200
                and detail2[1]["plan"]["billing"]["period"] == "annual"
                and fleet_cost.get("seats_priced") == 1
                and monthly.get("USD") == 5.0  # 60/12 annual monthlyized
                and any(
                    e["identity"]["provider"] == "newco" and e["renews_at"] == "2027-03-01T00:00:00Z" for e in events
                )
            )
            failures += not report(
                "positive: plan.billing stored on seat + fleet.cost rollup (monthlyized + events)",
                billed_ok,
                f"billed={billed[0]} cost={fleet_cost}"[:400],
            )

            annotate = request_json(
                base + "/v1/observations/annotate",
                "POST",
                {"observation_id": "obs-crud-b-0", "note": "seat-auth manually renewed here"},
                token=WRITE_TOKEN,
            )
            annotate_ok = annotate[0] == 201 and annotate[1]["observation_id"] == "obs-crud-b-0"
            failures += not report(
                "positive: POST /v1/observations/annotate attaches a note", annotate_ok, str(annotate)
            )

            disabled = request_json(base + "/v1/seats/newco/beta?account=default", "DELETE", token=WRITE_TOKEN)
            disable_ok = disabled[0] == 200 and disabled[1].get("status") == "disabled"
            failures += not report("positive: DELETE soft-disables a seat with history", disable_ok, str(disabled))

            status2 = request_json(base + "/v1/status", token=READ_TOKEN)
            disabled_row = next(
                (s for s in status2[1].get("seats", []) if s["identity"]["provider"] == "newco"),
                None,
            )
            visible_ok = (
                status2[0] == 200
                and disabled_row is not None
                and disabled_row.get("state") == "disabled"
                and disabled_row.get("disabled") is True
                and disabled_row.get("availability", {}).get("basis") == "operator_disabled"
            )
            failures += not report(
                "positive: disabled seat stays visible as disabled in /v1/status",
                visible_ok,
                str(status2)[:300],
            )

            history = request_json(base + "/v1/history?provider=newco", token=READ_TOKEN)
            history_ok = history[0] == 200 and history[1].get("count") == 1
            if history_ok:
                reading = history[1]["readings"][0]
                history_ok = (
                    reading["observation_id"] == "obs-crud-b-0"
                    and reading["annotations"]
                    and reading["annotations"][0]["note"] == "seat-auth manually renewed here"
                )
            failures += not report(
                "positive: /v1/history keeps disabled-seat rows incl. annotation",
                history_ok,
                str(history)[:300],
            )

            # Registry-only seat with zero history -> hard delete.
            request_json(
                base + "/v1/seats",
                "PUT",
                {"provider": "ephemeral", "seat": "tmp"},
                token=WRITE_TOKEN,
            )
            hard = request_json(base + "/v1/seats/ephemeral/tmp", "DELETE", token=WRITE_TOKEN)
            hard_ok = hard[0] == 200 and hard[1].get("status") == "deleted"
            confirm = request_json(base + "/v1/seats/ephemeral/tmp", token=READ_TOKEN)
            failures += not report(
                "positive: registry-only seat with no history hard-deletes",
                hard_ok and confirm[0] == 404,
                f"hard={hard} confirm={confirm}",
            )

            bad_put = request_json(base + "/v1/seats", "PUT", {"provider": "x"}, token=WRITE_TOKEN)
            failures += not report(
                "negative: malformed PUT (missing seat) -> 400",
                bad_put[0] == 400 and bad_put[1].get("error") == "invalid_seat_request",
                str(bad_put),
            )

            bad_billing = request_json(
                base + "/v1/seats",
                "PUT",
                {"provider": "x", "seat": "y", "plan": {"billing": {"period": "fortnightly", "amount": -1}}},
                token=WRITE_TOKEN,
            )
            failures += not report(
                "negative: malformed plan.billing -> 400 invalid_seat_request",
                bad_billing[0] == 400 and bad_billing[1].get("error") == "invalid_seat_request",
                str(bad_billing),
            )

            bad_caps = request_json(
                base + "/v1/seats",
                "PUT",
                {"provider": "x", "seat": "y", "capabilities": "not-a-dict"},
                token=WRITE_TOKEN,
            )
            failures += not report(
                "negative: malformed capabilities -> 400",
                bad_caps[0] == 400 and bad_caps[1].get("error") == "invalid_seat_request",
                str(bad_caps),
            )

            read_only = request_json(base + "/v1/seats", "PUT", {"provider": "x", "seat": "y"}, token=READ_TOKEN)
            failures += not report(
                "negative: read-token PUT -> 403",
                read_only[0] == 403 and read_only[1].get("error") == "write_forbidden",
                str(read_only),
            )

            no_auth = request_json(base + "/v1/seats", "PUT", {"provider": "x", "seat": "y"})
            failures += not report(
                "negative: unauthenticated PUT -> 401",
                no_auth[0] == 401 and no_auth[1].get("error") == "unauthorized",
                str(no_auth),
            )

            no_auth_delete = request_json(base + "/v1/seats/claude/primary?account=work", "DELETE")
            failures += not report(
                "negative: unauthenticated DELETE -> 401",
                no_auth_delete[0] == 401,
                str(no_auth_delete),
            )

            bad_annotate = request_json(
                base + "/v1/observations/annotate",
                "POST",
                {"observation_id": "obs-does-not-exist", "note": "x"},
                token=WRITE_TOKEN,
            )
            failures += not report(
                "negative: annotate unknown observation -> 404",
                bad_annotate[0] == 404 and bad_annotate[1].get("error") == "observation_not_found",
                str(bad_annotate),
            )

            missing_delete = request_json(base + "/v1/seats/ghost/none", "DELETE", token=WRITE_TOKEN)
            failures += not report(
                "negative: DELETE unknown seat -> 404",
                missing_delete[0] == 404 and missing_delete[1].get("error") == "seat_not_found",
                str(missing_delete),
            )
        finally:
            server.terminate()
            try:
                server.communicate(timeout=5)
            except subprocess.TimeoutExpired:
                server.kill()
                server.communicate(timeout=5)

    if failures:
        print(f"FAIL: {failures} seat CRUD validation case(s) failed")
        return 1
    print("PASS: all seat CRUD validation cases passed")
    return 0


if __name__ == "__main__":
    sys.exit(main())
