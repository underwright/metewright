import logging
import time

from metewright.derive import (
    METERED_SIGNAL_TYPES,
    capacity_reading,
    freshness_document,
    latest_capacity_signals,
    lease_concurrency_observation,
    parse_time,
    rate_limit_summary,
    snapshot_document,
)
from metewright.derive import utc_now as utc_now_dt
from metewright.evidence import ScanCache
from metewright.resource_identity import (
    group_observations_by_resource,
    resolve_seat_key,
    summarize_resolutions,
)
from metewright.store import utc_now

log = logging.getLogger(__name__)

# Incremental per-seat scan cache shared across requests (gh-172): rows are
# annotated once per journal row ever instead of once per request. Validity
# is self-verifying per request — see ScanCache.
_SCAN_CACHE = ScanCache()


def window_label(signal):
    window = signal.get("window") or {}
    facts = signal.get("facts", {})
    if signal.get("type") == "cost_budget":
        currency = facts.get("currency") or signal.get("unit") or ""
        label = facts.get("label")
        base = f"budget {str(currency).lower()}".strip()
        return f"{base} · {label}" if label else base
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
            "partyline": seat.get("partyline"),
            "disabled": False,
            "source": "config",
        }
        if seat.get("fair_share") is not None:
            # gh-161: config-only, opt-in fair-share policy for pooled seats.
            merged[key]["fair_share"] = seat["fair_share"]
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
            {"currency": currency, "amount_per_month": round(total, 2)} for currency, total in sorted(monthly.items())
        ],
        "next_billing_events": events[:10],
    }


def _compute_entry(snapshot: dict, now) -> dict | None:
    """Latest local_compute signal (gh-157) with an explicit freshness flag."""
    compute = [signal for signal in snapshot["signals"] if signal["type"] == "local_compute"]
    if not compute:
        return None
    latest = max(compute, key=lambda signal: parse_time(signal["observed_at"], "observed_at"))
    return {
        "facts": latest["facts"],
        "provenance": latest["provenance"],
        "observed_at": latest["observed_at"],
        "stale_after": latest["stale_after"],
        "fresh": now <= parse_time(latest["stale_after"], "stale_after"),
    }


def _seat_consumers(store, seat_config, key, now):
    from metewright.api import seat_consumers_document  # api imports this module

    return seat_consumers_document(store, seat_config, key, now)


def _resource_source_identities(observations, seed_keys=None):
    keys = set(seed_keys or [])
    for observation in observations:
        identity = observation.get("identity") or {}
        if identity.get("provider") is not None and identity.get("seat") is not None:
            keys.add((identity["provider"], identity.get("account"), identity["seat"]))
    return [
        {"provider": provider, "account": account, "seat": seat}
        for provider, account, seat in sorted(keys, key=lambda key: (key[0], "" if key[1] is None else key[1], key[2]))
    ]


def _resource_observers(observations):
    observers = set()
    for observation in observations:
        observer = (observation.get("identity") or {}).get("observer") or {}
        node = observer.get("node")
        harness = observer.get("harness")
        if node or harness:
            observers.add((node, harness))
    return [
        {"node": node, "harness": harness}
        for node, harness in sorted(
            observers, key=lambda item: ("" if item[0] is None else item[0], "" if item[1] is None else item[1])
        )
    ]


def _append_resource_seed(entries, key, resolution):
    group_key = ("resolved", resolution["resource_key"]) if resolution["status"] == "resolved" else ("unknown", *key)
    entry = entries.setdefault(
        group_key, {"group_key": group_key, "observations": [], "resolutions": [], "seed_keys": []}
    )
    entry["resolutions"].append(resolution)
    if key not in entry.setdefault("seed_keys", []):
        entry["seed_keys"].append(key)


