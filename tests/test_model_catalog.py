from __future__ import annotations

import copy
import json
import time
from pathlib import Path

from jsonschema import Draft202012Validator, FormatChecker

from metewright.api import (
    append_catalog_override_document,
    catalog_candidates_response,
    catalog_diff_response,
    import_catalog_document,
)
from metewright.model_catalog import (
    IMPORT_SCHEMA_VERSION,
    accessibility_for_candidate,
    adapt_litellm_cost_map,
    adapt_provider_docs,
    diff_snapshots,
    overlay_candidates,
    pricing_summary,
    validate_catalog_import,
    validate_field_entry,
    validate_override_request,
    validate_provenance,
)
from metewright.portfolio import validate_entitlement_request, validate_member_request
from metewright.store import SqliteStore

ROOT = Path(__file__).resolve().parents[1]
SOURCE_URL = "https://example.invalid/catalog"
FETCHED_AT = "2026-12-01T00:00:00Z"


def provenance(kind="declared"):
    return {
        "kind": kind,
        "source": "fixture",
        "source_url": SOURCE_URL,
        "fetched_at": FETCHED_AT,
        "effective_date": "2026-12-01",
    }


def field(value, kind="declared"):
    return {"value": value, "provenance": provenance(kind)}


def make_candidate(provider="alpha", route="subscription", model="alpha-pro", lifecycle="current", price=3.5):
    fields = {
        "context_tokens": field(200000),
        "output_tokens": field(8192),
        "modalities": field(["text"]),
        "tool_support": field(True),
        "reasoning_levels": field(["medium"]),
        "caching": field({"supported": True}),
    }
    if price is not None:
        fields["price_input_usd_per_mtok"] = field(price)
        fields["price_output_usd_per_mtok"] = field(15.0)
    return {
        "provider": provider,
        "route": route,
        "deployment": "fixture-deployment",
        "model": {"id": model, "version": "2026-01"},
        "harness": {"id": f"{provider}-cli", "version": "1.0"},
        "entitlement": {"provider": provider, "account": f"acct-{provider}", "seat": "primary"},
        "configuration": {"region": "test"},
        "lifecycle": lifecycle,
        "fields": fields,
    }


def import_document(price=3.5, retired=True):
    candidates = [
        make_candidate(price=price),
        make_candidate(route="api", price=price),
        make_candidate(provider="beta", price=None),
    ]
    if retired:
        candidates.append(make_candidate(model="alpha-old", lifecycle="retired", price=price))
    return {
        "schema_version": IMPORT_SCHEMA_VERSION,
        "source": {"adapter": "provider-docs", "source_url": SOURCE_URL, "fetched_at": FETCHED_AT},
        "candidates": candidates,
    }


def normalized_import(price=3.5, retired=True):
    errors, document = validate_catalog_import(import_document(price=price, retired=retired))
    assert errors == []
    return document


def override_document(candidate_key, value=7.77):
    return {
        "schema_version": "metewright.model-catalog-override.v1",
        "tenant_id": "default",
        "candidate_key": candidate_key,
        "fields": {
            "price_input_usd_per_mtok": {
                "value": value,
                "provenance": {
                    "kind": "override",
                    "source": "operator-fixture",
                    "source_url": "operator://fixture",
                    "fetched_at": "2026-12-02T00:00:00Z",
                    "effective_date": "2026-12-02",
                },
            }
        },
        "reason": "test override",
    }


