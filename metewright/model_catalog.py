"""Versioned model/provider/harness catalog contract and overlay logic.

The catalog is deliberately evidence-first: imported public facts are immutable
snapshot rows, while tenant/org overrides and portfolio entitlement evidence are
separate overlay layers. Public catalog data alone never proves access.
"""

from __future__ import annotations

import copy
import hashlib
import json
import math
from datetime import datetime
from typing import Any

from metewright.portfolio import stable_id, valid_id
from metewright.security import is_secret_key

IMPORT_SCHEMA_VERSION = "metewright.model-catalog-import.v1"
SNAPSHOT_SCHEMA_VERSION = "metewright.model-catalog-snapshot.v1"
CANDIDATE_SCHEMA_VERSION = "metewright.model-catalog-candidate.v1"
LIST_SCHEMA_VERSION = "metewright.model-catalog-list.v1"
DIFF_SCHEMA_VERSION = "metewright.model-catalog-diff.v1"
OVERRIDE_SCHEMA_VERSION = "metewright.model-catalog-override.v1"

PROVENANCE_KINDS = {"declared", "observed", "override"}
LIFECYCLES = {"current", "retired"}
ACCESSIBILITY_STATUSES = {"accessible", "not-accessible", "unknown"}

CAPABILITY_FIELDS = {
    "context_tokens",
    "output_tokens",
    "modalities",
    "tool_support",
    "reasoning_levels",
    "caching",
}
PRICE_FIELD_MAP = {
    "price_input_usd_per_mtok": "input_usd_per_mtok",
    "price_output_usd_per_mtok": "output_usd_per_mtok",
    "price_cached_input_usd_per_mtok": "cached_input_usd_per_mtok",
}


def canonical_json(value: Any) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False)


def _secretish_path(value: Any, path: str = "document") -> str | None:
    if isinstance(value, dict):
        for key, child in value.items():
            child_path = f"{path}.{key}"
            if is_secret_key(key):
                return child_path
            found = _secretish_path(child, child_path)
            if found:
                return found
    elif isinstance(value, list):
        for index, child in enumerate(value):
            found = _secretish_path(child, f"{path}[{index}]")
            if found:
                return found
    return None


def _reject_secrets(document: Any) -> list[str]:
    found = _secretish_path(document)
    return [f"{found}: credential-like fields are forbidden in catalog records"] if found else []


def _nonfinite_json_path(value: Any, path: str = "document") -> str | None:
    if isinstance(value, float) and not math.isfinite(value):
        return path
    if isinstance(value, dict):
        for key, child in value.items():
            child_path = f"{path}.{key}"
            found = _nonfinite_json_path(child, child_path)
            if found:
                return found
    elif isinstance(value, list):
        for index, child in enumerate(value):
            found = _nonfinite_json_path(child, f"{path}[{index}]")
            if found:
                return found
    return None


def _reject_nonfinite_json(document: Any) -> list[str]:
    found = _nonfinite_json_path(document)
    return [f"{found}: catalog records must contain only finite JSON numbers"] if found else []


def _non_empty_string(value: Any) -> bool:
    return isinstance(value, str) and bool(value.strip())


def _valid_iso_datetime(value: Any) -> bool:
    if not _non_empty_string(value):
        return False
    try:
        datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return False
    return True


def _valid_iso_date(value: Any) -> bool:
    if not _non_empty_string(value):
        return False
    try:
        datetime.strptime(value, "%Y-%m-%d")
    except ValueError:
        return False
    return True


def validate_provenance(provenance: Any, path: str, errors: list[str]) -> None:
    if not isinstance(provenance, dict):
        errors.append(f"{path} must be an object")
        return
    kind = provenance.get("kind")
    if kind not in PROVENANCE_KINDS:
        errors.append(f"{path}.kind must be declared, observed, or override")
    for field in ("source", "source_url", "fetched_at", "effective_date"):
        if not _non_empty_string(provenance.get(field)):
            errors.append(f"{path}.{field} must be a non-empty string")
    for field in ("region", "route"):
        if provenance.get(field) is not None and not _non_empty_string(provenance.get(field)):
            errors.append(f"{path}.{field} must be a non-empty string when present")
    if _non_empty_string(provenance.get("fetched_at")) and not _valid_iso_datetime(provenance.get("fetched_at")):
        errors.append(f"{path}.fetched_at must be an ISO-8601 datetime")
    if _non_empty_string(provenance.get("effective_date")) and not _valid_iso_date(provenance.get("effective_date")):
        errors.append(f"{path}.effective_date must be an ISO-8601 date")


