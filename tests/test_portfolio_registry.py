from __future__ import annotations

from metewright.portfolio import (
    can_read_entitlement,
    validate_entitlement_request,
    validate_member_request,
    visible_entitlements,
)
from metewright.store import PortfolioConflictError, SqliteStore, open_store


def member(member_id, tenant="factory"):
    errors, document = validate_member_request({"tenant_id": tenant, "member_id": member_id})
    assert errors == []
    return document


def entitlement(entitlement_id, owner, seat, *, mode="private", tenant="factory", account="acct"):
    errors, document = validate_entitlement_request(
        {
            "tenant_id": tenant,
            "entitlement_id": entitlement_id,
            "owner_member_id": owner,
            "provider": "claude",
            "account": account,
            "seat": seat,
            "policy": {"mode": mode, "state": "enabled"},
        }
    )
    assert errors == []
    return document


def test_member_and_entitlement_validation_defaults_and_secret_rejection():
    errors, document = validate_member_request({"member_id": "member-a"})
    assert errors == []
    assert document["tenant_id"] == "default"
    assert document["kind"] == "member"

    errors, document = validate_entitlement_request(
        {"entitlement_id": "ent-a", "owner_member_id": "member-a", "provider": "claude", "seat": "primary"}
    )
    assert errors == []
    assert document["policy"]["mode"] == "private"
    assert document["pools"][0]["scope"] == "account"
    assert document["collection_source"] is not None

    errors, document = validate_entitlement_request(
        {
            "entitlement_id": "bad",
            "owner_member_id": "member-a",
            "provider": "claude",
            "seat": "primary",
            "plan": {"api_key": "not-allowed"},
        }
    )
    assert document is None
    assert any("credential-like" in error for error in errors)


def test_store_round_trips_members_entitlements_pools_policy_collectors():
    store = SqliteStore(":memory:")
    try:
        owner = store.upsert_portfolio_member(member("member-a"))
        assert owner["member_id"] == "member-a"
        document = entitlement("ent-a", "member-a", "primary", mode="assignable")
        document["windows"] = [{"kind": "rolling", "duration": "PT5H", "unit": "requests"}]
        document["pools"][0]["windows"] = document["windows"]
        document["collectors"] = [
            {
                "registration_id": "collector-a",
                "node": "node-a",
                "harness": "devin",
                "probe": "fixture",
                "status": "active",
            }
        ]
        row = store.upsert_portfolio_entitlement(document, actor_member_id="member-a")
        assert row["policy"]["mode"] == "assignable"
        assert row["pools"][0]["windows"][0]["duration"] == "PT5H"
        assert row["collectors"][0]["registration_id"] == "collector-a"
        assert store.portfolio_entitlement_for_seat("factory", "claude", "acct", "primary")["entitlement_id"] == "ent-a"
        assert any(event["event_type"] == "entitlement_upserted" for event in store.portfolio_events("factory"))
    finally:
        store.close()


def test_private_and_shared_scoping_never_leaks_private_existence():
    store = SqliteStore(":memory:")
    try:
        for member_id in ("member-a", "member-b", "member-c"):
            store.upsert_portfolio_member(member(member_id))
        private = store.upsert_portfolio_entitlement(entitlement("ent-private", "member-a", "private-seat"))
        shared = store.upsert_portfolio_entitlement(
            entitlement("ent-shared", "member-a", "shared-seat", mode="view_only_bands")
        )
        members = store.portfolio_members("factory")
        assert can_read_entitlement(private, "factory", "member-a", members) is True
        assert can_read_entitlement(private, "factory", "member-b", members) is False
        assert can_read_entitlement(shared, "factory", "member-b", members) is True
        visible = visible_entitlements(store.portfolio_entitlements("factory"), members, "factory", "member-b")
        assert [row["entitlement_id"] for row in visible] == ["ent-shared"]
    finally:
        store.close()


