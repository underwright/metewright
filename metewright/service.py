import logging
import time

from metewright.derive import (
    CAPACITY_SIGNAL_TYPES,
    freshness_document,
    latest_capacity_signals,
    lease_concurrency_observation,
    parse_time,
    snapshot_document,
)
from metewright.derive import utc_now as utc_now_dt
from metewright.store import utc_now

log = logging.getLogger(__name__)


def window_label(signal):
    window = signal.get("window") or {}
    facts = signal.get("facts", {})
    duration = window.get("duration") or window.get("kind") or "-"
    kind = facts.get("limit_kind") or facts.get("model")
    return f"{duration}/{kind}" if kind else str(duration)


def seat_registry_map(store) -> dict:
    """Mutable seat registry keyed by canonical (provider, account, seat)."""
    return {(row["provider"], row["account"], row["seat"]): row for row in store.registry_seats()}


def seat_config_map(store, config: dict) -> dict:
    """config.json seats ∪ registry seats, registry fields winning per key.

    Disabled registry rows remain in the map (flagged) so callers can decide
    whether to exclude or surface them; enumeration surfaces exclude them.
    """
    merged = {}
    for seat in config.get("seats", []):
        key = (seat["provider"], seat.get("account"), seat["seat"])
        merged[key] = {
            "provider": seat["provider"],
            "account": seat.get("account"),
            "seat": seat["seat"],
            "capabilities": seat.get("capabilities"),
            "plan": seat.get("plan") or seat.get("metadata"),
            "disabled": False,
            "source": "config",
        }
    for key, row in seat_registry_map(store).items():
        base = merged.get(key, {"provider": key[0], "account": key[1], "seat": key[2]})
        merged[key] = {
            **base,
            "capabilities": row["capabilities"] if row["capabilities"] is not None else base.get("capabilities"),
            "plan": row["plan"] if row["plan"] is not None else base.get("plan"),
            "disabled": row["disabled"],
            "source": f"{base['source']}+registry" if "source" in base else "registry",
            "registered_at": row["created_at"],
            "updated_at": row["updated_at"],
        }
    return merged


def max_concurrency_for(seat_config) -> int | None:
    capabilities = (seat_config or {}).get("capabilities")
    if not isinstance(capabilities, dict):
        return None
    value = capabilities.get("max_concurrency")
    if isinstance(value, bool) or not isinstance(value, int) or value < 1:
        return None
    return value


def seat_concurrency_fallback(store, seat_config, key, now):
    """Lease-derived `concurrency` signal: configured ceiling + live allocations.

    None when the seat declares no `capabilities.max_concurrency` — absence of
    a ceiling never fabricates session headroom.
    """
    limit = max_concurrency_for(seat_config)
    if limit is None:
        return None
    active = len(store.active_lease_reservations(key[0], key[1], key[2], now))
    return lease_concurrency_observation(key, limit, active, now)


def disabled_seat_keys(store) -> set:
    return {key for key, row in seat_registry_map(store).items() if row["disabled"]}


# Monthlyization factor for declared plan.billing periods; "one_time" and
# "free" do not contribute to the monthly equivalent.
_BILLING_MONTHLY_FACTOR = {"weekly": 52 / 12, "monthly": 1.0, "annual": 1 / 12}


def fleet_cost_document(seats: list) -> dict:
    """Derived cost rollup over declared plan.billing seat metadata.

    This is arithmetic over operator-declared plan data — not observed
    evidence — so it carries no freshness/provenance and simply reports the
    seats it could price (`seats_priced`), a monthly-equivalent spend per
    currency, and upcoming billing events sorted by renews_at.
    """
    monthly = {}
    events = []
    priced = 0
    for seat in seats:
        plan = seat.get("plan")
        billing = plan.get("billing") if isinstance(plan, dict) else None
        if not isinstance(billing, dict) or not billing:
            continue
        priced += 1
        amount = billing.get("amount")
        currency = billing.get("currency")
        factor = _BILLING_MONTHLY_FACTOR.get(billing.get("period"))
        if isinstance(amount, (int, float)) and not isinstance(amount, bool) and currency and factor:
            monthly[currency] = monthly.get(currency, 0.0) + amount * factor
        if billing.get("renews_at"):
            events.append(
                {
                    "identity": seat["identity"],
                    "renews_at": billing["renews_at"],
                    "amount": amount,
                    "currency": currency,
                    "period": billing.get("period"),
                }
            )
    events.sort(key=lambda event: event["renews_at"])
    return {
        "seats_priced": priced,
        "monthlyized": [
            {"currency": currency, "amount_per_month": round(total, 2)}
            for currency, total in sorted(monthly.items())
        ],
        "next_billing_events": events[:10],
    }


