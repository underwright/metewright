from metewright.derive import CAPACITY_SIGNAL_TYPES, freshness_document, parse_time, snapshot_document
from metewright.derive import utc_now as utc_now_dt
from metewright.store import utc_now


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


def disabled_seat_keys(store) -> set:
    return {key for key, row in seat_registry_map(store).items() if row["disabled"]}


def status_document(store, config: dict) -> dict:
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
        snapshot = snapshot_document(key, observations, now)
        capacity_observations = [item for item in observations if item["signal"]["type"] in CAPACITY_SIGNAL_TYPES]
        latest_observation = None
        if capacity_observations:
            latest_observation = max(
                capacity_observations, key=lambda item: parse_time(item["observed_at"], "observed_at")
            )
        seat_config = seat_configs.get(key, {})
        seats.append(
            {
                "identity": {"provider": provider, "account": account, "seat": seat},
                "state": snapshot["state"]["value"],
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
    return {
        "schema_version": "metewright.status.v1",
        "generated_at": utc_now(),
        "fleet": {
            "configured_seat_count": len(configured_keys),
            "registry_seat_count": len(store.registry_seats()),
            "observed_seat_count": len(observed),
            "observation_count": store.observation_count(),
            "store": {"db_bytes": store.db_bytes(), "rollup_count": store.rollup_count()},
        },
        "seats": seats,
    }