def test_distinct_entitlements_can_share_one_pool_mapping():
    store = SqliteStore(":memory:")
    try:
        store.upsert_portfolio_member(member("member-a"))
        first = entitlement("ent-a", "member-a", "seat-a", mode="shared_pool", account="acct-a")
        second = entitlement("ent-b", "member-a", "seat-b", mode="shared_pool", account="acct-b")
        first["pools"][0]["pool_id"] = "family-pool"
        second["pools"][0]["pool_id"] = "family-pool"
        store.upsert_portfolio_entitlement(first)
        store.upsert_portfolio_entitlement(second)
        rows = store.portfolio_entitlements("factory")
        assert [row["pools"][0]["pool_id"] for row in rows] == ["family-pool", "family-pool"]
        assert [row["entitlement_id"] for row in rows] == ["ent-a", "ent-b"]
    finally:
        store.close()


def test_store_duplicate_collector_registration_is_a_conflict():
    store = SqliteStore(":memory:")
    try:
        store.upsert_portfolio_member(member("member-a"))
        first = entitlement("ent-a", "member-a", "seat-a", account="acct-a")
        second = entitlement("ent-b", "member-a", "seat-b", account="acct-b")
        first["collectors"] = [{"registration_id": "collector-shared", "status": "active"}]
        second["collectors"] = [{"registration_id": "collector-shared", "status": "active"}]
        store.upsert_portfolio_entitlement(first)
        try:
            store.upsert_portfolio_entitlement(second)
            raise AssertionError("expected PortfolioConflictError")
        except PortfolioConflictError:
            pass
    finally:
        store.close()


def test_revocation_flips_policy_state_and_is_auditable():
    store = SqliteStore(":memory:")
    try:
        store.upsert_portfolio_member(member("member-a"))
        store.upsert_portfolio_entitlement(entitlement("ent-a", "member-a", "primary", mode="shared_pool"))
        revoked = store.revoke_portfolio_entitlement("factory", "ent-a", actor_member_id="member-a")
        assert revoked["status"] == "revoked"
        assert revoked["policy"]["state"] == "revoked"
        events = store.portfolio_events("factory")
        assert any(event["event_type"] == "entitlement_revoked" and event["entity_id"] == "ent-a" for event in events)
        members = store.portfolio_members("factory")
        assert can_read_entitlement(revoked, "factory", "member-b", members) is False
    finally:
        store.close()


def test_legacy_registry_and_config_seats_migrate_once_to_default_portfolio(tmp_path):
    db = tmp_path / "portfolio.db"
    store = open_store(
        {
            "store": {"backend": "sqlite", "db_path": str(db)},
            "seats": [{"provider": "claude", "account": "acct", "seat": "config-seat"}],
        }
    )
    try:
        assert len(store.portfolio_members("default")) == 1
        assert len(store.portfolio_entitlements("default")) == 1
        first_events = len(store.portfolio_events("default"))
        store.ensure_portfolio_seat("claude", "acct", "config-seat")
        store.ensure_portfolio_seat("claude", "acct", "config-seat")
        assert len(store.portfolio_entitlements("default")) == 1
        assert len(store.portfolio_entitlements("default")[0]["pools"]) == 1
        assert len(store.portfolio_events("default")) == first_events
    finally:
        store.close()

    reopened = open_store({"store": {"backend": "sqlite", "db_path": str(db)}, "seats": []})
    try:
        assert len(reopened.portfolio_entitlements("default")) == 1
    finally:
        reopened.close()


def test_registry_seat_upsert_is_mirrored_to_default_portfolio():
    store = SqliteStore(":memory:")
    try:
        store.upsert_seat("claude", "acct", "primary")
        row = store.portfolio_entitlement_for_seat("default", "claude", "acct", "primary")
        assert row is not None
        assert row["owner_member_id"] == "default"
    finally:
        store.close()