def validate_field_entry(entry: Any, path: str, errors: list[str]) -> None:
    if not isinstance(entry, dict):
        errors.append(f"{path} must be an object with value and provenance")
        return
    if "value" not in entry:
        errors.append(f"{path}.value is required; omit the field when the fact is unknown")
    validate_provenance(entry.get("provenance"), f"{path}.provenance", errors)


def _validate_identity_parts(candidate: dict, path: str, errors: list[str]) -> None:
    if not _non_empty_string(candidate.get("provider")):
        errors.append(f"{path}.provider must be a non-empty string")
    if not _non_empty_string(candidate.get("route")):
        errors.append(f"{path}.route must be a non-empty string")
    if not _non_empty_string(candidate.get("deployment")):
        errors.append(f"{path}.deployment must be a non-empty string")
    for object_field, id_field in (("model", "id"), ("harness", "id")):
        value = candidate.get(object_field)
        if not isinstance(value, dict) or not _non_empty_string(value.get(id_field)):
            errors.append(f"{path}.{object_field}.{id_field} must be a non-empty string")
    entitlement = candidate.get("entitlement")
    if not isinstance(entitlement, dict):
        errors.append(f"{path}.entitlement must be an object")
    else:
        if not _non_empty_string(entitlement.get("provider")):
            errors.append(f"{path}.entitlement.provider must be a non-empty string")
        if entitlement.get("account") is not None and not isinstance(entitlement.get("account"), str):
            errors.append(f"{path}.entitlement.account must be a string or null")
        if entitlement.get("seat") is not None and not isinstance(entitlement.get("seat"), str):
            errors.append(f"{path}.entitlement.seat must be a string or null")
        if entitlement.get("billing_account") is not None and not isinstance(entitlement.get("billing_account"), str):
            errors.append(f"{path}.entitlement.billing_account must be a string or null")
    if candidate.get("lifecycle", "current") not in LIFECYCLES:
        errors.append(f"{path}.lifecycle must be current or retired")
    if not isinstance(candidate.get("configuration", {}), dict):
        errors.append(f"{path}.configuration must be an object")


def candidate_identity_key(candidate: dict) -> str:
    identity = {
        "provider": candidate["provider"],
        "route": candidate["route"],
        "deployment": candidate["deployment"],
        "model": candidate["model"],
        "harness": candidate["harness"],
        "entitlement": candidate.get("entitlement") or {},
        "configuration": candidate.get("configuration") or {},
    }
    return stable_id("catcand", canonical_json(identity))


def validate_catalog_import(document: Any) -> tuple[list[str], dict | None]:
    """Validate and normalize a pinned catalog import document."""
    if not isinstance(document, dict):
        return ["catalog import must be an object"], None
    errors = _reject_secrets(document) + _reject_nonfinite_json(document)
    normalized = copy.deepcopy(document)
    unexpected = sorted(set(normalized) - {"schema_version", "source", "candidates"})
    if unexpected:
        errors.append(f"unexpected top-level fields: {', '.join(unexpected)}")
    if normalized.get("schema_version") != IMPORT_SCHEMA_VERSION:
        errors.append(f"schema_version must be {IMPORT_SCHEMA_VERSION}")
    source = normalized.get("source")
    if not isinstance(source, dict):
        errors.append("source must be an object")
        source = {}
    for field in ("adapter", "source_url", "fetched_at"):
        if not _non_empty_string(source.get(field)):
            errors.append(f"source.{field} must be a non-empty string")
    if _non_empty_string(source.get("fetched_at")) and not _valid_iso_datetime(source.get("fetched_at")):
        errors.append("source.fetched_at must be an ISO-8601 datetime")
    candidates = normalized.get("candidates")
    if not isinstance(candidates, list) or not candidates:
        errors.append("candidates must be a non-empty array")
        candidates = []
    normalized_candidates = []
    seen_keys = set()
    for index, candidate in enumerate(candidates):
        path = f"candidates[{index}]"
        if not isinstance(candidate, dict):
            errors.append(f"{path} must be an object")
            continue
        item = copy.deepcopy(candidate)
        if "lifecycle" not in item:
            errors.append(f"{path}.lifecycle is required")
        if "configuration" not in item:
            errors.append(f"{path}.configuration is required")
        item.setdefault("lifecycle", "current")
        item.setdefault("configuration", {})
        _validate_identity_parts(item, path, errors)
        fields = item.get("fields")
        if not isinstance(fields, dict) or not fields:
            errors.append(f"{path}.fields must be a non-empty object")
            fields = {}
        for field_name, entry in sorted(fields.items()):
            validate_field_entry(entry, f"{path}.fields.{field_name}", errors)
            if isinstance(entry, dict) and isinstance(entry.get("provenance"), dict):
                if entry["provenance"].get("kind") == "override":
                    errors.append(
                        f"{path}.fields.{field_name}.provenance.kind must be declared or observed in a public import"
                    )
        item["fields"] = fields
        if errors:
            continue
        key = candidate_identity_key(item)
        if key in seen_keys:
            errors.append(f"{path} duplicates candidate identity")
        seen_keys.add(key)
        item["candidate_key"] = key
        item["candidate_id"] = key
        normalized_candidates.append(item)
    if errors:
        return errors, None
    normalized["candidates"] = normalized_candidates
    fingerprint = canonical_json({"source": normalized["source"], "candidates": normalized_candidates})
    normalized["snapshot_id"] = f"cat-{hashlib.sha256(fingerprint.encode('utf-8')).hexdigest()[:20]}"
    return [], normalized


