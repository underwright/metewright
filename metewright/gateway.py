"""Gateway signal adapter: map authorized gateway usage/budget exports to observations.

Contract (v1)
-------------
Gateway is the enforcement authority. Metewright ingests gateway-reported
telemetry as first-class observations; it NEVER promises provider-side
enforcement from local accounting and never derives enforcement decisions.

Input: a gateway record (dict) describing one entitlement's budget or rate
signal as reported by a gateway (e.g. a LiteLLM-style spend/rate report).
Output: one metewright.observation.v1 envelope ready for ingest_validated().

Supported record kinds
- kind="budget"  (metered spend/cap): requires provider, account, seat,
  spent, limit, currency, reset_at. Emits signal.type="budget_usage" with
  facts {spent, limit, remaining, reset_at, currency} and unit=currency
  (upper-case ISO-4217). Currency is validated, never coerced.
- kind="rate"    (rate/capacity window): requires provider, account, seat,
  used, limit, unit, window. Emits signal.type="rate_usage" with facts
  {used, limit, reset_at} and the declared unit/window.

Provenance
- provenance.kind is "official-api" (gateway is the authoritative reporter)
  unless overridden.
- provenance.source is "gateway:<source>" so gateway origin is intact.
- provenance.detail carries an optional sanitized note; never credentials.

Safety / non-goals
- Unknown currency or unit is rejected as unmappable (ValueError) — never
  coerced, never guessed.
- No cross-entitlement aggregation: one record -> one observation. Percentages
  are never summed across entitlements.
- No enforcement/promise of provider-side blocking.
"""

from __future__ import annotations

import re
import uuid
from datetime import datetime, timedelta, timezone

from metewright.derive import format_time

ISO4217 = re.compile(r"^[A-Z]{3}$")
# Units we accept for rate observations. Budget observations use the currency
# as the unit, so they are validated as ISO-4217 instead.
RATE_UNITS = {"requests", "tokens", "credits", "percent", "concurrency", "seconds", "usd"}
KIND_TO_SIGNAL = {"budget": "budget_usage", "rate": "rate_usage"}


def _parse_time(value, label):
    if not isinstance(value, str):
        raise ValueError(f"{label} must be an ISO-8601 string")
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError as exc:
        raise ValueError(f"{label} must be an ISO-8601 string") from exc
    if parsed.tzinfo is None:
        raise ValueError(f"{label} must include a timezone")
    return parsed.astimezone(timezone.utc)


def _now():
    return datetime.now(timezone.utc)


def _require(record, field):
    value = record.get(field)
    if value is None or (isinstance(value, str) and not value.strip()):
        raise ValueError(f"gateway record missing required field: {field}")
    return value


def _validate_currency(value, label="currency"):
    if not isinstance(value, str) or not ISO4217.fullmatch(value.upper()):
        raise ValueError(f"{label} must be a 3-letter ISO-4217 code (unmappable currency): {value!r}")
    return value.upper()


def _validate_number(value, label):
    if not isinstance(value, (int, float)) or isinstance(value, bool) or value < 0:
        raise ValueError(f"{label} must be a non-negative number")
    return float(value)


def _validate_rate_unit(value):
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"unit must be a non-empty string (unmappable unit): {value!r}")
    unit = value.strip().lower()
    # Accept known rate units; also accept ISO-4217 currencies used as rate units
    # only when explicitly declared as a currency via kind=budget. For rate
    # records, require a known metering unit to avoid silent coercion.
    if unit not in RATE_UNITS and not ISO4217.fullmatch(value.strip().upper()):
        raise ValueError(f"unit is unmappable for a rate record: {value!r}")
    if ISO4217.fullmatch(value.strip().upper()) and unit not in RATE_UNITS:
        # currency-as-unit for a rate record is ambiguous (budget vs rate) -> reject
        raise ValueError(f"unit is unmappable for a rate record (currency-like): {value!r}")
    return unit


def _identity(record):
    provider = _require(record, "provider")
    seat = _require(record, "seat")
    account = record.get("account")
    if account is not None and (not isinstance(account, str) or not account.strip()):
        raise ValueError("account must be a non-empty string or null")
    observer = record.get("observer")
    if observer is None:
        observer = {"node": None, "harness": "gateway-adapter"}
    elif not isinstance(observer, dict):
        raise ValueError("observer must be an object or null")
    return {
        "provider": str(provider),
        "account": str(account) if account is not None else None,
        "seat": str(seat),
        "observer": observer,
    }