def entitlement_payload(**overrides):
    document = {
        "tenant_id": "factory",
        "entitlement_id": "ent-x",
        "owner_member_id": "member-a",
        "provider": "claude",
        "account": "acct",
        "seat": "primary",
    }
    document.update(overrides)
    return document


def test_secret_detection_recurses_through_arrays():
    errors, document = validate_entitlement_request(
        entitlement_payload(plan={"nested": [{"access_token": "synthetic"}]})
    )
    assert document is None
    assert any("access_token" in error and "credential-like" in error for error in errors)


def test_member_validation_rejects_non_object_and_invalid_fields():
    errors, document = validate_member_request(None)
    assert document is None
    assert errors == ["member request must be an object"]

    errors, document = validate_member_request(
        {
            "tenant_id": "bad tenant",
            "member_id": "bad/member",
            "kind": "robot",
            "status": "paused",
            "display_name": 7,
            "metadata": [],
        }
    )
    assert document is None
    assert len(errors) >= 6
    assert any("tenant_id" in error for error in errors)
    assert any("member_id" in error for error in errors)
    assert any("kind must" in error for error in errors)
    assert any("status must" in error for error in errors)
    assert any("display_name" in error for error in errors)
    assert any("metadata" in error for error in errors)


def test_entitlement_validation_rejects_non_object_and_invalid_top_level_fields():
    errors, document = validate_entitlement_request(None)
    assert document is None
    assert errors == ["entitlement request must be an object"]

    errors, document = validate_entitlement_request(
        entitlement_payload(
            tenant_id="bad tenant",
            entitlement_id="bad/id",
            owner_member_id="bad owner",
            provider="",
            seat=" ",
            account=5,
            ownership_type="alien",
            status="paused",
            plan=[],
            authorized_scope=[],
            renewal=[],
            declared_cost=[],
            metadata=[],
            permitted_execution_identities={},
            model_harness_mappings={},
            windows={},
        )
    )
    assert document is None
    for expected in (
        "tenant_id",
        "entitlement_id",
        "owner_member_id",
        "provider",
        "seat",
        "account",
        "ownership_type",
        "status",
        "plan",
        "authorized_scope",
        "renewal",
        "declared_cost",
        "metadata",
        "permitted_execution_identities",
        "model_harness_mappings",
        "windows",
    ):
        assert any(expected in error for error in errors), expected


def test_policy_validation_rejects_invalid_shape_and_values():
    errors, document = validate_entitlement_request(entitlement_payload(policy=[]))
    assert document is None
    assert "policy must be an object" in errors

    errors, document = validate_entitlement_request(
        entitlement_payload(
            policy={
                "mode": "public",
                "state": "paused",
                "human_only": "yes",
                "advisory_only": 1,
                "personal_reserved_percent": True,
                "personal_reserved_schedule": 12,
                "shared_with_member_ids": ["ok-member", "bad member"],
            }
        )
    )
    assert document is None
    assert any("policy.mode" in error for error in errors)
    assert any("policy.state" in error for error in errors)
    assert any("policy.human_only" in error for error in errors)
    assert any("policy.advisory_only" in error for error in errors)
    assert any("personal_reserved_percent" in error for error in errors)
    assert any("personal_reserved_schedule" in error for error in errors)
    assert any("shared_with_member_ids" in error for error in errors)

    errors, document = validate_entitlement_request(entitlement_payload(policy={"personal_reserved_percent": 101}))
    assert document is None
    assert any("0 through 100" in error for error in errors)