def status_document(store, config: dict) -> dict:
    started = time.monotonic()
    observed = store.seat_observations()
    seat_configs = seat_config_map(store, config)
    configured_keys = {(seat["provider"], seat.get("account"), seat["seat"]) for seat in config.get("seats", [])}
    keys = sorted(
        key
        for key in configured_keys | set(observed) | set(seat_configs)
        if not seat_configs.get(key, {}).get("disabled")
    )
    seats = []
    now = utc_now_dt()
    for provider, account, seat in keys:
        key = (provider, account, seat)
        observed_info = observed.get(key, {"observation_count": 0, "latest_observed_at": None})
        observations = store.observations_for_identity(provider, account, seat)
        seat_config = seat_configs.get(key, {})
        snapshot = snapshot_document(
            key, observations, now, seat_concurrency_fallback(store, seat_config, key, now)
        )
        capacity_observations = [item for item in observations if item["signal"]["type"] in CAPACITY_SIGNAL_TYPES]
        latest_observation = None
        if capacity_observations:
            latest_observation = max(
                capacity_observations, key=lambda item: parse_time(item["observed_at"], "observed_at")
            )
        seats.append(
            {
                "identity": {"provider": provider, "account": account, "seat": seat},
                "state": snapshot["state"]["value"],
                "quota_state": snapshot["quota_state"],
                "constraint": snapshot["constraint"],
                "concurrency": snapshot["concurrency"],
                "reset_at": snapshot["reset_at"]["value"],
                "windows": snapshot["windows"],
                "availability": snapshot["availability"],
                "capabilities": seat_config.get("capabilities"),
                "plan": seat_config.get("plan"),
                "source": seat_config.get("source", "observed"),
                "provenance": snapshot["state"]["provenance"],
                "latest_provenance": latest_observation["provenance"] if latest_observation else None,
                "freshness": freshness_document(snapshot, now),
                "observation_count": observed_info["observation_count"],
                "latest_observed_at": observed_info["latest_observed_at"],
            }
        )
    document = {
        "schema_version": "metewright.status.v1",
        "generated_at": utc_now(),
        "fleet": {
            "configured_seat_count": len(configured_keys),
            "registry_seat_count": len(store.registry_seats()),
            "observed_seat_count": len(observed),
            "observation_count": store.observation_count(),
            "store": {"db_bytes": store.db_bytes(), "rollup_count": store.rollup_count()},
            "cost": fleet_cost_document(seats),
        },
        "seats": seats,
    }
    log.debug(
        "status_document: %d seats (%d configured, %d observed) in %.0fms",
        len(seats),
        len(configured_keys),
        len(observed),
        (time.monotonic() - started) * 1000,
    )
    return document


def quotas_document(store, config: dict) -> dict:
    """Per-seat quota window rows — the `metewright quotas` view as a document.

    Row labels are pre-rendered for terminal/SPA display; the embedded status
    document carries the structured per-seat state/freshness metadata.
    """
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
        availability = seat.get("availability") or {}
        avail = availability.get("at") or availability.get("basis") or "-"

        if quotas:
            for quota in quotas:
                facts = quota["signal"].get("facts", {})
                used = facts.get("used")
                limit = facts.get("limit")
                unit = quota["signal"].get("unit") or facts.get("unit") or ""
                pct = ""
                if isinstance(used, (int, float)) and isinstance(limit, (int, float)) and limit:
                    remaining = facts.get("remaining")
                    if not isinstance(remaining, (int, float)):
                        remaining = limit - used
                    rem_str = f"{remaining:,.0f}" if abs(remaining) >= 1000 else f"{remaining:g}"
                    left = f", {rem_str} left" if unit != "percent" else ""
                    pct = f" ({(used / limit) * 100:.0f}% used{left})"
                quota_str = f"{used}/{limit} {unit}{pct}".strip()
                reset = facts.get("reset_at") or seat.get("reset_at") or "-"
                lines.append(
                    {
                        "seat": label,
                        "state": seat.get("state"),
                        "window": window_label(quota["signal"]),
                        "quota": quota_str,
                        "reset_at": reset,
                        "avail": avail,
                        "freshness": fresh,
                        "observations": seat.get("observation_count", 0),
                    }
                )
        else:
            lines.append(
                {
                    "seat": label,
                    "state": seat.get("state"),
                    "window": "-",
                    "quota": "-",
                    "reset_at": seat.get("reset_at") or "-",
                    "avail": avail,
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