def test_import_validation_normalizes_candidate_keys_and_schema_validates_fixture():
    errors, document = validate_catalog_import(import_document())
    assert errors == []
    assert document["snapshot_id"].startswith("cat-")
    assert len({row["candidate_key"] for row in document["candidates"]}) == 4
    schema = json.loads((ROOT / "schemas" / "model-catalog-import.schema.json").read_text())
    Draft202012Validator(schema, format_checker=FormatChecker()).validate(import_document())
    regional = import_document()
    regional["candidates"][0]["fields"]["context_tokens"]["provenance"]["region"] = "us-test-1"
    regional["candidates"][0]["fields"]["context_tokens"]["provenance"]["route"] = "subscription"
    Draft202012Validator(schema, format_checker=FormatChecker()).validate(regional)
    errors, regional_document = validate_catalog_import(regional)
    assert errors == [] and regional_document is not None
    assert (ROOT / "schemas" / "model-catalog-import.schema.json").read_text() == (
        ROOT / "metewright" / "schemas" / "model-catalog-import.schema.json"
    ).read_text()
    assert (ROOT / "schemas" / "model-catalog-override.schema.json").read_text() == (
        ROOT / "metewright" / "schemas" / "model-catalog-override.schema.json"
    ).read_text()
    override_schema = json.loads((ROOT / "schemas" / "model-catalog-override.schema.json").read_text())
    Draft202012Validator(override_schema, format_checker=FormatChecker()).validate(override_document("catcand-fixture"))


def test_openapi_catalog_candidates_schema_accepts_unknown_price_provenance_null():
    store = SqliteStore(":memory:")
    try:
        store.import_catalog(normalized_import())
        response, status, error = catalog_candidates_response(store, "default")
        assert error is None and status == 200
        beta = next(row for row in response["candidates"] if row["provider"] == "beta")
        assert beta["pricing"]["input_usd_per_mtok"] == {"status": "unknown", "value": None, "provenance": None}
        openapi = json.loads((ROOT / "schemas" / "http-api.openapi.json").read_text())
        response_schema = {
            "$ref": "#/components/schemas/CatalogCandidatesResponse",
            "components": openapi["components"],
        }
        Draft202012Validator(response_schema, format_checker=FormatChecker()).validate(response)
    finally:
        store.close()


def test_import_validation_rejects_missing_provenance_bad_identity_and_secrets():
    bad = import_document()
    del bad["candidates"][0]["fields"]["context_tokens"]["provenance"]["source_url"]
    bad["candidates"][1]["provider"] = ""
    bad["candidates"][2]["fields"]["context_tokens"]["api_key"] = "not-allowed"
    errors, document = validate_catalog_import(bad)
    assert document is None
    assert any("source_url" in error for error in errors)
    assert any("provider" in error for error in errors)
    assert any("credential-like" in error for error in errors)

    errors, document = validate_catalog_import(None)
    assert document is None
    assert errors == ["catalog import must be an object"]

    nonfinite = import_document()
    nonfinite["candidates"][0]["fields"]["context_tokens"]["value"] = float("nan")
    errors, document = validate_catalog_import(nonfinite)
    assert document is None
    assert any("finite JSON numbers" in error for error in errors)

    smuggled = import_document()
    smuggled["candidates"][0]["fields"]["context_tokens"]["provenance"]["kind"] = "override"
    errors, document = validate_catalog_import(smuggled)
    assert document is None
    assert any("must be declared or observed" in error for error in errors)

    implicit = import_document()
    del implicit["candidates"][0]["lifecycle"]
    errors, document = validate_catalog_import(implicit)
    assert document is None
    assert any("lifecycle is required" in error for error in errors)


def test_field_and_provenance_validation_reject_malformed_values():
    errors = []
    validate_provenance(None, "prov", errors)
    validate_provenance(
        {
            "kind": "invented",
            "source": "",
            "source_url": None,
            "fetched_at": "not-a-time",
            "effective_date": "2026-99-99",
        },
        "prov",
        errors,
    )
    validate_field_entry(None, "field", errors)
    validate_field_entry({"provenance": None}, "field", errors)
    assert any("prov must be an object" in error for error in errors)
    assert any("kind must be declared" in error for error in errors)
    assert any("source must be a non-empty string" in error for error in errors)
    assert any("fetched_at must be an ISO-8601 datetime" in error for error in errors)
    assert any("effective_date must be an ISO-8601 date" in error for error in errors)
    assert any("field must be an object" in error for error in errors)
    assert any("field.value is required" in error for error in errors)


