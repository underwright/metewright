"""FinOps/calendar exports over declared billing metadata.

These exports are derived from operator-declared plan.billing data — not
observed evidence and not a billing/spend enforcement system. They never
blend currencies and never sum cross-entitlement percentages.

Calendar events:
- renewal: plan.billing.renews_at
- credit_expiry: plan.billing.credit_expires_at

Declared-cost summaries group by currency/cadence/project (never mixing
currencies into one total).
"""

from __future__ import annotations

from datetime import datetime, timezone

from metewright.derive import format_time, parse_time


def _billing_for(seat):
    plan = seat.get("plan")
    if not isinstance(plan, dict):
        return None
    billing = plan.get("billing")
    if not isinstance(billing, dict) or not billing:
        return None
    return billing


def _identity(seat):
    ident = seat.get("identity")
    if isinstance(ident, dict):
        return ident
    # tolerate config-shaped seats
    return {
        "provider": seat.get("provider"),
        "account": seat.get("account"),
        "seat": seat.get("seat"),
    }


def _project(seat):
    plan = seat.get("plan") if isinstance(seat.get("plan"), dict) else {}
    billing = plan.get("billing") if isinstance(plan.get("billing"), dict) else {}
    for source in (billing, plan, seat):
        if isinstance(source, dict) and source.get("project"):
            return source["project"]
    return None


def _event(identity, kind, when, currency, amount, period=None, project=None):
    return {
        "kind": kind,
        "date": when,
        "currency": currency,
        "amount": amount,
        "period": period,
        "project": project,
        "identity": identity,
    }


def calendar_events(seats: list) -> list[dict]:
    """Return renewal and credit-expiry events from declared billing metadata."""
    events = []
    for seat in seats:
        billing = _billing_for(seat)
        if not billing:
            continue
        ident = _identity(seat)
        project = _project(seat)
        renews_at = billing.get("renews_at")
        if renews_at:
            # validate/normalize date string; keep original ISO form if parseable
            parse_time(renews_at, "renews_at")
            events.append(_event(ident, "renewal", renews_at, billing.get("currency"), billing.get("amount"), billing.get("period"), project))
        credit_expires_at = billing.get("credit_expires_at")
        if credit_expires_at:
            parse_time(credit_expires_at, "credit_expires_at")
            events.append(
                _event(
                    ident,
                    "credit_expiry",
                    credit_expires_at,
                    billing.get("credit_currency") or billing.get("currency"),
                    billing.get("credit_amount"),
                    None,
                    project,
                )
            )
    events.sort(key=lambda e: (e["date"], e["kind"], str(e["identity"])))
    return events


def _ical_escape(text: str) -> str:
    return str(text).replace("\\", "\\\\").replace(";", "\\;").replace(",", "\\,").replace("\n", "\\n")


def _ical_dt(value: str) -> str:
    dt = parse_time(value, "date").astimezone(timezone.utc)
    return dt.strftime("%Y%m%dT%H%M%SZ")


def _ical_date(value: str) -> str:
    dt = parse_time(value, "date").astimezone(timezone.utc)
    return dt.strftime("%Y%m%d")


def renewal_calendar_ical(seats: list, *, calendar_name: str = "Metewright Renewals") -> str:
    """Render renewal/credit-expiry events as an iCalendar (RFC 5545) document."""
    events = calendar_events(seats)
    lines = [
        "BEGIN:VCALENDAR",
        "VERSION:2.0",
        "PRODID:-//Metewright//FinOps Export//EN",
        "CALSCALE:GREGORIAN",
        f"X-WR-CALNAME:{_ical_escape(calendar_name)}",
    ]
    for idx, event in enumerate(events, start=1):
        ident = event["identity"]
        label = f"{ident.get('provider')}/{ident.get('account') or '-'}/{ident.get('seat')}"
        kind_label = "Renewal" if event["kind"] == "renewal" else "Credit expiry"
        summary_parts = [kind_label, label]
        if event.get("amount") is not None and event.get("currency"):
            summary_parts.append(f"{event['amount']} {event['currency']}")
        uid = f"metewright-{event['kind']}-{idx}-{label}@metewright.local"
        dt = _ical_dt(event["date"])
        lines.extend([
            "BEGIN:VEVENT",
            f"UID:{_ical_escape(uid)}",
            f"DTSTAMP:{dt}",
            f"DTSTART:{dt}",
            f"SUMMARY:{_ical_escape(' - '.join(summary_parts))}",
            f"CATEGORIES:{_ical_escape(event['kind'].upper())}",
            f"X-METEWRIGHT-KIND:{_ical_escape(event['kind'])}",
            f"X-METEWRIGHT-CURRENCY:{_ical_escape(event.get('currency') or '')}",
            f"X-METEWRIGHT-AMOUNT:{_ical_escape('' if event.get('amount') is None else event['amount'])}",
            f"X-METEWRIGHT-PROJECT:{_ical_escape(event.get('project') or '')}",
            "END:VEVENT",
        ])
    lines.append("END:VCALENDAR")
    return "\r\n".join(lines) + "\r\n"


