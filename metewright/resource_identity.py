"""Canonical resource identity resolution (gh-200).

The journal's `(provider, account, seat)` triple is a legacy binding label, not
proof of a distinct subscription resource. This module conservatively resolves
observations onto portfolio entitlements/pools. Harness and host remain
observer dimensions; they never create capacity by themselves. Resolution is a
pure function of the observation plus portfolio registry records, which keeps
it testable without provider credentials or store-backend dependencies.
"""

from __future__ import annotations

from metewright.derive import PROVENANCE_PRECEDENCE, parse_time
from metewright.portfolio import stable_id

RESOLUTION_STATUSES = {"resolved", "unresolved", "ambiguous", "conflict"}


def canonical_resource_key(tenant_id: str, pool_id: str) -> str:
    """Opaque stable key for one tenant-scoped resource pool."""
    return stable_id("respool", tenant_id, pool_id)


def canonical_entitlement_key(tenant_id: str, entitlement_id: str) -> str:
    """Opaque stable key for one tenant-scoped entitlement."""
    return stable_id("resent", tenant_id, entitlement_id)


def _resource_hint(identity: dict) -> dict:
    resource = identity.get("resource")
    return resource if isinstance(resource, dict) else {}


def _subset_entitlement(entitlement: dict) -> dict:
    return {
        "tenant_id": entitlement.get("tenant_id"),
        "entitlement_id": entitlement.get("entitlement_id"),
        "owner_member_id": entitlement.get("owner_member_id"),
        "provider": entitlement.get("provider"),
        "account": entitlement.get("account"),
        "seat": entitlement.get("seat"),
        "ownership_type": entitlement.get("ownership_type"),
        "permitted_execution_identities": entitlement.get("permitted_execution_identities") or [],
        "model_harness_mappings": entitlement.get("model_harness_mappings") or [],
    }


def _unknown(status: str, reason: str, identity: dict, *, mapping=None, hint=None) -> dict:
    hint = hint or {}
    return {
        "status": status,
        "strict_scope": "unknown",
        "reason": reason,
        "mapping": mapping,
        "tenant_id": hint.get("tenant_id"),
        "entitlement_id": hint.get("entitlement_id"),
        "pool_id": hint.get("pool_id"),
        "resource_scope": "unknown",
        "resource_key": None,
        "entitlement_key": None,
        "identity": {
            "provider": identity.get("provider"),
            "account": identity.get("account"),
            "seat": identity.get("seat"),
        },
        "entitlement": None,
    }


def _active_entitlements(entitlements: list[dict]) -> list[dict]:
    return [item for item in entitlements if item.get("status", "active") == "active"]


def _same_seat(entitlement: dict, identity: dict) -> bool:
    return (
        entitlement.get("provider") == identity.get("provider")
        and entitlement.get("account") == identity.get("account")
        and entitlement.get("seat") == identity.get("seat")
    )


def _same_account(entitlement: dict, identity: dict) -> bool:
    return entitlement.get("provider") == identity.get("provider") and entitlement.get("account") == identity.get(
        "account"
    )


def _collector_matches(entitlement: dict, identity: dict, provenance: dict) -> bool:
    """Whether an active collector registration matches this observer/source.

    A collector field that is null/omitted is a wildcard, but at least one
    concrete field must match; a completely wildcard registration is not proof
    of identity. Collector registrations disambiguate candidates only — they
    never turn a node/harness into a new pool.
    """
    observer = identity.get("observer") or {}
    source = provenance.get("source")
    for collector in entitlement.get("collectors") or []:
        if collector.get("status", "active") != "active":
            continue
        matched = False
        mismatched = False
        for field, observed in (
            ("node", observer.get("node")),
            ("harness", observer.get("harness")),
            ("probe", source),
        ):
            expected = collector.get(field)
            if expected is None:
                continue
            if expected != observed:
                mismatched = True
                break
            matched = True
        if matched and not mismatched:
            return True
    return False