def validate_override_request(document: Any) -> tuple[list[str], dict | None]:
    """Validate and normalize a tenant/org catalog override."""
    if not isinstance(document, dict):
        return ["catalog override must be an object"], None
    errors = _reject_secrets(document) + _reject_nonfinite_json(document)
    normalized = copy.deepcopy(document)
    unexpected = sorted(set(normalized) - {"schema_version", "tenant_id", "candidate_key", "fields", "reason"})
    if unexpected:
        errors.append(f"unexpected top-level fields: {', '.join(unexpected)}")
    if normalized.get("schema_version") != OVERRIDE_SCHEMA_VERSION:
        errors.append(f"schema_version must be {OVERRIDE_SCHEMA_VERSION}")
    tenant_id = normalized.get("tenant_id")
    if not valid_id(tenant_id):
        errors.append("tenant_id must be an opaque id")
    if not valid_id(normalized.get("candidate_key")):
        errors.append("candidate_key must be an opaque catalog candidate id")
    if normalized.get("reason") is not None and not isinstance(normalized.get("reason"), str):
        errors.append("reason must be a string when present")
    fields = normalized.get("fields")
    if not isinstance(fields, dict) or not fields:
        errors.append("fields must be a non-empty object")
        fields = {}
    for field_name, entry in sorted(fields.items()):
        validate_field_entry(entry, f"fields.{field_name}", errors)
        if isinstance(entry, dict) and isinstance(entry.get("provenance"), dict):
            if entry["provenance"].get("kind") != "override":
                errors.append(f"fields.{field_name}.provenance.kind must be override")
    if errors:
        return errors, None
    normalized["fields"] = fields
    return [], normalized


def pricing_summary(fields: dict) -> dict:
    summary = {}
    for field_name, output_name in PRICE_FIELD_MAP.items():
        entry = fields.get(field_name)
        if not isinstance(entry, dict) or entry.get("value") is None:
            summary[output_name] = {"status": "unknown", "value": None, "provenance": None}
        else:
            summary[output_name] = {
                "status": "known",
                "value": entry.get("value"),
                "provenance": copy.deepcopy(entry.get("provenance")),
            }
    return summary


def _mapping_matches(mapping: dict, model_id: str, harness_id: str) -> bool:
    # Mapping dimensions must be explicit. Absent/null metadata is not wildcard
    # evidence; callers must write "*" when a subscription intentionally covers
    # every model or harness on that dimension.
    model = mapping.get("model")
    harness = mapping.get("harness")
    return model in {"*", model_id} and harness in {"*", harness_id}


