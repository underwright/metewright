#!/usr/bin/env python3
"""Validator for use-it-or-lose-it credit expiry capacity (gh-154).

Cases:
  1. positive: credit_balance observations schema-validate and a 2-point burn
     series projects unspent-credit evaporation before expires_at.
  2. positive: `metewright attest --signal-type credit_balance` is accepted,
     journaled, derived, and visible through /v1/status.
  3. positive: /v1/forecast exposes the evaporation warning and a credit_expiry
     timeline event distinct from quota_window_reset.
  4. positive: /v1/quotas shows credit expiry in an expiry field, not as reset.
  5. negative: past expires_at derives expired even while quota headroom
     remains; the quota reset stays visible separately in /v1/status.
  6. negative: missing expires_at stays unknown — rollover is never assumed.
  7. negative: a credit_balance signal without facts.remaining is schema-rejected.

Requirements: run from the repo root with the development venv active. The
server fixture is local-only and uses a temporary journal/config. Prints
PASS/FAIL per case and exits non-zero on any failure.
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
sys.path.insert(0, str(ROOT))

RESULTS = []


def report(name, ok, detail=""):
    RESULTS.append((name, ok))
    print(f"{'PASS' if ok else 'FAIL'} {name}{': ' + detail if detail else ''}")


def iso(value):
    return value.astimezone(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")


def free_port():
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def request_json(url):
    try:
        with urllib.request.urlopen(url, timeout=10) as response:
            return response.status, json.loads(response.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        try:
            return exc.code, json.loads(exc.read().decode("utf-8"))
        except json.JSONDecodeError:
            return exc.code, {}


def request_text(url):
    try:
        with urllib.request.urlopen(url, timeout=10) as response:
            return response.status, response.read().decode("utf-8")
    except urllib.error.HTTPError as exc:
        return exc.code, exc.read().decode("utf-8")


def post_json(url, payload):
    request = urllib.request.Request(
        url,
        data=json.dumps(payload).encode("utf-8"),
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(request, timeout=10) as response:
            return response.status, json.loads(response.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        try:
            return exc.code, json.loads(exc.read().decode("utf-8"))
        except json.JSONDecodeError:
            return exc.code, {}


def cli_command():
    # Invoke the checkout under test, not an operator/pipx install elsewhere on PATH.
    return [sys.executable, "-m", "metewright.cli"]


def cli_env():
    env = os.environ.copy()
    env["PYTHONPATH"] = str(ROOT) + (os.pathsep + env["PYTHONPATH"] if env.get("PYTHONPATH") else "")
    return env


def stop_server(server):
    server.terminate()
    try:
        server.communicate(timeout=5)
    except subprocess.TimeoutExpired:
        server.kill()
        server.communicate(timeout=5)


def main() -> int:
    try:
        from jsonschema import Draft202012Validator, FormatChecker

        from metewright.derive import derive_state, snapshot_document
        from metewright.forecast import credit_forecast
        from metewright.probes import base_observation
        from metewright.store import ObservationStore
        from metewright.validation import validate_observation
    except ImportError as exc:
        print(f"FAIL metewright package not importable: {exc}; run from the repo root with the venv active")
        return 1

    now = datetime.now(timezone.utc).replace(microsecond=0)
    expiry = now + timedelta(days=3)

    def credit(seat, remaining, expires_at, observed_at, pool="signup"):
        facts = {"remaining": remaining, "pool": pool}
        if expires_at != "omit":
            facts["expires_at"] = expires_at
        return base_observation(
            {
                "provider": "qoder",
                "account": "lab",
                "seat": seat,
                "observed_at": iso(observed_at),
                "stale_after": iso(now + timedelta(hours=2)),
            },
            {
                "type": "credit_balance",
                "unit": "credits",
                "window": {"kind": "unknown", "duration": None},
                "facts": facts,
            },
            "probe",
            "validate-credit-expiry",
        )

    def quota(seat, observed_at):
        return base_observation(
            {
                "provider": "qoder",
                "account": "lab",
                "seat": seat,
                "observed_at": iso(observed_at),
                "stale_after": iso(now + timedelta(hours=2)),
            },
            {
                "type": "quota_usage",
                "unit": "requests",
                "window": {"kind": "rolling", "duration": "PT5H"},
                "facts": {"used": 10, "limit": 100, "reset_at": iso(now + timedelta(hours=5))},
            },
            "probe",
            "validate-credit-expiry",
        )

    # 1. positive: 130 -> 120 over two days is 5 credits/day. With three days
    # to expiry, ~15 are spent and ~105 evaporate unused.
    series = [
        credit("positive", 130, iso(expiry), now - timedelta(days=2)),
        credit("positive", 120, iso(expiry), now),
    ]
    schema_errors = [error for row in series for error in validate_observation(row)]
    projection = credit_forecast(series, now)[0]
    report(
        "positive: credit_balance schema-valid and evaporation projected from burn history",
        not schema_errors
        and projection["status"] == "evaporation_projected"
        and abs(projection["burn_rate_per_day"] - 5.0) < 0.1
        and abs(projection["projected_evaporation"] - 105.0) < 0.5
        and projection["warning"]
        and "wasted" in projection["warning"],
        f"schema_errors={schema_errors}; projection={projection}",
    )

    snapshot_schema = json.loads((ROOT / "schemas" / "snapshot.schema.json").read_text(encoding="utf-8"))
    snapshot_validator = Draft202012Validator(snapshot_schema, format_checker=FormatChecker())
    credit_snapshot = snapshot_document(("qoder", "lab", "positive"), series, now)
    snapshot_errors = sorted(error.message for error in snapshot_validator.iter_errors(credit_snapshot))
    report(
        "positive: snapshot schema carries credit rows distinct from quota windows",
        not snapshot_errors
        and credit_snapshot["credits"]
        and credit_snapshot["credits"][0]["expires_at"] == iso(expiry)
        and credit_snapshot["reset_at"]["value"] is None,
        "; ".join(snapshot_errors) or f"snapshot={credit_snapshot}",
    )

    # Negative schema contract: remaining is the one required balance fact.
    missing_remaining = credit("bad-schema", None, iso(expiry), now)
    del missing_remaining["signal"]["facts"]["remaining"]
    report(
        "negative: credit_balance without facts.remaining is schema-rejected",
        bool(validate_observation(missing_remaining)),
    )

    tmp = Path(tempfile.mkdtemp(prefix="mw-credit-expiry-"))
    db = tmp / "mw.db"
    config_path = tmp / "config.json"
    seat_names = ["positive", "expired", "missing-expiry", "manual", "api"]
    config = {
        "schema_version": "metewright.config.v1",
        "seats": [{"provider": "qoder", "account": "lab", "seat": seat} for seat in seat_names],
    }
    config_path.write_text(json.dumps(config), encoding="utf-8")

    store = ObservationStore(db)
    for row in series:
        store.ingest(row)
    expired_credit = credit("expired", 50, iso(now - timedelta(minutes=5)), now)
    missing_expiry_credit = credit("missing-expiry", 33, "omit", now)
    store.ingest(quota("expired", now))
    store.ingest(expired_credit)
    store.ingest(missing_expiry_credit)
    store.close()

    # Direct derivation mirrors the API derivation path and gives precise
    # negative evidence before the server surface is checked.
    store = ObservationStore(db)
    expired_rows = store.observations_for_identity("qoder", "lab", "expired")
    missing_rows = store.observations_for_identity("qoder", "lab", "missing-expiry")
    expired_derived = derive_state(expired_rows, datetime.now(timezone.utc))
    missing_derived = derive_state(missing_rows, datetime.now(timezone.utc))
    report(
        "negative: past expires_at derives expired despite quota headroom",
        expired_derived["state"] == "expired" and expired_derived["reset_at"] is None,
        f"derived={expired_derived}",
    )
    report(
        "negative: missing expires_at derives unknown, never assumed rollover",
        missing_derived["state"] == "unknown",
        f"derived={missing_derived}",
    )
    store.close()

    # 2. positive: manual attestation accepts the new signal type end-to-end.
    manual_expiry = iso(datetime.now(timezone.utc) + timedelta(days=2))
    attest = subprocess.run(
        [
            *cli_command(),
            "attest",
            "--db",
            str(db),
            "--config",
            str(config_path),
            "--provider",
            "qoder",
            "--account",
            "lab",
            "--seat",
            "manual",
            "--signal-type",
            "credit_balance",
            "--remaining",
            "42",
            "--expires-at",
            manual_expiry,
            "--pool",
            "manual_bonus",
            "--unit",
            "credits",
        ],
        capture_output=True,
        text=True,
        timeout=20,
        env=cli_env(),
    )
    try:
        attest_doc = json.loads(attest.stdout) if attest.stdout.strip() else {}
    except json.JSONDecodeError:
        attest_doc = {}
    report(
        "positive: metewright attest accepts and journals credit_balance",
        attest.returncode == 0 and attest_doc.get("accepted") is True,
        f"rc={attest.returncode} stdout={attest.stdout.strip()} stderr={attest.stderr.strip()}",
    )

    # Exercise the real HTTP surfaces against the temporary journal.
    port = free_port()
    server = subprocess.Popen(
        [
            *cli_command(),
            "serve",
            "--db",
            str(db),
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
        env=cli_env(),
    )
    base = f"http://127.0.0.1:{port}"
    ready = False
    try:
        for _ in range(150):
            if server.poll() is not None:
                break
            try:
                code, _ = request_json(base + "/v1/status")
                if code == 200:
                    ready = True
                    break
            except (OSError, json.JSONDecodeError):
                time.sleep(0.1)
            time.sleep(0.05)
        report("positive: local validation server started", ready)

        api_credit = credit(
            "api",
            43,
            iso(datetime.now(timezone.utc) + timedelta(days=2)),
            datetime.now(timezone.utc).replace(microsecond=0),
            pool="manual_bonus",
        )
        post_code, post_body = post_json(base + "/v1/observations", api_credit)
        report(
            "positive: POST /v1/observations accepts credit_balance",
            post_code == 201 and post_body.get("status") == "ingested",
            f"code={post_code} body={post_body}",
        )

        status_code, status = request_json(base + "/v1/status")
        forecast_code, forecast = request_json(base + "/v1/forecast?horizon=4d")
        quotas_code, quotas = request_json(base + "/v1/quotas")
        dashboard_code, dashboard_html = request_text(base + "/")
        snap_code, snap = request_json(base + "/v1/snapshots?at=" + iso(datetime.now(timezone.utc)))

        def seat_doc(document, seat):
            return next((item for item in document.get("seats", []) if item["identity"]["seat"] == seat), {})

        positive_status = seat_doc(status, "positive")
        expired_status = seat_doc(status, "expired")
        missing_status = seat_doc(status, "missing-expiry")
        manual_status = seat_doc(status, "manual")

        report(
            "positive: /v1/status carries credit rows and manual attestation derives available",
            status_code == 200
            and positive_status.get("credits")
            and positive_status["credits"][0].get("expires_at")
            and manual_status.get("state") == "available"
            and manual_status.get("credits")
            and manual_status["credits"][0].get("pool") == "manual_bonus",
            f"positive={positive_status}; manual={manual_status}",
        )
        report(
            "negative: /v1/status keeps expired credit distinct from pending quota reset",
            expired_status.get("state") == "expired"
            and expired_status.get("reset_at") is None
            and expired_status.get("credits")
            and expired_status["credits"][0].get("expiry") == "expired"
            and expired_status.get("availability", {}).get("basis") == "credits_expired"
            and expired_status.get("windows")
            and expired_status["windows"][0].get("reset_at"),
            f"expired={expired_status}",
        )
        report(
            "negative: /v1/status keeps missing credit expiry unknown",
            missing_status.get("state") == "unknown"
            and missing_status.get("credits")
            and missing_status["credits"][0].get("expiry") == "unknown"
            and missing_status.get("availability", {}).get("basis") == "insufficient_evidence",
            f"missing={missing_status}",
        )

        positive_forecast = seat_doc(forecast, "positive")
        credit_inference = (positive_forecast.get("inference") or {}).get("credit_evaporation") or []
        events = {(item.get("event"), item.get("type")) for item in positive_forecast.get("timeline", [])}
        report(
            "positive: /v1/forecast reports credit evaporation inference and expiry timeline fact",
            forecast_code == 200
            and credit_inference
            and credit_inference[0].get("warning")
            and credit_inference[0].get("projected_evaporation", 0) > 100
            and ("credit_expiry", "fact") in events,
            f"forecast={positive_forecast}",
        )

        rows = quotas.get("seats", [])
        credit_rows = [row for row in rows if row.get("type") == "credit" and row.get("seat", "").endswith("/positive")]
        expired_quota_rows = [
            row for row in rows if row.get("type") == "quota" and row.get("seat", "").endswith("/expired")
        ]
        report(
            "positive: dashboard shows credit expiry distinctly from window resets",
            dashboard_code == 200
            and "Window resets / credit expiry" in dashboard_html
            and "credit signup expires" in dashboard_html,
            f"code={dashboard_code}",
        )
        snap_rows = {row["identity"]["seat"]: row for row in snap.get("seats", [])}
        report(
            "positive: /v1/snapshots point-in-time rows carry credit evidence",
            snap_code == 200
            and snap_rows.get("positive", {}).get("credits")
            and snap_rows["positive"]["credits"][0].get("expires_at")
            and snap_rows.get("expired", {}).get("credits")
            and snap_rows["expired"]["credits"][0].get("expiry") == "expired",
            f"code={snap_code} seats={sorted(snap_rows)}",
        )
        report(
            "positive: /v1/quotas shows expiry separately from quota reset",
            quotas_code == 200
            and credit_rows
            and credit_rows[0].get("expires_at")
            and credit_rows[0].get("reset_at") == "-"
            and expired_quota_rows
            and expired_quota_rows[0].get("reset_at") != "-"
            and expired_quota_rows[0].get("expires_at") == "-",
            f"credit_rows={credit_rows}; expired_quota_rows={expired_quota_rows}",
        )
    finally:
        stop_server(server)

    failures = sum(1 for _, ok in RESULTS if not ok)
    if failures:
        print(f"FAIL: {failures} credit-expiry validation case(s) failed")
        return 1
    print("PASS: all credit-expiry validation cases")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
