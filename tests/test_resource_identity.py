import json
from pathlib import Path
from datetime import datetime, timedelta, timezone

from jsonschema import Draft202012Validator

from metewright.portfolio import validate_entitlement_request, validate_member_request
from metewright.resource_identity import (
    canonical_entitlement_key,
    canonical_resource_key,
    evidence_sort_key,
    group_observations_by_resource,
    resolve_identity,
    summarize_resolutions,
)
from metewright.service import status_document
from metewright.store import SqliteStore
from metewright.validation import validate_observation

NOW = datetime.now(timezone.utc).replace(microsecond=0)


def iso(dt):
    return dt.isoformat(timespec="seconds").replace("+00:00", "Z")


def entitlement(
    entitlement_id="ent-a",
    *,
    tenant="factory",
    provider="claude",
    account="acct",
    seat="primary",
    pools=None,
    collectors=None,
    status="active",
):
    errors, document = validate_entitlement_request(
        {
            "tenant_id": tenant,
            "entitlement_id": entitlement_id,
            "owner_member_id": "owner",
            "provider": provider,
            "account": account,
            "seat": seat,
            "status": status,
            "pools": pools,
            "collectors": collectors or [],
        }
    )
    assert errors == []
    return document


def identity(provider="claude", account="acct", seat="primary", *, node="node-a", harness="devin", resource=None):
    result = {"provider": provider, "account": account, "seat": seat, "observer": {"node": node, "harness": harness}}
    if resource:
        result["resource"] = resource
    return result


def observation(
    observation_id,
    *,
    provider="claude",
    account="acct",
    seat="primary",
    node="node-a",
    harness="devin",
    source="fixture",
    kind="probe",
    used=10,
    duration="PT5H",
    resource=None,
    observed_at=NOW,
):
    return {
        "schema_version": "metewright.observation.v1",
        "observation_id": observation_id,
        "idempotency_key": observation_id,
        "identity": identity(provider, account, seat, node=node, harness=harness, resource=resource),
        "provenance": {"kind": kind, "source": source},
        "observed_at": iso(observed_at),
        "stale_after": iso(observed_at + timedelta(minutes=10)),
        "signal": {
            "type": "quota_usage",
            "unit": "requests",
            "window": {"kind": "rolling", "duration": duration},
            "facts": {"used": used, "limit": 100, "reset_at": iso(NOW + timedelta(hours=4))},
        },
    }


def test_observation_schema_accepts_resource_hint_and_rejects_unknown_fields():
    row = observation(
        "schema-resource",
        resource={"tenant_id": "factory", "entitlement_id": "ent-a", "pool_id": "pool-a", "scope": "account"},
    )
    assert validate_observation(row) == []
    bad = observation("schema-resource-bad", resource={"tenant_id": "factory", "credential_id": "not-allowed"})
    errors = validate_observation(bad)
    assert any("credential_id" in error or "Additional properties" in error for error in errors)


def test_exact_seat_resolution_uses_opaque_stable_keys():
    ent = entitlement()
    result = resolve_identity(identity(), [ent], {"source": "fixture"})
    assert result["status"] == "resolved"
    assert result["mapping"] == "exact-seat"
    assert result["resource_key"] == canonical_resource_key("factory", ent["pools"][0]["pool_id"])
    assert result["entitlement_key"] == canonical_entitlement_key("factory", "ent-a")
    assert result["strict_scope"] == "resolved"
    assert result["resource_scope"] == "account"


def test_seat_alias_can_resolve_only_when_account_match_is_unique():
    ent = entitlement(seat="canonical")
    result = resolve_identity(identity(seat="local-alias"), [ent], {"source": "fixture"})
    assert result["status"] == "resolved"
    assert result["mapping"] == "account-inference"
    assert result["identity"]["seat"] == "canonical"


def test_multiple_candidates_are_ambiguous_until_collector_disambiguates():
    first = entitlement("ent-a", seat="one")
    second = entitlement("ent-b", seat="two")
    result = resolve_identity(identity(seat="one"), [first, second], {"source": "fixture"})
    # Exact seat matching chooses ent-a even though the account is shared.
    assert result["status"] == "resolved"
    assert result["entitlement_id"] == "ent-a"

    aliased = identity(seat="alias")
    ambiguous = resolve_identity(aliased, [first, second], {"source": "fixture"})
    assert ambiguous["status"] == "ambiguous"
    assert ambiguous["strict_scope"] == "unknown"

    first["collectors"] = [
        {"registration_id": "collector-a", "node": "node-a", "harness": "devin", "probe": "fixture", "status": "active"}
    ]
    resolved = resolve_identity(aliased, [first, second], {"source": "fixture"})
    assert resolved["status"] == "resolved"
    assert resolved["mapping"] == "collector-disambiguation"
    assert resolved["entitlement_id"] == "ent-a"