def accessibility_for_candidate(candidate: dict, entitlement: dict | None) -> dict:
    """Overlay portfolio entitlement evidence without inventing access.

    The portfolio registry represents authorized subscription capacity. Public
    catalog facts alone therefore produce `unknown`; API routes are explicitly
    not accessible merely because a subscription entitlement exists.
    """
    entitlement_ref = candidate.get("entitlement") or {}
    base = {
        "entitlement_provider": entitlement_ref.get("provider"),
        "entitlement_account": entitlement_ref.get("account"),
        "entitlement_seat": entitlement_ref.get("seat"),
    }
    if entitlement is None:
        return {
            **base,
            "status": "unknown",
            "reason": "no matching portfolio entitlement evidence; public catalog facts do not imply access",
        }
    if entitlement.get("status") == "revoked" or (entitlement.get("policy") or {}).get("state") == "revoked":
        return {
            **base,
            "status": "not-accessible",
            "reason": "matching portfolio entitlement is revoked",
            "entitlement_id": entitlement.get("entitlement_id"),
        }
    if candidate.get("route") != "subscription":
        return {
            **base,
            "status": "not-accessible",
            "reason": "portfolio evidence is a subscription entitlement and does not grant this non-subscription route",
            "entitlement_id": entitlement.get("entitlement_id"),
        }
    mappings = entitlement.get("model_harness_mappings") or []
    if not mappings:
        return {
            **base,
            "status": "unknown",
            "reason": "matching entitlement has no model/harness mapping evidence",
            "entitlement_id": entitlement.get("entitlement_id"),
        }
    model_id = (candidate.get("model") or {}).get("id")
    harness_id = (candidate.get("harness") or {}).get("id")
    if any(isinstance(mapping, dict) and _mapping_matches(mapping, model_id, harness_id) for mapping in mappings):
        return {
            **base,
            "status": "accessible",
            "reason": "matching active subscription entitlement includes this model/harness mapping",
            "entitlement_id": entitlement.get("entitlement_id"),
        }
    return {
        **base,
        "status": "not-accessible",
        "reason": "matching entitlement does not include this model/harness mapping",
        "entitlement_id": entitlement.get("entitlement_id"),
    }


def latest_overrides_before(overrides: list[dict], tenant_id: str, at: str | None) -> dict[str, dict]:
    """Field-wise latest override state per candidate key, limited to `at`.

    Each append is a partial field revision. Sequence order determines the
    visible value independently for every field, so appending a pricing correction
    does not silently retract an earlier negotiated context/gateway override.
    Override metadata (created_at/reason/sequence) comes from the newest visible
    row for the candidate.
    """
    selected = {}
    for row in sorted(overrides, key=lambda item: item.get("sequence", 0)):
        if row.get("tenant_id") != tenant_id:
            continue
        if at is not None and row.get("created_at") and row["created_at"] > at:
            continue
        key = row["candidate_key"]
        merged = selected.get(key)
        if merged is None:
            merged = {"tenant_id": row.get("tenant_id"), "candidate_key": key, "fields": {}}
            selected[key] = merged
        for metadata_key in ("created_at", "reason", "sequence"):
            if metadata_key in row:
                merged[metadata_key] = row[metadata_key]
        merged["fields"].update(copy.deepcopy(row.get("fields") or {}))
    return selected


def candidate_response(candidate: dict, entitlement: dict | None, override: dict | None = None) -> dict:
    row = copy.deepcopy(candidate)
    fields = copy.deepcopy(row.get("fields") or {})
    if override is not None:
        for field_name, override_entry in (override.get("fields") or {}).items():
            replacement = copy.deepcopy(override_entry)
            if field_name in fields and isinstance(fields[field_name], dict):
                replacement["public_value"] = copy.deepcopy(fields[field_name].get("value"))
                replacement["public_provenance"] = copy.deepcopy(fields[field_name].get("provenance"))
            replacement["overridden"] = True
            fields[field_name] = replacement
    row["fields"] = fields
    row["schema_version"] = CANDIDATE_SCHEMA_VERSION
    row["pricing"] = pricing_summary(fields)
    row["accessibility"] = accessibility_for_candidate(row, entitlement)
    row["offerable"] = row.get("lifecycle") == "current"
    if override is not None:
        row["override"] = {
            "tenant_id": override.get("tenant_id"),
            "created_at": override.get("created_at"),
            "reason": override.get("reason"),
            "sequence": override.get("sequence"),
        }
    return row


def overlay_candidates(
    candidates: list[dict],
    entitlements_for_key,
    overrides: list[dict],
    tenant_id: str,
    snapshot_created_at: str | None,
) -> list[dict]:
    selected_overrides = latest_overrides_before(overrides, tenant_id, snapshot_created_at)
    rows = []
    for candidate in candidates:
        entitlement_ref = candidate.get("entitlement") or {}
        entitlement = entitlements_for_key(
            entitlement_ref.get("provider"),
            entitlement_ref.get("account")
            if entitlement_ref.get("account") is not None
            else entitlement_ref.get("billing_account"),
            entitlement_ref.get("seat"),
        )
        rows.append(candidate_response(candidate, entitlement, selected_overrides.get(candidate.get("candidate_key"))))
    return rows


def catalog_list_document(snapshot: dict | None, candidates: list[dict]) -> dict:
    return {
        "schema_version": LIST_SCHEMA_VERSION,
        "snapshot_id": snapshot.get("snapshot_id") if snapshot else None,
        "snapshot_created_at": snapshot.get("created_at") if snapshot else None,
        "candidate_count": len(candidates),
        "candidates": candidates,
    }