def renewal_calendar_json(seats: list) -> dict:
    """Render renewal/credit-expiry events as a JSON-serializable document."""
    events = calendar_events(seats)
    return {
        "schema_version": "metewright.calendar.v1",
        "event_count": len(events),
        "events": events,
    }


def renewal_calendar(seats: list, *, fmt: str = "json"):
    if fmt == "json":
        return renewal_calendar_json(seats)
    if fmt == "ical":
        return renewal_calendar_ical(seats)
    raise ValueError("fmt must be 'json' or 'ical'")


def declared_cost_summary(seats: list, *, group_by=("currency", "cadence", "project")) -> dict:
    """Declared-cost summaries grouped by requested dimensions.

    Rules:
    - Never blends currencies: every summary row is scoped to one currency.
    - Never sums cross-entitlement percentages: only declared amounts/counts.
    - Uses existing billing metadata (plan.billing).
    """
    if isinstance(group_by, str):
        group_by = (group_by,)
    allowed = {"currency", "cadence", "project"}
    for key in group_by:
        if key not in allowed:
            raise ValueError(f"unsupported group_by key: {key}")
    groups = {}
    for seat in seats:
        billing = _billing_for(seat)
        if not billing:
            continue
        currency = billing.get("currency")
        if currency is None:
            # skip unpriceable/undeclared currency; do not guess/blend
            continue
        # normalize currency code; reject unknown/unmappable
        if not isinstance(currency, str) or len(currency) != 3 or not currency.isalpha():
            raise ValueError(f"unmappable currency in billing metadata: {currency!r}")
        currency = currency.upper()
        cadence = billing.get("period")
        project = _project(seat)
        key = tuple(
            ("currency", currency) if k == "currency"
            else ("cadence", cadence) if k == "cadence"
            else ("project", project)
            for k in group_by
        )
        row = groups.setdefault(key, {
            "group": {k: v for k, v in key},
            "currency": currency,
            "seat_count": 0,
            "total_amount": 0.0,
            "amounts_declared": 0,
            "billing_events": 0,
        })
        # safety: never blend currencies inside a group
        if row["currency"] != currency:
            raise ValueError("refusing to blend currencies in cost summary")
        row["seat_count"] += 1
        amount = billing.get("amount")
        if isinstance(amount, (int, float)) and not isinstance(amount, bool):
            row["total_amount"] += float(amount)
            row["amounts_declared"] += 1
        if billing.get("renews_at"):
            row["billing_events"] += 1
    # finalize
    rows = []
    for row in groups.values():
        row["total_amount"] = round(row["total_amount"], 2)
        # explicit: no percentage fields, no cross-entitlement percentage sums
        rows.append(row)
    rows.sort(key=lambda r: (str(r["group"].get("currency")), str(r["group"].get("cadence")), str(r["group"].get("project"))))
    return {
        "schema_version": "metewright.cost-summary.v1",
        "group_by": list(group_by),
        "groups": rows,
        "notes": [
            "Declared billing metadata only; not observed spend.",
            "Amounts are grouped per currency and never blended across currencies.",
            "No cross-entitlement percentage sums are emitted.",
        ],
    }
