#!/usr/bin/env python3
"""Validator for #208: gateway metrics ingest + FinOps/calendar exports.

Synthetic fixtures only (no live provider credentials, no network).

Positive:
- gateway fixture spend report becomes metered-budget observations that ingest,
  preserve gateway provenance, and are consumable by derive/preflight.
- calendar export lists renewals and credit expiries with correct
  dates/currencies and round-trips through a parser with all renewal events
  present.

Negative:
- gateway record with unknown currency/unit is rejected as unmappable (not
  coerced).
- export never blends currencies or sums cross-entitlement percentages.

Prints PASS/FAIL per case and exits non-zero on any failure.
"""

from __future__ import annotations

import json
import os
import sys
import tempfile
from datetime import datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from metewright.derive import derive_state, parse_time, utc_now  # noqa: E402
from metewright.export import (  # noqa: E402
    calendar_events,
    declared_cost_summary,
    renewal_calendar,
)
from metewright.gateway import adapt_gateway_record  # noqa: E402
from metewright.ingest import ingest_validated  # noqa: E402
from metewright.store import SqliteStore  # noqa: E402


def report(name, ok, detail=""):
    status = "PASS" if ok else "FAIL"
    msg = f"{status} {name}"
    if detail:
        msg += f": {detail}"
    print(msg)
    return ok


def parse_ical(text: str):
    """Minimal RFC5545 parser (VEVENT blocks) for round-trip validation."""
    # unfold lines
    raw = text.replace("\r\n", "\n").replace("\r", "\n").split("\n")
    lines = []
    for line in raw:
        if not line:
            continue
        if line.startswith((" ", "\t")) and lines:
            lines[-1] += line[1:]
        else:
            lines.append(line)
    events = []
    current = None
    for line in lines:
        if line == "BEGIN:VEVENT":
            current = {}
        elif line == "END:VEVENT":
            if current is not None:
                events.append(current)
            current = None
        elif current is not None and ":" in line:
            key, value = line.split(":", 1)
            # drop params
            key = key.split(";", 1)[0]
            current[key] = value
    cal = {"events": events, "lines": lines}
    return cal