def test_import_validation_rejects_malformed_structure_and_duplicate_candidates():
    bad = import_document()
    bad["unexpected"] = True
    bad["source"]["fetched_at"] = "not-a-time"
    bad["candidates"].append("not-an-object")
    errors, document = validate_catalog_import(bad)
    assert document is None
    assert any("unexpected top-level fields" in error for error in errors)
    assert any("source.fetched_at must be an ISO-8601 datetime" in error for error in errors)
    assert any("must be an object" in error for error in errors)

    bad = import_document()
    bad["candidates"][0].update(
        {
            "route": "",
            "deployment": "",
            "model": {},
            "harness": {},
            "entitlement": {"provider": "", "account": 1, "seat": 2, "billing_account": 3},
            "lifecycle": "unknown",
            "configuration": [],
            "fields": {},
        }
    )
    errors, document = validate_catalog_import(bad)
    assert document is None
    for fragment in (
        "route must be a non-empty string",
        "deployment must be a non-empty string",
        "model.id must be a non-empty string",
        "harness.id must be a non-empty string",
        "entitlement.provider must be a non-empty string",
        "entitlement.account must be a string or null",
        "entitlement.seat must be a string or null",
        "entitlement.billing_account must be a string or null",
        "lifecycle must be current or retired",
        "configuration must be an object",
        "fields must be a non-empty object",
    ):
        assert any(fragment in error for error in errors)

    duplicate = import_document(retired=False)
    duplicate["candidates"].append(copy.deepcopy(duplicate["candidates"][0]))
    errors, document = validate_catalog_import(duplicate)
    assert document is None
    assert any("duplicates candidate identity" in error for error in errors)

    empty_candidates = import_document()
    empty_candidates["candidates"] = []
    errors, document = validate_catalog_import(empty_candidates)
    assert document is None
    assert any("candidates must be a non-empty array" in error for error in errors)


def test_override_validation_rejects_malformed_structure():
    errors, document = validate_override_request(None)
    assert document is None
    assert errors == ["catalog override must be an object"]

    missing_tenant = override_document("catcand-fixture")
    del missing_tenant["tenant_id"]
    errors, document = validate_override_request(missing_tenant)
    assert document is None
    assert any("tenant_id must be an opaque id" in error for error in errors)

    bad = override_document("catcand-fixture")
    bad["schema_version"] = "wrong"
    bad["tenant_id"] = "bad tenant!"
    bad["candidate_key"] = "bad candidate!"
    bad["fields"] = {}
    errors, document = validate_override_request(bad)
    assert document is None
    assert any("schema_version" in error for error in errors)
    assert any("tenant_id" in error for error in errors)
    assert any("candidate_key" in error for error in errors)
    assert any("fields must be a non-empty object" in error for error in errors)

    caller_timestamped = override_document("catcand-fixture")
    caller_timestamped["created_at"] = "2000-01-01T00:00:00Z"
    errors, document = validate_override_request(caller_timestamped)
    assert document is None
    assert any("unexpected top-level fields" in error and "created_at" in error for error in errors)

    bad_reason = override_document("catcand-fixture")
    bad_reason["reason"] = {"not": "a string"}
    errors, document = validate_override_request(bad_reason)
    assert document is None
    assert any("reason must be a string" in error for error in errors)

    nonfinite = override_document("catcand-fixture")
    nonfinite["fields"]["price_input_usd_per_mtok"]["value"] = float("inf")
    errors, document = validate_override_request(nonfinite)
    assert document is None
    assert any("finite JSON numbers" in error for error in errors)


def test_store_import_is_immutable_idempotent_and_retains_snapshots():
    store = SqliteStore(":memory:")
    try:
        first = normalized_import(price=3.5)
        second = normalized_import(price=4.25, retired=False)
        imported = store.import_catalog(first)
        assert imported["imported"] is True
        duplicate = store.import_catalog(first)
        assert duplicate["duplicate"] is True
        refreshed = store.import_catalog(second)
        assert refreshed["snapshot_id"] != imported["snapshot_id"]
        assert [row["snapshot_id"] for row in store.catalog_snapshots()] == [
            imported["snapshot_id"],
            refreshed["snapshot_id"],
        ]
        assert len(store.catalog_candidates(imported["snapshot_id"])) == 4
        assert len(store.catalog_candidates(refreshed["snapshot_id"])) == 3
        assert store.latest_catalog_snapshot()["snapshot_id"] == refreshed["snapshot_id"]
        assert store.catalog_candidate_exists(first["candidates"][0]["candidate_key"]) is True
        assert store.catalog_candidate_exists("catcand-missing") is False
    finally:
        store.close()