def test_explicit_hints_resolve_aliases_and_contradictions_conflict():
    ent = entitlement(seat="canonical")
    hint = {"tenant_id": "factory", "entitlement_id": "ent-a", "pool_id": ent["pools"][0]["pool_id"]}
    resolved = resolve_identity(identity(seat="alias", resource=hint), [ent], {"source": "fixture"})
    assert resolved["status"] == "resolved"
    assert resolved["mapping"] == "explicit-entitlement"

    conflict = resolve_identity(identity(account="wrong", seat="alias", resource=hint), [ent], {"source": "fixture"})
    assert conflict["status"] == "conflict"
    assert conflict["strict_scope"] == "unknown"

    missing_pool = resolve_identity(
        identity(seat="alias", resource={**hint, "pool_id": "pool-missing"}), [ent], {"source": "fixture"}
    )
    assert missing_pool["status"] == "conflict"


def test_revoked_entitlement_is_not_resolved():
    ent = entitlement(status="revoked")
    result = resolve_identity(identity(), [ent], {"source": "fixture"})
    assert result["status"] == "unresolved"
    assert result["strict_scope"] == "unknown"


def test_grouping_ignores_observer_dimensions_and_merges_shared_pool():
    pool_id = "pool-shared"
    first = entitlement("ent-a", seat="one", pools=[{"pool_id": pool_id, "scope": "org", "windows": []}])
    second = entitlement(
        "ent-b", seat="two", account="acct-b", pools=[{"pool_id": pool_id, "scope": "org", "windows": []}]
    )
    hint_a = {"tenant_id": "factory", "entitlement_id": "ent-a", "pool_id": pool_id}
    hint_b = {"tenant_id": "factory", "entitlement_id": "ent-b", "pool_id": pool_id}
    rows = [
        observation("a", node="node-a", harness="devin", resource=hint_a),
        observation("b", node="node-b", harness="claude-code", account="acct-b", seat="two", resource=hint_b),
    ]
    groups = group_observations_by_resource(rows, [first, second])
    assert len(groups) == 1
    assert {row["observation_id"] for row in groups[0]["observations"]} == {"a", "b"}


def test_evidence_sort_key_places_authoritative_same_timestamp_row_last():
    official = observation("official", kind="official-api")
    probe = observation("probe", kind="probe")
    assert evidence_sort_key(official) > evidence_sort_key(probe)


def test_shared_pool_summary_does_not_invent_a_single_entitlement_key():
    pool_id = "pool-shared"
    first = entitlement("ent-a", seat="one", pools=[{"pool_id": pool_id, "scope": "org", "windows": []}])
    second = entitlement(
        "ent-b", seat="two", account="acct-b", pools=[{"pool_id": pool_id, "scope": "org", "windows": []}]
    )
    hint_a = {"tenant_id": "factory", "entitlement_id": "ent-a", "pool_id": pool_id}
    hint_b = {"tenant_id": "factory", "entitlement_id": "ent-b", "pool_id": pool_id}
    rows = [
        observation("b", account="acct-b", seat="two", resource=hint_b),
        observation("a", seat="one", resource=hint_a),
    ]
    groups = group_observations_by_resource(rows, [first, second])
    summary = summarize_resolutions(groups[0]["resolutions"])
    assert summary["status"] == "resolved"
    assert summary["resource_key"] is not None
    assert summary["entitlement_key"] is None
    assert summary["entitlement_id"] == "ent-a"


def test_status_resource_pool_dual_observer_and_unknown_scope():
    store = SqliteStore(":memory:")
    try:
        errors, member_doc = validate_member_request({"tenant_id": "factory", "member_id": "owner"})
        assert errors == []
        store.upsert_portfolio_member(member_doc)
        ent = entitlement(
            "ent-shared", seat="canonical", pools=[{"pool_id": "pool-shared", "scope": "account", "windows": []}]
        )
        store.upsert_portfolio_entitlement(ent)
        hint = {"tenant_id": "factory", "entitlement_id": "ent-shared", "pool_id": "pool-shared"}
        store.ingest(observation("one", seat="canonical", node="node-a", harness="devin", resource=hint))
        store.ingest(
            observation("two", seat="canonical", node="node-b", harness="claude-code", resource=hint, duration="P7D")
        )
        store.ingest(
            observation(
                "unmapped",
                provider="codex",
                account="acct-unknown",
                seat="other",
                node="node-c",
                harness="codex-cli",
            )
        )
        document = status_document(store, {})
        pools = {pool.get("pool_id") or pool["identity"]["seat"]: pool for pool in document["resource_pools"]}
        assert pools["pool-shared"]["strict_scope"] == "resolved"
        assert {(row["node"], row["harness"]) for row in pools["pool-shared"]["observers"]} == {
            ("node-a", "devin"),
            ("node-b", "claude-code"),
        }
        assert len(pools["pool-shared"]["windows"]) == 2
        assert pools["other"]["strict_scope"] == "unknown"
        assert pools["other"]["state"] == "unknown"
        assert pools["other"]["evidence_state"] == "available"
        assert "resource identity unresolved" in pools["other"]["strict_evidence"]["reason"]

        openapi = json.loads((Path(__file__).parents[1] / "schemas/http-api.openapi.json").read_text())
        status_schema = openapi["paths"]["/v1/status"]["get"]["responses"]["200"]["content"]["application/json"][
            "schema"
        ]
        # OpenAPI component refs are document-root relative; wrap the status
        # subschema with the components it references for local validation.
        wrapped_schema = {**status_schema, "components": openapi["components"]}
        errors = list(Draft202012Validator(wrapped_schema).iter_errors(document))
        assert errors == []
    finally:
        store.close()