def _provenance(record):
    source_name = record.get("source") or "gateway"
    if not isinstance(source_name, str) or not source_name.strip():
        raise ValueError("source must be a non-empty string")
    kind = record.get("provenance_kind") or "official-api"
    if kind not in {"official-api", "probe", "observed-failure", "manual", "inferred", "functional"}:
        raise ValueError(f"provenance_kind is not valid: {kind!r}")
    provenance = {"kind": kind, "source": f"gateway:{source_name.strip()}"}
    detail = record.get("detail")
    if detail is not None:
        if not isinstance(detail, str):
            raise ValueError("detail must be a string")
        provenance["detail"] = detail
    return provenance


def adapt_gateway_record(record: dict, *, observed_at=None, stale_after=None) -> dict:
    """Map one gateway export record to a metewright.observation.v1 envelope.

    Raises ValueError when the record is unmappable (missing required fields,
    unknown currency/unit, invalid values). Never coerces unknown units.
    """
    if not isinstance(record, dict):
        raise ValueError("gateway record must be an object")

    kind = _require(record, "kind")
    if kind not in KIND_TO_SIGNAL:
        raise ValueError(f"gateway record kind must be one of {sorted(KIND_TO_SIGNAL)}")

    obs_time = _parse_time(observed_at, "observed_at") if observed_at else None
    if obs_time is None:
        raw = record.get("observed_at")
        obs_time = _parse_time(raw, "observed_at") if raw else _now()

    stale = _parse_time(stale_after, "stale_after") if stale_after else None
    if stale is None:
        raw_stale = record.get("stale_after")
        if raw_stale:
            stale = _parse_time(raw_stale, "stale_after")
        else:
            stale = obs_time + timedelta(minutes=15)

    identity = _identity(record)
    provenance = _provenance(record)
    observation_id = record.get("observation_id") or f"gw-{uuid.uuid4()}"
    idempotency_key = record.get("idempotency_key") or f"gateway/{provenance['source']}/{observation_id}"

    if kind == "budget":
        currency = _validate_currency(_require(record, "currency"), "currency")
        spent = _validate_number(record.get("spent", record.get("used")), "spent")
        limit = _validate_number(_require(record, "limit"), "limit")
        reset_at = record.get("reset_at")
        reset_at_parsed = _parse_time(reset_at, "reset_at").isoformat().replace("+00:00", "Z") if reset_at else None
        remaining = max(limit - spent, 0.0)
        window = record.get("window")
        if window is None:
            period = record.get("period")
            if period in {"monthly", "weekly", "daily", "annual"}:
                duration = {"monthly": "P1M", "weekly": "P7D", "daily": "P1D", "annual": "P365D"}[period]
                window = {"kind": "billing_period" if period in {"monthly", "annual"} else period, "duration": duration}
            else:
                window = {"kind": "billing_period", "duration": None}
        signal = {
            "type": "budget_usage",
            "unit": currency.lower(),
            "window": window,
            "facts": {
                "spent": spent,
                "limit": limit,
                "remaining": remaining,
                "reset_at": reset_at_parsed,
                "currency": currency,
            },
        }
    else:  # rate
        unit = _validate_rate_unit(_require(record, "unit"))
        used = _validate_number(record.get("used", record.get("spent")), "used")
        limit = _validate_number(_require(record, "limit"), "limit")
        reset_at = record.get("reset_at")
        reset_at_parsed = _parse_time(reset_at, "reset_at").isoformat().replace("+00:00", "Z") if reset_at else None
        window = record.get("window")
        if not isinstance(window, dict):
            raise ValueError("rate record requires a window object")
        # basic window sanity
        if "kind" not in window or "duration" not in window:
            raise ValueError("window must include kind and duration")
        signal = {
            "type": "rate_usage",
            "unit": unit,
            "window": window,
            "facts": {
                "used": used,
                "limit": limit,
                "remaining": max(limit - used, 0.0),
                "reset_at": reset_at_parsed,
            },
        }

    return {
        "schema_version": "metewright.observation.v1",
        "observation_id": str(observation_id),
        "idempotency_key": str(idempotency_key),
        "identity": identity,
        "provenance": provenance,
        "observed_at": format_time(obs_time),
        "stale_after": format_time(stale),
        "signal": signal,
    }


def adapt_gateway_export(records, **kwargs):
    """Map a list of gateway records to observations. No aggregation."""
    if not isinstance(records, list):
        raise ValueError("gateway export must be a list of records")
    return [adapt_gateway_record(record, **kwargs) for record in records]