def test_accessibility_overlay_distinguishes_subscription_api_and_unknown_access():
    candidate = make_candidate()
    api_candidate = make_candidate(route="api")
    errors, entitlement = validate_entitlement_request(
        {
            "entitlement_id": "ent-alpha",
            "owner_member_id": "default",
            "provider": "alpha",
            "account": "acct-alpha",
            "seat": "primary",
            "model_harness_mappings": [{"model": "alpha-pro", "harness": "alpha-cli"}],
        }
    )
    assert errors == []
    assert accessibility_for_candidate(candidate, entitlement)["status"] == "accessible"
    api_access = accessibility_for_candidate(api_candidate, entitlement)
    assert api_access["status"] == "not-accessible"
    assert "non-subscription route" in api_access["reason"]
    assert accessibility_for_candidate(candidate, None)["status"] == "unknown"

    unmapped = copy.deepcopy(entitlement)
    unmapped["model_harness_mappings"] = [{"model": "other", "harness": "other-cli"}]
    assert accessibility_for_candidate(candidate, unmapped)["status"] == "not-accessible"
    unmapped["model_harness_mappings"] = []
    assert accessibility_for_candidate(candidate, unmapped)["status"] == "unknown"
    unmapped["model_harness_mappings"] = [{}]
    assert accessibility_for_candidate(candidate, unmapped)["status"] == "not-accessible"
    unmapped["model_harness_mappings"] = [{"model": "*", "harness": "alpha-cli"}]
    assert accessibility_for_candidate(candidate, unmapped)["status"] == "accessible"
    revoked = copy.deepcopy(entitlement)
    revoked["status"] = "revoked"
    assert accessibility_for_candidate(candidate, revoked)["status"] == "not-accessible"


def test_accessibility_overlay_uses_member_scoped_portfolio_visibility():
    store = SqliteStore(":memory:")
    try:
        for member_id in ("owner", "other"):
            errors, member = validate_member_request({"tenant_id": "default", "member_id": member_id})
            assert errors == []
            store.upsert_portfolio_member(member)
        errors, entitlement = validate_entitlement_request(
            {
                "entitlement_id": "ent-private-alpha",
                "owner_member_id": "owner",
                "provider": "alpha",
                "account": "acct-alpha",
                "seat": "primary",
                "model_harness_mappings": [{"model": "alpha-pro", "harness": "alpha-cli"}],
            }
        )
        assert errors == []
        store.upsert_portfolio_entitlement(entitlement)
        document = normalized_import(retired=False)
        store.import_catalog(document)
        owner_view, status, error = catalog_candidates_response(store, "default", member_id="owner")
        assert error is None and status == 200
        owner_subscription = next(row for row in owner_view["candidates"] if row["route"] == "subscription")
        assert owner_subscription["accessibility"]["status"] == "accessible"

        other_view, status, error = catalog_candidates_response(store, "default", member_id="other")
        assert error is None and status == 200
        other_subscription = next(row for row in other_view["candidates"] if row["route"] == "subscription")
        assert other_subscription["accessibility"]["status"] == "unknown"
        assert "entitlement_id" not in other_subscription["accessibility"]

        store.revoke_portfolio_entitlement("default", "ent-private-alpha", actor_member_id="owner")
        revoked_view, status, error = catalog_candidates_response(store, "default", member_id="owner")
        assert error is None and status == 200
        revoked_subscription = next(row for row in revoked_view["candidates"] if row["route"] == "subscription")
        assert revoked_subscription["accessibility"]["status"] == "not-accessible"
        assert revoked_subscription["accessibility"]["entitlement_id"] == "ent-private-alpha"
    finally:
        store.close()