def test_pool_validation_rejects_invalid_shapes_and_duplicates():
    for pools in ({}, []):
        errors, document = validate_entitlement_request(entitlement_payload(pools=pools))
        assert document is None
        assert any("pools must be a non-empty array" in error for error in errors)

    errors, document = validate_entitlement_request(entitlement_payload(pools=["not-an-object"]))
    assert document is None
    assert any("pools[0] must be an object" in error for error in errors)

    errors, document = validate_entitlement_request(
        entitlement_payload(
            pools=[
                {"pool_id": "bad/pool", "scope": " ", "renewal": [], "declared_cost": [], "windows": {}},
                {"pool_id": "bad/pool", "scope": "account"},
                {"pool_id": "dupe", "scope": "account"},
                {"pool_id": "dupe", "scope": "account"},
            ]
        )
    )
    assert document is None
    assert any("scope" in error for error in errors)
    assert any("pool_id" in error for error in errors)
    assert any("duplicates pool_id/scope" in error for error in errors)
    assert any("renewal" in error for error in errors)
    assert any("declared_cost" in error for error in errors)
    assert any("windows" in error for error in errors)


def test_collector_validation_rejects_invalid_shapes_and_values():
    errors, document = validate_entitlement_request(entitlement_payload(collectors={}))
    assert document is None
    assert any("collectors must be an array" in error for error in errors)

    errors, document = validate_entitlement_request(entitlement_payload(collectors=["not-an-object"]))
    assert document is None
    assert any("collectors[0] must be an object" in error for error in errors)

    errors, document = validate_entitlement_request(
        entitlement_payload(
            collectors=[
                {
                    "registration_id": "bad/collector",
                    "node": 1,
                    "harness": 2,
                    "probe": 3,
                    "status": "unknown",
                }
            ]
        )
    )
    assert document is None
    assert any("registration_id" in error for error in errors)
    assert any("node" in error for error in errors)
    assert any("harness" in error for error in errors)
    assert any("probe" in error for error in errors)
    assert any("status" in error for error in errors)


def test_explicit_null_collection_source_is_normalized_and_caller_headers_are_read():
    errors, document = validate_entitlement_request(entitlement_payload(collection_source=None))
    assert errors == []
    assert document["collection_source"] == {"kind": "operator-declared"}

    from metewright.portfolio import caller_principal

    assert caller_principal({}) == ("default", "default")
    assert caller_principal({"X-Metewright-Tenant": "factory", "X-Metewright-Member": "member-a"}) == (
        "factory",
        "member-a",
    )


def test_can_read_edge_cases_for_tenant_caller_policy_and_restricted_list():
    members = [member("member-a"), member("member-b"), member("member-c")]
    members[1]["status"] = "revoked"
    row = entitlement("ent-a", "member-a", "seat-a", mode="assignable")
    row["policy"]["shared_with_member_ids"] = ["member-c"]

    assert can_read_entitlement(row, "other-tenant", "member-a", members) is False
    assert can_read_entitlement(row, "factory", "member-b", members) is False
    assert can_read_entitlement(row, "factory", "missing-member", members) is False
    assert can_read_entitlement(row, "factory", "member-c", members) is True

    row["policy"]["state"] = "revoked"
    assert can_read_entitlement(row, "factory", "member-c", members) is False
    row["policy"]["state"] = "enabled"
    row["status"] = "revoked"
    assert can_read_entitlement(row, "factory", "member-c", members) is False
    row["status"] = "active"
    row["policy"]["mode"] = "private"
    assert can_read_entitlement(row, "factory", "member-c", members) is False


def test_api_member_registration_create_update_and_validation_error():
    from metewright.api import register_portfolio_member

    store = SqliteStore(":memory:")
    try:
        response, status, error = register_portfolio_member(store, member("member-a"), actor_member_id="operator")
        assert error is None
        assert status == 201
        assert response["status"] == "created"
        response, status, error = register_portfolio_member(store, member("member-a"), actor_member_id="operator")
        assert error is None
        assert status == 200
        assert response["status"] == "updated"
        response, status, error = register_portfolio_member(store, {"member_id": "bad/member"})
        assert response is None
        assert status == 422
        assert error["error"] == "invalid_portfolio_member"
    finally:
        store.close()