def test_registered_unobserved_entitlement_appears_as_resolved_unknown_pool():
    store = SqliteStore(":memory:")
    try:
        errors, member_doc = validate_member_request({"tenant_id": "factory", "member_id": "owner"})
        assert errors == []
        store.upsert_portfolio_member(member_doc)
        ent = entitlement("ent-cold", seat="cold", pools=[{"pool_id": "pool-cold", "scope": "account", "windows": []}])
        store.upsert_portfolio_entitlement(ent)

        document = status_document(store, {})
        pools = [pool for pool in document["resource_pools"] if pool.get("pool_id") == "pool-cold"]
        assert len(pools) == 1
        assert pools[0]["strict_scope"] == "resolved"
        assert pools[0]["resolution"]["status"] == "resolved"
        assert pools[0]["state"] == "unknown"
        assert pools[0]["observation_count"] == 0
    finally:
        store.close()


def test_explicit_entitlement_tenant_disambiguation_and_missing_id():
    first = entitlement("shared-id", tenant="tenant-a", seat="one")
    second = entitlement("shared-id", tenant="tenant-b", seat="two")
    hint = {"entitlement_id": "shared-id"}
    duplicate = resolve_identity(identity(resource=hint), [first, second], {"source": "fixture"})
    assert duplicate["status"] == "ambiguous"

    tenant_hint = {"tenant_id": "tenant-b", "entitlement_id": "shared-id"}
    resolved = resolve_identity(identity(seat="two", resource=tenant_hint), [first, second], {"source": "fixture"})
    assert resolved["status"] == "resolved"
    assert resolved["tenant_id"] == "tenant-b"

    missing = resolve_identity(identity(resource={"entitlement_id": "missing"}), [first], {"source": "fixture"})
    assert missing["status"] == "unresolved"


def test_pool_scope_selection_and_ambiguous_pool_mapping():
    ent = entitlement(
        pools=[
            {"pool_id": "pool-account", "scope": "account", "windows": []},
            {"pool_id": "pool-org", "scope": "org", "windows": []},
        ]
    )
    default = resolve_identity(identity(), [ent], {"source": "fixture"})
    assert default["status"] == "resolved"
    assert default["pool_id"] == "pool-account"

    scoped = resolve_identity(identity(resource={"scope": "org"}), [ent], {"source": "fixture"})
    assert scoped["status"] == "resolved"
    assert scoped["pool_id"] == "pool-org"

    bad_scope = resolve_identity(identity(resource={"scope": "missing"}), [ent], {"source": "fixture"})
    assert bad_scope["status"] == "conflict"

    ambiguous_ent = entitlement(
        pools=[
            {"pool_id": "pool-org-a", "scope": "org", "windows": []},
            {"pool_id": "pool-org-b", "scope": "org", "windows": []},
        ]
    )
    ambiguous = resolve_identity(identity(), [ambiguous_ent], {"source": "fixture"})
    assert ambiguous["status"] == "ambiguous"
    explicit = resolve_identity(identity(resource={"pool_id": "pool-org-b"}), [ambiguous_ent], {"source": "fixture"})
    assert explicit["status"] == "resolved"
    assert explicit["pool_id"] == "pool-org-b"


def test_collector_wildcards_mismatches_and_inactive_rows():
    first = entitlement("ent-a", seat="one")
    second = entitlement("ent-b", seat="two")
    first["collectors"] = [
        {"registration_id": "inactive", "node": "node-a", "status": "revoked"},
        {"registration_id": "mismatch", "node": "node-a", "harness": "other-harness", "status": "active"},
        {"registration_id": "wildcard-probe", "probe": "fixture", "status": "active"},
    ]
    resolved = resolve_identity(identity(seat="alias"), [first, second], {"source": "fixture"})
    assert resolved["status"] == "resolved"
    assert resolved["mapping"] == "collector-disambiguation"

    first["collectors"] = [{"registration_id": "wildcard-only", "status": "active"}]
    ambiguous = resolve_identity(identity(seat="alias"), [first, second], {"source": "fixture"})
    assert ambiguous["status"] == "ambiguous"


def test_empty_resolution_summary_is_unknown_scope():
    summary = summarize_resolutions([])
    assert summary["status"] == "unresolved"
    assert summary["strict_scope"] == "unknown"
    assert summary["resource_key"] is None