def test_billing_account_can_key_account_level_entitlement_evidence():
    candidate = make_candidate()
    candidate["entitlement"] = {"provider": "alpha", "billing_account": "acct-alpha"}
    errors, entitlement = validate_entitlement_request(
        {
            "entitlement_id": "ent-billing-alpha",
            "owner_member_id": "default",
            "provider": "alpha",
            "account": "acct-alpha",
            "seat": "primary",
            "model_harness_mappings": [{"model": "alpha-pro", "harness": "alpha-cli"}],
        }
    )
    assert errors == []
    rows = overlay_candidates(
        [candidate],
        lambda provider, account, seat: entitlement if account == "acct-alpha" and seat is None else None,
        [],
        "default",
        None,
    )
    assert rows[0]["accessibility"]["status"] == "accessible"


def test_unknown_price_is_never_zero_and_free_zero_price_is_known():
    unknown = pricing_summary({})
    assert unknown["input_usd_per_mtok"] == {"status": "unknown", "value": None, "provenance": None}
    free = pricing_summary({"price_input_usd_per_mtok": field(0)})
    assert free["input_usd_per_mtok"]["status"] == "known"
    assert free["input_usd_per_mtok"]["value"] == 0


def test_override_is_append_versioned_temporal_and_survives_public_refresh():
    store = SqliteStore(":memory:")
    try:
        first = normalized_import(price=3.5)
        store.import_catalog(first)
        subscription = next(row for row in first["candidates"] if row["route"] == "subscription")
        candidate_key = subscription["candidate_key"]

        before_override, status, error = catalog_candidates_response(store, "default", first["snapshot_id"])
        assert error is None and status == 200
        before_row = next(row for row in before_override["candidates"] if row["candidate_key"] == candidate_key)
        assert before_row["fields"]["price_input_usd_per_mtok"]["value"] == 3.5

        time.sleep(0.02)
        errors, override = validate_override_request(override_document(candidate_key))
        assert errors == []
        direct_store_input = copy.deepcopy(override)
        direct_store_input["created_at"] = "2000-01-01T00:00:00Z"
        stored_override = store.append_catalog_override(direct_store_input)
        assert stored_override["sequence"] == 1
        assert stored_override["created_at"] != "2000-01-01T00:00:00Z"

        context_override = override_document(candidate_key, value=7.77)
        context_override["fields"] = {
            "context_tokens": {
                "value": 222222,
                "provenance": copy.deepcopy(override["fields"]["price_input_usd_per_mtok"]["provenance"]),
            }
        }
        context_override["reason"] = "partial context correction"
        errors, parsed_context_override = validate_override_request(context_override)
        assert errors == []
        stored_context_override = store.append_catalog_override(parsed_context_override)
        assert stored_context_override["sequence"] == 2

        immediate, status, error = catalog_candidates_response(store, "default")
        assert error is None and status == 200
        immediate_row = next(row for row in immediate["candidates"] if row["candidate_key"] == candidate_key)
        assert immediate_row["fields"]["price_input_usd_per_mtok"]["value"] == 7.77

        time.sleep(0.02)
        second = normalized_import(price=4.25, retired=False)
        store.import_catalog(second)
        current, status, error = catalog_candidates_response(store, "default", second["snapshot_id"])
        assert error is None
        current_row = next(row for row in current["candidates"] if row["candidate_key"] == candidate_key)
        overridden = current_row["fields"]["price_input_usd_per_mtok"]
        assert overridden["value"] == 7.77
        assert overridden["provenance"]["kind"] == "override"
        assert overridden["public_value"] == 4.25
        assert current_row["fields"]["context_tokens"]["value"] == 222222
        assert current_row["override"]["sequence"] == 2

        historical, status, error = catalog_candidates_response(store, "default", first["snapshot_id"])
        assert error is None
        historical_row = next(row for row in historical["candidates"] if row["candidate_key"] == candidate_key)
        assert historical_row["fields"]["price_input_usd_per_mtok"]["value"] == 3.5
        assert "override" not in historical_row
    finally:
        store.close()