def test_api_entitlement_registration_owner_and_seat_conflict_paths():
    from metewright.api import register_portfolio_entitlement

    store = SqliteStore(":memory:")
    try:
        response, status, error = register_portfolio_entitlement(store, entitlement("ent-a", "missing", "seat-a"))
        assert response is None
        assert status == 422
        assert "does not identify" in error["details"][0]

        revoked_owner = member("member-r")
        revoked_owner["status"] = "revoked"
        store.upsert_portfolio_member(revoked_owner)
        response, status, error = register_portfolio_entitlement(store, entitlement("ent-r", "member-r", "seat-r"))
        assert response is None
        assert status == 422
        assert "revoked" in error["details"][0]

        store.upsert_portfolio_member(member("member-a"))
        response, status, error = register_portfolio_entitlement(store, entitlement("ent-a", "member-a", "seat-a"))
        assert error is None
        assert status == 201
        response, status, error = register_portfolio_entitlement(store, entitlement("ent-a", "member-a", "seat-a"))
        assert error is None
        assert status == 200
        response, status, error = register_portfolio_entitlement(store, entitlement("ent-b", "member-a", "seat-a"))
        assert response is None
        assert status == 409
        assert error["error"] == "portfolio_entitlement_conflict"

        bad = entitlement("ent-c", "member-a", "seat-c")
        bad["plan"] = {"token": "synthetic"}
        response, status, error = register_portfolio_entitlement(store, bad)
        assert response is None
        assert status == 422
        assert error["error"] == "invalid_portfolio_entitlement"
    finally:
        store.close()


def test_api_scoped_detail_revoke_members_and_events_responses():
    from metewright.api import (
        entitlement_detail_response,
        entitlements_response,
        portfolio_events_response,
        portfolio_members_response,
        revoke_entitlement_response,
    )

    store = SqliteStore(":memory:")
    try:
        store.upsert_portfolio_member(member("member-a"))
        store.upsert_portfolio_member(member("member-b"))
        store.upsert_portfolio_entitlement(entitlement("ent-a", "member-a", "seat-a"))
        response = entitlements_response(store, "factory", "member-a")
        assert response["count"] == 1
        assert response["entitlements"][0]["entitlement_id"] == "ent-a"
        assert entitlements_response(store, "factory", "member-b")["count"] == 0
        assert entitlement_detail_response(store, "factory", "member-a", "ent-a") is not None
        assert entitlement_detail_response(store, "factory", "member-b", "ent-a") is None
        assert portfolio_members_response(store, "factory")["schema_version"] == "metewright.portfolio-members.v1"
        assert portfolio_events_response(store, "factory")["schema_version"] == "metewright.portfolio-events.v1"

        response, status, error = revoke_entitlement_response(store, "factory", "ent-a", actor_member_id="member-a")
        assert error is None
        assert status == 200
        assert response["entitlement"]["status"] == "revoked"
        response, status, error = revoke_entitlement_response(store, "factory", "missing")
        assert response is None
        assert status == 404
        assert error["error"] == "entitlement_not_found"
    finally:
        store.close()


def test_preexisting_registry_rows_migrate_on_store_open(tmp_path):
    db = tmp_path / "registry-only.db"
    store = SqliteStore(db)
    try:
        store.connection.execute(
            f"INSERT INTO {store._t('seats')} (provider, account_key, seat, disabled, created_at, updated_at) "
            "VALUES ('claude', 'legacy-acct', 'legacy-seat', 0, '2026-01-01T00:00:00Z', '2026-01-01T00:00:00Z')"
        )
        store.connection.commit()
    finally:
        store.close()

    reopened = SqliteStore(db)
    try:
        rows = reopened.portfolio_entitlements("default")
        assert len(rows) == 1
        assert rows[0]["provider"] == "claude"
        assert rows[0]["account"] == "legacy-acct"
        assert rows[0]["seat"] == "legacy-seat"
        assert rows[0]["owner_member_id"] == "default"
    finally:
        reopened.close()