def resource_pool_documents(store, keys, observations_by_key, now, snapshots_by_key=None):
    """Canonical pool derivations grouped by portfolio resource identity.

    This is deliberately additive to legacy per-seat status rows. Resolved
    groups derive exactly one snapshot per resource pool; unknown-scope groups
    are forced to `unknown` so strict consumers never mistake unmapped or
    conflicting evidence for exhausted (or available) capacity.
    """
    entitlements = store.portfolio_entitlements()
    all_observations = []
    for key in keys:
        all_observations.extend(observations_by_key.get(key, []))
    entries = {}
    for entry in group_observations_by_resource(all_observations, entitlements):
        entry["seed_keys"] = []
        entries[tuple(entry["group_key"])] = entry
    for key in keys:
        if observations_by_key.get(key):
            continue
        _append_resource_seed(entries, key, resolve_seat_key(key[0], key[1], key[2], entitlements))
    for entitlement in entitlements:
        # Registered active resources exist even before their first observation
        # (or after journal retention removes it). Seed their canonical binding
        # so the pool is visible as resolved-but-unknown rather than vanishing
        # merely because no legacy seat row references it.
        if entitlement.get("status", "active") != "active":
            continue
        key = (entitlement.get("provider"), entitlement.get("account"), entitlement.get("seat"))
        if observations_by_key.get(key):
            continue
        _append_resource_seed(entries, key, resolve_seat_key(key[0], key[1], key[2], entitlements))

    documents = []
    for entry in sorted(entries.values(), key=lambda item: str(item["group_key"])):
        observations = entry["observations"]
        resolution = summarize_resolutions(entry["resolutions"])
        resolved = resolution["status"] == "resolved" and resolution.get("resource_key") is not None
        if resolved:
            canonical_identity = resolution["identity"]
        elif observations:
            first_identity = observations[0].get("identity") or {}
            canonical_identity = {
                "provider": first_identity.get("provider"),
                "account": first_identity.get("account"),
                "seat": first_identity.get("seat"),
            }
        elif entry.get("seed_keys"):
            seed = entry["seed_keys"][0]
            canonical_identity = {"provider": seed[0], "account": seed[1], "seat": seed[2]}
        else:
            canonical_identity = resolution.get("identity") or {"provider": None, "account": None, "seat": None}
        identity_key = (
            canonical_identity.get("provider"),
            canonical_identity.get("account"),
            canonical_identity.get("seat"),
        )
        raw_keys_for_snapshot = []
        for observation in observations:
            identity = observation.get("identity") or {}
            if identity.get("provider") is not None and identity.get("seat") is not None:
                raw_key = (identity["provider"], identity.get("account"), identity["seat"])
                if raw_key not in raw_keys_for_snapshot:
                    raw_keys_for_snapshot.append(raw_key)
        seed_keys_for_snapshot = [key for key in entry.get("seed_keys", []) if key not in raw_keys_for_snapshot]
        source_keys = raw_keys_for_snapshot + seed_keys_for_snapshot
        snapshot = None
        if snapshots_by_key is not None and len(source_keys) == 1:
            only_key = source_keys[0]
            if len(observations_by_key.get(only_key, [])) == len(observations):
                # Common case: one legacy binding maps to one canonical pool.
                # Reuse the already-derived per-seat snapshot instead of
                # deriving the same immutable journal rows a second time.
                snapshot = snapshots_by_key.get(only_key)
        if snapshot is None:
            snapshot = snapshot_document(identity_key, observations, now)
        evidence_state = snapshot["state"]["value"]
        strict_evidence = snapshot["strict_evidence"]
        state_value = evidence_state
        strict_scope = "resolved" if resolved else "unknown"
        if not resolved:
            state_value = "unknown"
            strict_evidence = {
                "strict_eligible": False,
                "decision_class": "unknown-scope",
                "reason": f"resource identity {resolution['status']}: {resolution['reason']}",
            }
        entitlement_rows = []
        seen_entitlements = set()
        for item in entry["resolutions"]:
            entitlement = item.get("entitlement")
            if not entitlement:
                continue
            entitlement_key = (entitlement.get("tenant_id"), entitlement.get("entitlement_id"))
            if entitlement_key in seen_entitlements:
                continue
            seen_entitlements.add(entitlement_key)
            entitlement_rows.append(entitlement)
        raw_keys = []
        for observation in observations:
            identity = observation.get("identity") or {}
            if identity.get("provider") is not None and identity.get("seat") is not None:
                raw_key = (identity["provider"], identity.get("account"), identity["seat"])
                if raw_key not in raw_keys:
                    raw_keys.append(raw_key)
        seed_keys = [key for key in entry.get("seed_keys", []) if key not in raw_keys]
        documents.append(
            {
                "resource_key": resolution.get("resource_key") if resolved else None,
                "entitlement_key": resolution.get("entitlement_key") if resolved else None,
                "tenant_id": resolution.get("tenant_id") if resolved else None,
                "pool_id": resolution.get("pool_id") if resolved else None,
                "scope": resolution.get("resource_scope") if resolved else "unknown",
                "strict_scope": strict_scope,
                "resolution": {
                    "status": resolution["status"],
                    "reason": resolution["reason"],
                    "mapping": resolution.get("mapping"),
                },
                "identity": canonical_identity,
                "entitlement_ids": sorted(row["entitlement_id"] for row in entitlement_rows),
                "authorized_principals": sorted(
                    {row["owner_member_id"] for row in entitlement_rows if row.get("owner_member_id")}
                ),
                "model_applicability": [
                    mapping for row in entitlement_rows for mapping in row.get("model_harness_mappings", [])
                ],
                "permitted_execution_identities": [
                    execution for row in entitlement_rows for execution in row.get("permitted_execution_identities", [])
                ],
                "entitlements": sorted(
                    entitlement_rows,
                    key=lambda row: (row.get("tenant_id") or "", row.get("entitlement_id") or ""),
                ),
                "source_identities": _resource_source_identities(observations, seed_keys),
                "observers": _resource_observers(observations),
                "state": state_value,
                "evidence_state": evidence_state,
                "quota_state": snapshot["quota_state"],
                "reset_at": snapshot["reset_at"]["value"] if resolved else None,
                "windows": snapshot["windows"],
                "constraint": snapshot["constraint"],
                "concurrency": snapshot["concurrency"],
                "strict_evidence": strict_evidence,
                "degraded_sources": snapshot.get("degraded_sources", []),
                "observation_count": len(observations),
                "capacity_accounting": {
                    "counted_once": resolved,
                    "same_scope_rule": "freshest_then_provenance_precedence",
                    "cross_pool_aggregation": "none",
                },
            }
        )
    return documents