def test_diff_snapshots_reports_added_removed_changed_and_field_changes():
    before_doc = normalized_import(price=3.5)
    after_doc = normalized_import(price=4.25, retired=False)
    before = before_doc["candidates"]
    after = after_doc["candidates"]
    diff = diff_snapshots(before, after, before_doc["snapshot_id"], after_doc["snapshot_id"])
    assert diff["summary"] == {"added": 0, "removed": 1, "changed": 2}
    assert diff["removed"][0]["lifecycle"] == "retired"
    assert all("price_input_usd_per_mtok" in row["field_changes"] for row in diff["changed"])

    added_candidate = make_candidate(provider="gamma", model="gamma-new")
    errors, added_document = validate_catalog_import(
        {**import_document(retired=False), "candidates": [*after_doc["candidates"], added_candidate]}
    )
    assert errors == []
    forward_diff = diff_snapshots(
        after, added_document["candidates"], after_doc["snapshot_id"], added_document["snapshot_id"]
    )
    assert forward_diff["summary"]["added"] == 1
    assert forward_diff["added"][0]["provider"] == "gamma"


def test_api_helpers_reject_invalid_import_override_and_unknown_snapshot():
    store = SqliteStore(":memory:")
    try:
        response, status, error = import_catalog_document(store, {"schema_version": "wrong"})
        assert response is None and status == 422 and error["error"] == "invalid_model_catalog_import"
        response, status, error = catalog_candidates_response(store, "default", "cat-missing")
        assert response is None and status == 404 and error["error"] == "catalog_snapshot_not_found"

        document = normalized_import()
        response, status, error = import_catalog_document(store, import_document())
        assert error is None and status == 201
        candidate_key = document["candidates"][0]["candidate_key"]
        bad_override = override_document(candidate_key)
        bad_override["fields"]["price_input_usd_per_mtok"]["provenance"]["kind"] = "declared"
        response, status, error = append_catalog_override_document(store, bad_override)
        assert response is None and status == 422
        response, status, error = append_catalog_override_document(store, override_document("catcand-missing"))
        assert response is None and status == 404
        response, status, error = catalog_diff_response(store, document["snapshot_id"], "cat-missing")
        assert response is None and status == 404
    finally:
        store.close()


def test_litellm_adapter_normalizes_pinned_cost_map_without_network():
    adapted = adapt_litellm_cost_map(
        {
            "fixture-model": {
                "litellm_provider": "fixture",
                "max_input_tokens": 128000,
                "max_output_tokens": 4096,
                "supports_tool_choice": True,
                "supports_prompt_caching": True,
                "mode": "chat",
                "input_cost_per_token": 0.000001,
                "output_cost_per_token": 0.000002,
                "cache_read_input_token_cost": 0.0000001,
            }
        },
        source_url="https://example.invalid/litellm-pinned.json",
        fetched_at=FETCHED_AT,
        effective_date="2026-12-01",
    )
    errors, document = validate_catalog_import(adapted)
    assert errors == []
    row = document["candidates"][0]
    assert row["route"] == "api"
    assert row["fields"]["price_input_usd_per_mtok"]["value"] == 1.0
    assert row["fields"]["price_cached_input_usd_per_mtok"]["value"] == 0.1

    sparse = adapt_litellm_cost_map(
        {"ignored": "not-a-dict", "sparse-model": {"provider": "sparse"}},
        source_url="https://example.invalid/litellm-pinned.json",
        fetched_at=FETCHED_AT,
        effective_date="2026-12-01",
    )
    assert len(sparse["candidates"]) == 1
    assert sparse["candidates"][0]["provider"] == "sparse"
    assert sparse["candidates"][0]["fields"] == {}


def test_provider_docs_adapter_preserves_neutral_shape():
    adapted = adapt_provider_docs(import_document())
    assert adapted["schema_version"] == IMPORT_SCHEMA_VERSION
    errors, document = validate_catalog_import(adapted)
    assert errors == []
    assert document is not None