def main():
    failures = 0
    now = datetime.now(timezone.utc).replace(microsecond=0)

    # --- fixtures ---------------------------------------------------------
    spend_report = [
        {
            "provider": "openai",
            "account": "team-a",
            "seat": "api-key-1",
            "kind": "budget",
            "spent": 14.2,
            "limit": 50.0,
            "currency": "USD",
            "reset_at": (now + timedelta(days=10)).isoformat().replace("+00:00", "Z"),
            "period": "monthly",
            "source": "litellm",
            "detail": "synthetic fixture spend report",
            "observed_at": now.isoformat().replace("+00:00", "Z"),
        },
        {
            "provider": "openai",
            "account": "team-a",
            "seat": "api-key-2",
            "kind": "rate",
            "used": 80,
            "limit": 100,
            "unit": "requests",
            "window": {"kind": "rolling", "duration": "PT1M"},
            "reset_at": (now + timedelta(minutes=1)).isoformat().replace("+00:00", "Z"),
            "source": "litellm",
            "observed_at": now.isoformat().replace("+00:00", "Z"),
        },
    ]

    portfolio = [
        {
            "identity": {"provider": "openai", "account": "team-a", "seat": "api-key-1"},
            "plan": {
                "project": "atlas",
                "billing": {
                    "amount": 50.0,
                    "currency": "USD",
                    "period": "monthly",
                    "renews_at": "2027-01-01T00:00:00Z",
                    "credit_expires_at": "2026-12-31T00:00:00Z",
                    "credit_amount": 10.0,
                    "credit_currency": "USD",
                },
            },
        },
        {
            "identity": {"provider": "anthropic", "account": "team-b", "seat": "seat-1"},
            "plan": {
                "project": "atlas",
                "billing": {
                    "amount": 120.0,
                    "currency": "EUR",
                    "period": "monthly",
                    "renews_at": "2027-02-01T00:00:00Z",
                },
            },
        },
        {
            "identity": {"provider": "openai", "account": "team-a", "seat": "api-key-2"},
            "plan": {
                "project": "beacon",
                "billing": {
                    "amount": 30.0,
                    "currency": "USD",
                    "period": "monthly",
                    "renews_at": "2027-03-01T00:00:00Z",
                },
            },
        },
    ]

    # --- Positive: gateway spend report -> metered-budget observations -------
    try:
        observations = [adapt_gateway_record(r) for r in spend_report]
        budget_obs = [o for o in observations if o["signal"]["type"] == "budget_usage"]
        rate_obs = [o for o in observations if o["signal"]["type"] == "rate_usage"]
        ok = (
            len(budget_obs) == 1
            and len(rate_obs) == 1
            and budget_obs[0]["signal"]["facts"]["spent"] == 14.2
            and budget_obs[0]["signal"]["facts"]["limit"] == 50.0
            and budget_obs[0]["signal"]["facts"]["currency"] == "USD"
            and budget_obs[0]["signal"]["unit"] == "usd"
        )
        failures += 0 if report("positive: gateway spend report maps to budget/rate observations", ok,
                                f"budget={len(budget_obs)} rate={len(rate_obs)}") else 1
    except Exception as exc:
        failures += 0 if report("positive: gateway spend report maps to budget/rate observations", False, str(exc)) else 1
        observations = []

    # --- Positive: ingest + provenance intact + preflight/derive consumable --
    try:
        with tempfile.TemporaryDirectory() as tmp:
            store = SqliteStore(os.path.join(tmp, "test.db"))
            try:
                results = []
                for obs in observations:
                    results.append(ingest_validated(store, obs))
                ingested = all(r.get("accepted") for r in results)
                # provenance intact
                stored = store.observations_for_identity("openai", "team-a", "api-key-1")
                prov_ok = bool(stored) and stored[-1]["provenance"]["source"] == "gateway:litellm" and stored[-1]["provenance"]["kind"] == "official-api"
                # preflight/derive can consume
                derived = derive_state(stored, now + timedelta(seconds=1))
                consumed = derived["state"] in {"available", "constrained", "exhausted"}
                ok = ingested and prov_ok and consumed
                detail = f"ingested={ingested} provenance_source={stored[-1]['provenance']['source'] if stored else None} derived_state={derived['state']}"
                failures += 0 if report("positive: gateway observations ingest with provenance intact and are consumable by derive", ok, detail) else 1
            finally:
                store.close()
    except Exception as exc:
        failures += 0 if report("positive: gateway observations ingest with provenance intact and are consumable by derive", False, str(exc)) else 1

    # --- Positive: calendar export JSON round-trip with renewals -------------
    try:
        cal_json = renewal_calendar(portfolio, fmt="json")
        round_tripped = json.loads(json.dumps(cal_json))
        renewals = [e for e in round_tripped["events"] if e["kind"] == "renewal"]
        expiries = [e for e in round_tripped["events"] if e["kind"] == "credit_expiry"]
        renewal_dates = {e["date"] for e in renewals}
        expected_renewals = {"2027-01-01T00:00:00Z", "2027-02-01T00:00:00Z", "2027-03-01T00:00:00Z"}
        currencies = {e["currency"] for e in round_tripped["events"]}
        ok = (
            round_tripped["schema_version"] == "metewright.calendar.v1"
            and renewal_dates == expected_renewals
            and len(expiries) == 1
            and expiries[0]["date"] == "2026-12-31T00:00:00Z"
            and expiries[0]["currency"] == "USD"
            and currencies == {"USD", "EUR"}
        )
        failures += 0 if report("positive: calendar JSON lists renewals and credit expiries with correct dates/currencies", ok,
                                f"renewals={len(renewals)} expiries={len(expiries)} currencies={sorted(currencies)}") else 1
    except Exception as exc:
        failures += 0 if report("positive: calendar JSON lists renewals and credit expiries with correct dates/currencies", False, str(exc)) else 1

    # --- Positive: iCal export parseable and contains all renewal events ----
    try:
        ical = renewal_calendar(portfolio, fmt="ical")
        parsed = parse_ical(ical)
        vevents = parsed["events"]
        summaries = [e.get("SUMMARY", "") for e in vevents]
        has_all_renewals = all(any(date[:4] in s or "Renewal" in s for s in summaries) for date in ["2027-01-01", "2027-02-01", "2027-03-01"])
        has_credit_expiry = any(e.get("X-METEWRIGHT-KIND") == "credit_expiry" for e in vevents)
        has_currencies = any(e.get("X-METEWRIGHT-CURRENCY") == "USD" for e in vevents) and any(e.get("X-METEWRIGHT-CURRENCY") == "EUR" for e in vevents)
        ok = (
            ical.startswith("BEGIN:VCALENDAR")
            and ical.strip().endswith("END:VCALENDAR")
            and len(vevents) == 4  # 3 renewals + 1 credit expiry
            and has_all_renewals
            and has_credit_expiry
            and has_currencies
        )
        failures += 0 if report("positive: iCal export round-trips through parser with all renewal events present", ok,
                                f"vevents={len(vevents)}") else 1
    except Exception as exc:
        failures += 0 if report("positive: iCal export round-trips through parser with all renewal events present", False, str(exc)) else 1

    # --- Negative: unknown currency rejected (not coerced) ------------------
    try:
        bad = dict(spend_report[0], currency="USDT")
        adapt_gateway_record(bad)
        failures += 0 if report("negative: unknown/invalid currency rejected as unmappable (not coerced)", False, "no error raised") else 1
    except ValueError as exc:
        failures += 0 if report("negative: unknown/invalid currency rejected as unmappable (not coerced)", True, str(exc)) else 1
    except Exception as exc:
        failures += 0 if report("negative: unknown/invalid currency rejected as unmappable (not coerced)", False, f"wrong error type: {exc}") else 1

    # --- Negative: unknown unit rejected (not coerced) ----------------------
    try:
        bad = dict(spend_report[1], unit="widgets")
        adapt_gateway_record(bad)
        failures += 0 if report("negative: unknown unit rejected as unmappable (not coerced)", False, "no error raised") else 1
    except ValueError as exc:
        failures += 0 if report("negative: unknown unit rejected as unmappable (not coerced)", True, str(exc)) else 1
    except Exception as exc:
        failures += 0 if report("negative: unknown unit rejected as unmappable (not coerced)", False, f"wrong error type: {exc}") else 1

    # --- Negative: export never blends currencies ---------------------------
    try:
        summary = declared_cost_summary(portfolio, group_by=("currency", "cadence"))
        # each group must be single-currency; no blended totals
        currencies_per_group = [g["group"]["currency"] for g in summary["groups"]]
        all_single_currency = all(g["currency"] == g["group"]["currency"] for g in summary["groups"])
        # USD and EUR must be separate groups, not merged
        usd_groups = [g for g in summary["groups"] if g["currency"] == "USD"]
        eur_groups = [g for g in summary["groups"] if g["currency"] == "EUR"]
        # totals are per-currency (USD = 50+30=80, EUR = 120)
        usd_total = sum(g["total_amount"] for g in usd_groups)
        eur_total = sum(g["total_amount"] for g in eur_groups)
        ok = all_single_currency and len(usd_groups) >= 1 and len(eur_groups) >= 1 and usd_total == 80.0 and eur_total == 120.0
        failures += 0 if report("negative: export never blends currencies", ok,
                                f"groups={len(summary['groups'])} usd_total={usd_total} eur_total={eur_total}") else 1
    except Exception as exc:
        failures += 0 if report("negative: export never blends currencies", False, str(exc)) else 1

    # --- Negative: export never sums cross-entitlement percentages ----------
    try:
        summary = declared_cost_summary(portfolio, group_by=("currency", "project"))
        # ensure no percentage fields exist anywhere
        forbidden = {"percent", "percentage", "utilization", "used_percent"}
        has_percent = any(forbidden & set(g.keys()) for g in summary["groups"])
        # also ensure no percent-like keys appear in any group row
        serialized_groups = json.dumps(summary["groups"]).lower()
        has_percent_word = "percent" in serialized_groups or "utilization" in serialized_groups
        ok = (not has_percent) and (not has_percent_word)
        failures += 0 if report("negative: export never sums cross-entitlement percentages", ok,
                                f"percent_fields={has_percent} percent_word_in_groups={has_percent_word}") else 1
    except Exception as exc:
        failures += 0 if report("negative: export never sums cross-entitlement percentages", False, str(exc)) else 1

    print(f"\n{'PASS' if failures == 0 else 'FAIL'}: {failures} failure(s)")
    return 1 if failures else 0


if __name__ == "__main__":
    raise SystemExit(main())