def status_document(store, config: dict) -> dict:
    started = time.monotonic()
    observed = store.seat_observations()
    seat_configs = seat_config_map(store, config)
    configured_keys = {(seat["provider"], seat.get("account"), seat["seat"]) for seat in config.get("seats", [])}
    keys = sorted(
        configured_keys | set(observed) | set(seat_configs),
        key=lambda key: (key[0], "" if key[1] is None else key[1], key[2]),
    )
    seats = []
    observations_by_key = {}
    snapshots_by_key = {}
    now = utc_now_dt()
    for provider, account, seat in keys:
        key = (provider, account, seat)
        observed_info = observed.get(key, {"observation_count": 0, "latest_observed_at": None})
        observations = store.observations_for_identity(provider, account, seat)
        observations_by_key[key] = observations
        scan = _SCAN_CACHE.scan_for(key, observations)
        seat_config = seat_configs.get(key, {})
        snapshot = snapshot_document(
            key, observations, now, seat_concurrency_fallback(store, seat_config, key, now), _scan=scan
        )
        snapshots_by_key[key] = snapshot
        latest_observation = None
        if scan.capacity_rows:
            # max ties go to the first row in journal order, as before; the
            # scan's pre-parsed timestamps are the same values.
            latest_observation = max(scan.capacity_rows, key=lambda row: row.observed_at).observation
        registry_disabled = bool(seat_config.get("disabled"))
        state_value = snapshot["state"]["value"]
        state_provenance = snapshot["state"]["provenance"]
        availability = snapshot["availability"]
        if registry_disabled:
            state_value = "disabled"
            state_provenance = {
                "kind": "declared",
                "source": "seat-registry",
                "detail": "operator disabled this seat; collection and allocation are paused",
            }
            availability = {"at": None, "basis": "operator_disabled"}
        seat_entry = {
            "identity": {"provider": provider, "account": account, "seat": seat},
            "state": state_value,
            "quota_state": snapshot["quota_state"],
            "strict_evidence": snapshot["strict_evidence"],
            "degraded_sources": snapshot["degraded_sources"],
            "constraint": snapshot["constraint"],
            "concurrency": snapshot["concurrency"],
            "reset_at": snapshot["reset_at"]["value"],
            "windows": snapshot["windows"],
            "rate_limit": rate_limit_summary(observations, now),
            "credits": snapshot["credits"],
            "availability": availability,
            "capabilities": seat_config.get("capabilities"),
            "plan": seat_config.get("plan"),
            "disabled": registry_disabled,
            "source": seat_config.get("source", "observed"),
            "provenance": state_provenance,
            "latest_provenance": latest_observation["provenance"] if latest_observation else None,
            "freshness": freshness_document(snapshot, now),
            "observation_count": observed_info["observation_count"],
            "latest_observed_at": observed_info["latest_observed_at"],
            "compute": _compute_entry(snapshot, now),
        }
        # gh-161: per-consumer breakdown only for shared seats with config or attributed leases.
        consumers = _seat_consumers(store, seat_config, key, now)
        if consumers is not None:
            seat_entry["consumers"] = consumers
        seats.append(seat_entry)
    resource_pools = resource_pool_documents(store, keys, observations_by_key, now, snapshots_by_key)
    document = {
        "schema_version": "metewright.status.v1",
        "generated_at": utc_now(),
        "fleet": {
            "configured_seat_count": len(configured_keys),
            "registry_seat_count": len(store.registry_seats()),
            "observed_seat_count": len(observed),
            "observation_count": store.observation_count(),
            "store": {"db_bytes": store.db_bytes(), "rollup_count": store.rollup_count()},
            "cost": fleet_cost_document([seat for seat in seats if not seat.get("disabled")]),
            "resource_pool_count": len(resource_pools),
        },
        "seats": seats,
        "resource_pools": resource_pools,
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
        scan = _SCAN_CACHE.scan_for((ident["provider"], ident.get("account"), ident["seat"]), obs)
        signals = latest_capacity_signals(obs, _scan=scan)
        quotas = [s for s in signals if s["signal"]["type"] in METERED_SIGNAL_TYPES]
        freshness = seat.get("freshness", {})
        fresh = "fresh" if freshness.get("fresh") else ("stale" if freshness.get("stale") else "unknown")
        availability = seat.get("availability") or {}
        avail = availability.get("at") or availability.get("basis") or "-"

        def window_key(signal_type, unit, window, facts):
            window = window or {}
            facts = facts or {}
            return (
                signal_type,
                unit,
                window.get("kind"),
                window.get("duration"),
                facts.get("group"),
                facts.get("limit_kind"),
                facts.get("model"),
                facts.get("label"),
            )

        window_states = {
            window_key(
                window.get("signal_type") or "quota_usage",
                window.get("unit"),
                window.get("window"),
                window.get("facts"),
            ): window.get("state")
            for window in seat.get("windows") or []
        }

        if quotas:
            for quota in quotas:
                facts = quota["signal"].get("facts", {})
                reading = capacity_reading(quota)
                used = reading["used"]
                limit = reading["limit"]
                unit = reading["unit"] or facts.get("unit") or ""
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
                        "type": "quota",
                        **({"signal_type": "cost_budget"} if quota["signal"]["type"] == "cost_budget" else {}),
                        "state": seat.get("state"),
                        "signal_state": window_states.get(
                            window_key(quota["signal"]["type"], reading["unit"], quota["signal"].get("window"), facts),
                            seat.get("state"),
                        ),
                        "window": window_label(quota["signal"]),
                        "quota": quota_str,
                        "reset_at": reset,
                        "expires_at": "-",
                        "avail": avail,
                        "freshness": fresh,
                        "observations": seat.get("observation_count", 0),
                    }
                )
        for rate in (seat.get("rate_limit") or {}).get("windows", []):
            limit = rate.get("limit")
            remaining = rate.get("remaining")
            quota_str = f"{remaining}/{limit} {rate.get('unit') or ''} left".strip()
            lines.append(
                {
                    "seat": label,
                    "state": seat.get("state"),
                    "kind": "rate_limit",
                    "window": rate["window_label"],
                    "quota": quota_str,
                    "reset_at": rate.get("reset_at") or "-",
                    "avail": avail,
                    "freshness": "fresh" if rate["fresh"] else "stale",
                    # Per-window evidence label: at_ceiling/headroom/reset_passed/stale/unknown.
                    "rate_status": rate["status"],
                    "observations": seat.get("observation_count", 0),
                }
            )
        for credit in seat.get("credits") or []:
            remaining = credit.get("remaining")
            unit = credit.get("unit") or "credits"
            if isinstance(remaining, (int, float)) and not isinstance(remaining, bool):
                balance = f"{remaining:g} {unit} remaining"
            else:
                balance = f"{unit} balance unknown"
            lines.append(
                {
                    "seat": label,
                    "type": "credit",
                    "state": seat.get("state"),
                    "signal_state": credit.get("state") or "unknown",
                    "window": f"credit/{credit.get('pool') or 'credits'}",
                    "quota": balance,
                    "reset_at": "-",
                    "expires_at": credit.get("expires_at") or "unknown",
                    "avail": avail,
                    "freshness": fresh,
                    "observations": seat.get("observation_count", 0),
                }
            )
        if not quotas and not (seat.get("credits") or []) and not (seat.get("rate_limit") or {}).get("windows"):
            lines.append(
                {
                    "seat": label,
                    "type": "seat",
                    "state": seat.get("state"),
                    "signal_state": seat.get("state"),
                    "window": "-",
                    "quota": "-",
                    "reset_at": seat.get("reset_at") or "-",
                    "expires_at": "-",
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