def _select_pool(entitlement: dict, hint: dict, identity: dict, mapping: str) -> tuple[dict | None, dict | None]:
    """Return (pool, error-resolution) for an already resolved entitlement."""
    pools = entitlement.get("pools") or []
    pool_hint = hint.get("pool_id")
    scope_hint = hint.get("scope")
    candidates = list(pools)
    if pool_hint:
        candidates = [pool for pool in candidates if pool.get("pool_id") == pool_hint]
        if not candidates:
            return None, _unknown(
                "conflict",
                f"explicit pool {pool_hint!r} is not mapped to entitlement {entitlement.get('entitlement_id')!r}",
                identity,
                mapping=mapping,
                hint=hint,
            )
    if scope_hint:
        scoped = [pool for pool in candidates if pool.get("scope") == scope_hint]
        if not scoped:
            return None, _unknown(
                "conflict",
                f"explicit resource scope {scope_hint!r} does not match the candidate pool mapping",
                identity,
                mapping=mapping,
                hint=hint,
            )
        candidates = scoped
    if len(candidates) == 1:
        return candidates[0], None
    if not pool_hint and not scope_hint:
        account_scope = [pool for pool in candidates if pool.get("scope") == "account"]
        if len(account_scope) == 1:
            return account_scope[0], None
    return None, _unknown(
        "ambiguous",
        "resource pool mapping is ambiguous; supply identity.resource.pool_id or scope",
        identity,
        mapping=mapping,
        hint=hint,
    )


def resolve_identity(identity: dict, entitlements: list[dict], provenance: dict | None = None) -> dict:
    """Resolve one observation identity onto a portfolio entitlement/pool.

    The result is always explicit about scope. `strict_scope == "resolved"` is
    the only case where a caller may treat the observation as evidence about a
    canonical pool. `unresolved`, `ambiguous`, and `conflict` are distinct for
    operators but all are unknown-scope for strict consumers.
    """
    provenance = provenance or {}
    hint = _resource_hint(identity)
    tenant_hint = hint.get("tenant_id")
    entitlement_hint = hint.get("entitlement_id")
    active = _active_entitlements(entitlements)
    if tenant_hint:
        active = [item for item in active if item.get("tenant_id") == tenant_hint]

    mapping = None
    if entitlement_hint:
        matches = [item for item in active if item.get("entitlement_id") == entitlement_hint]
        if len(matches) > 1:
            return _unknown(
                "ambiguous",
                "explicit entitlement id is not unique across tenants; supply tenant_id",
                identity,
                mapping="explicit-entitlement",
                hint=hint,
            )
        if not matches:
            return _unknown(
                "unresolved",
                "explicit entitlement id is not registered as an active entitlement",
                identity,
                mapping="explicit-entitlement",
                hint=hint,
            )
        entitlement = matches[0]
        mapping = "explicit-entitlement"
        if entitlement.get("provider") != identity.get("provider") or entitlement.get("account") != identity.get(
            "account"
        ):
            return _unknown(
                "conflict",
                "explicit resource identity contradicts observation provider/account identity",
                identity,
                mapping=mapping,
                hint=hint,
            )
        # Seat labels are local bindings. A different seat label with an
        # explicit entitlement id is an alias, not automatically a conflict.
    else:
        candidates = [item for item in active if _same_account(item, identity)]
        exact = [item for item in candidates if _same_seat(item, identity)]
        if exact:
            candidates = exact
            mapping = "exact-seat"
        elif candidates:
            mapping = "account-inference"
        if len(candidates) != 1:
            collector_matches = [item for item in candidates if _collector_matches(item, identity, provenance)]
            if len(collector_matches) == 1:
                candidates = collector_matches
                mapping = "collector-disambiguation"
        if not candidates:
            return _unknown(
                "unresolved",
                "no active portfolio entitlement matches the observation provider/account/seat identity",
                identity,
                mapping=mapping,
                hint=hint,
            )
        if len(candidates) != 1:
            return _unknown(
                "ambiguous",
                "multiple active entitlements match the observation identity; supply explicit resource identity",
                identity,
                mapping=mapping,
                hint=hint,
            )
        entitlement = candidates[0]

    pool, error = _select_pool(entitlement, hint, identity, mapping)
    if error is not None:
        return error
    tenant_id = entitlement["tenant_id"]
    entitlement_id = entitlement["entitlement_id"]
    pool_id = pool["pool_id"]
    return {
        "status": "resolved",
        "strict_scope": "resolved",
        "reason": f"resolved by {mapping or 'resource mapping'}",
        "mapping": mapping,
        "tenant_id": tenant_id,
        "entitlement_id": entitlement_id,
        "pool_id": pool_id,
        "resource_scope": pool.get("scope") or "unknown",
        "resource_key": canonical_resource_key(tenant_id, pool_id),
        "entitlement_key": canonical_entitlement_key(tenant_id, entitlement_id),
        "identity": {
            "provider": entitlement.get("provider"),
            "account": entitlement.get("account"),
            "seat": entitlement.get("seat"),
        },
        "entitlement": _subset_entitlement(entitlement),
    }