def _public_projection(candidate: dict) -> dict:
    ignored = {"snapshot_id"}
    return {key: value for key, value in candidate.items() if key not in ignored}


def diff_snapshots(
    from_candidates: list[dict], to_candidates: list[dict], from_snapshot: str, to_snapshot: str
) -> dict:
    before = {row["candidate_key"]: row for row in from_candidates}
    after = {row["candidate_key"]: row for row in to_candidates}
    added = [after[key] for key in sorted(after.keys() - before.keys())]
    removed = [before[key] for key in sorted(before.keys() - after.keys())]
    changed = []
    for key in sorted(before.keys() & after.keys()):
        before_public = _public_projection(before[key])
        after_public = _public_projection(after[key])
        if before_public == after_public:
            continue
        field_changes = {}
        for field_name in sorted(set((before[key].get("fields") or {})) | set((after[key].get("fields") or {}))):
            old = (before[key].get("fields") or {}).get(field_name)
            new = (after[key].get("fields") or {}).get(field_name)
            if old != new:
                field_changes[field_name] = {"before": old, "after": new}
        changed.append(
            {
                "candidate_key": key,
                "before": before[key],
                "after": after[key],
                "field_changes": field_changes,
            }
        )
    return {
        "schema_version": DIFF_SCHEMA_VERSION,
        "from_snapshot": from_snapshot,
        "to_snapshot": to_snapshot,
        "added": added,
        "removed": removed,
        "changed": changed,
        "summary": {"added": len(added), "removed": len(removed), "changed": len(changed)},
    }


def adapt_litellm_cost_map(cost_map: dict, *, source_url: str, fetched_at: str, effective_date: str) -> dict:
    """Adapt a pinned LiteLLM cost-map snapshot into the neutral import shape.

    LiteLLM prices are per token; the catalog stores USD per million tokens.
    Callers are responsible for using this adapter only with a license-permitted
    pinned snapshot. No network access occurs here.
    """
    candidates = []
    for model_name, spec in sorted(cost_map.items()):
        if not isinstance(spec, dict):
            continue
        provider = spec.get("litellm_provider") or spec.get("provider") or "unknown"
        fields = {}

        def prov():
            return {
                "kind": "declared",
                "source": "litellm-cost-map",
                "source_url": source_url,
                "fetched_at": fetched_at,
                "effective_date": effective_date,
            }

        for source_key, target in (
            ("max_input_tokens", "context_tokens"),
            ("max_output_tokens", "output_tokens"),
            ("supports_tool_choice", "tool_support"),
            ("supports_prompt_caching", "caching"),
        ):
            if spec.get(source_key) is not None:
                value = spec[source_key]
                if target == "caching":
                    value = {"supported": bool(value)}
                fields[target] = {"value": value, "provenance": prov()}
        if spec.get("mode"):
            fields["modalities"] = {"value": [spec["mode"]], "provenance": prov()}
        for source_key, target in (
            ("input_cost_per_token", "price_input_usd_per_mtok"),
            ("output_cost_per_token", "price_output_usd_per_mtok"),
            ("cache_read_input_token_cost", "price_cached_input_usd_per_mtok"),
        ):
            if spec.get(source_key) is not None:
                fields[target] = {"value": round(spec[source_key] * 1_000_000, 10), "provenance": prov()}
        candidates.append(
            {
                "provider": provider,
                "route": "api",
                "deployment": "litellm-cost-map",
                "model": {"id": model_name, "version": spec.get("model_version")},
                "harness": {"id": "litellm", "version": None},
                "entitlement": {"provider": provider, "account": None, "seat": None},
                "configuration": {},
                "lifecycle": "current",
                "fields": fields,
            }
        )
    return {
        "schema_version": IMPORT_SCHEMA_VERSION,
        "source": {
            "adapter": "litellm",
            "source_url": source_url,
            "license": "license-permitted-pinned-snapshot",
            "fetched_at": fetched_at,
        },
        "candidates": candidates,
    }


def adapt_provider_docs(document: dict) -> dict:
    """Validate the neutral provider-docs pinned fixture adapter shape.

    Provider documentation adapters are intentionally offline normalizers: the
    pinned fixture is already close to the neutral contract, and this function
    fills defaults before the same strict import validation runs.
    """
    normalized = copy.deepcopy(document)
    normalized["schema_version"] = IMPORT_SCHEMA_VERSION
    source = normalized.setdefault("source", {})
    source.setdefault("adapter", "provider-docs")
    return normalized