def resolve_observation(observation: dict, entitlements: list[dict]) -> dict:
    """Resolve one journal observation using its identity and provenance."""
    return resolve_identity(observation.get("identity") or {}, entitlements, observation.get("provenance") or {})


def resolve_seat_key(provider: str, account: str | None, seat: str, entitlements: list[dict]) -> dict:
    """Resolve a configured/observed legacy seat key with no observer hint."""
    identity = {"provider": provider, "account": account, "seat": seat, "observer": None}
    return resolve_identity(identity, entitlements, {})


def evidence_sort_key(observation: dict):
    """Ordering that makes fresher, then higher-authority, evidence canonical.

    Scan reductions already apply provenance authority at exact timestamp
    ties. Sorting merged cross-observer rows with the same key keeps the input
    deterministic when rows arrive from multiple legacy bindings, rather than
    depending on the order those bindings happened to be enumerated.
    """
    provenance = observation.get("provenance") or {}
    return (
        parse_time(observation["observed_at"], "observed_at"),
        PROVENANCE_PRECEDENCE.get(provenance.get("kind"), 0),
        observation.get("observation_id") or "",
    )


def group_observations_by_resource(observations: list[dict], entitlements: list[dict]) -> list[dict]:
    """Group observations by resolved canonical pool, never by observer.

    Unknown-scope rows remain grouped only by their original legacy seat key;
    they are never merged into a resolved pool or into another unknown seat.
    Within a resolved group rows are sorted so freshness and then provenance
    authority determine same-scope representatives.
    """
    groups = {}
    resolution_cache = {}
    for observation in observations:
        identity = observation.get("identity") or {}
        observer = identity.get("observer") or {}
        provenance = observation.get("provenance") or {}
        hint = identity.get("resource") or {}
        cache_key = (
            identity.get("provider"),
            identity.get("account"),
            identity.get("seat"),
            observer.get("node"),
            observer.get("harness"),
            provenance.get("source"),
            hint.get("tenant_id"),
            hint.get("entitlement_id"),
            hint.get("pool_id"),
            hint.get("scope"),
        )
        if cache_key not in resolution_cache:
            resolution_cache[cache_key] = resolve_observation(observation, entitlements)
        resolution = resolution_cache[cache_key]
        raw_key = (identity.get("provider"), identity.get("account"), identity.get("seat"))
        if resolution["status"] == "resolved":
            key = ("resolved", resolution["resource_key"])
        else:
            key = ("unknown", *raw_key)
        entry = groups.setdefault(key, {"group_key": key, "observations": [], "resolutions": []})
        entry["observations"].append(observation)
        entry["resolutions"].append(resolution)

    output = []
    for entry in groups.values():
        entry["observations"].sort(key=evidence_sort_key)
        output.append(entry)
    output.sort(key=lambda entry: str(entry["group_key"]))
    return output


def summarize_resolutions(resolutions: list[dict]) -> dict:
    """One conservative resolution summary for a grouped set of rows."""
    if not resolutions:
        return _unknown(
            "unresolved",
            "no observations are available for resource identity resolution",
            {"provider": None, "account": None, "seat": None},
        )
    resolved = [item for item in resolutions if item["status"] == "resolved"]
    if len(resolved) == len(resolutions) and len({item["resource_key"] for item in resolved}) == 1:
        ordered = sorted(
            resolved,
            key=lambda item: (
                item.get("tenant_id") or "",
                item.get("entitlement_id") or "",
                item.get("pool_id") or "",
            ),
        )
        first = dict(ordered[0])
        if len({item.get("entitlement_key") for item in resolved}) != 1:
            # A genuinely shared pool can be mapped by multiple entitlements.
            # The singular key would be misleading; entitlement_ids/entitlements
            # carry the complete set.
            first["entitlement_key"] = None
        mappings = sorted({str(item.get("mapping")) for item in resolved if item.get("mapping")})
        first["reason"] = "resolved by " + ("/".join(mappings) if mappings else "resource mapping")
        return first
    status = "resolved"
    for candidate in ("conflict", "ambiguous", "unresolved"):
        if any(item["status"] == candidate for item in resolutions):
            status = candidate
            break
    unknowns = [item for item in resolutions if item["status"] == status]
    first = dict(unknowns[0])
    reasons = sorted({item["reason"] for item in unknowns if item.get("reason")})
    first["reason"] = "; ".join(reasons) if reasons else first["reason"]
    return first
