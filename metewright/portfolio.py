"""Developer subscription portfolio registry contract.

The portfolio layer records *who owns which authorized entitlement* and how
that entitlement may be shared. It deliberately stores no provider credential
material: bearer auth protects the HTTP surface, while `X-Metewright-Tenant`
and `X-Metewright-Member` identify the caller principal supplied by the local
operator or a trusted proxy.
"""

from __future__ import annotations

import copy
import hashlib
import re
from typing import Any

from metewright.security import is_secret_key

DEFAULT_TENANT_ID = "default"
DEFAULT_MEMBER_ID = "default"
MEMBER_HEADER = "X-Metewright-Member"
TENANT_HEADER = "X-Metewright-Tenant"

ID_PATTERN = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:@+-]{0,127}$")
MEMBER_KINDS = {"member", "service_principal"}
MEMBER_STATUSES = {"active", "revoked"}
ENTITLEMENT_STATUSES = {"active", "revoked"}
OWNERSHIP_TYPES = {"personal", "assigned", "org_shared", "service"}
POLICY_MODES = {"private", "view_only_bands", "assignable", "shared_pool"}
POLICY_STATES = {"enabled", "revoked"}
COLLECTOR_STATUSES = {"active", "paused", "revoked"}


def valid_id(value: Any) -> bool:
    return isinstance(value, str) and bool(ID_PATTERN.fullmatch(value))


def stable_id(prefix: str, *parts: object) -> str:
    canonical = "\x1f".join("" if part is None else str(part) for part in parts)
    return f"{prefix}-{hashlib.sha256(canonical.encode('utf-8')).hexdigest()[:16]}"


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
    return [f"{found}: credential-like fields are forbidden in portfolio records"] if found else []


def _optional_object(document: dict, field: str, errors: list[str]) -> None:
    if field in document and document[field] is not None and not isinstance(document[field], dict):
        errors.append(f"{field} must be an object or null")


def _optional_list(document: dict, field: str, errors: list[str]) -> None:
    if field in document and document[field] is not None and not isinstance(document[field], list):
        errors.append(f"{field} must be an array or null")


def validate_member_request(document: Any) -> tuple[list[str], dict | None]:
    """Validate and normalize a PUT /v1/portfolio/members document."""
    if not isinstance(document, dict):
        return ["member request must be an object"], None
    errors = _reject_secrets(document)
    normalized = copy.deepcopy(document)
    tenant_id = normalized.get("tenant_id", DEFAULT_TENANT_ID)
    member_id = normalized.get("member_id")
    for field, value in (("tenant_id", tenant_id), ("member_id", member_id)):
        if not valid_id(value):
            errors.append(f"{field} is required and must be an opaque id (1-128 chars; no slash or whitespace)")
    normalized["tenant_id"] = tenant_id
    normalized["member_id"] = member_id
    kind = normalized.get("kind", "member")
    if kind not in MEMBER_KINDS:
        errors.append("kind must be member or service_principal")
    normalized["kind"] = kind
    status = normalized.get("status", "active")
    if status not in MEMBER_STATUSES:
        errors.append("status must be active or revoked")
    normalized["status"] = status
    display_name = normalized.get("display_name")
    if display_name is not None and not isinstance(display_name, str):
        errors.append("display_name must be a string or null")
    metadata = normalized.get("metadata")
    if metadata is not None and not isinstance(metadata, dict):
        errors.append("metadata must be an object or null")
    if errors:
        return errors, None
    normalized["schema_version"] = "metewright.portfolio-member.v1"
    return [], normalized


def _validate_policy(policy: Any, errors: list[str]) -> dict:
    if policy is None:
        policy = {}
    if not isinstance(policy, dict):
        errors.append("policy must be an object")
        return {}
    normalized = copy.deepcopy(policy)
    mode = normalized.get("mode", "private")
    if mode not in POLICY_MODES:
        errors.append("policy.mode must be private, view_only_bands, assignable, or shared_pool")
    state = normalized.get("state", "enabled")
    if state not in POLICY_STATES:
        errors.append("policy.state must be enabled or revoked")
    for field in ("human_only", "advisory_only"):
        if field in normalized and not isinstance(normalized[field], bool):
            errors.append(f"policy.{field} must be a boolean")
    normalized.setdefault("human_only", False)
    normalized.setdefault("advisory_only", False)
    percent = normalized.get("personal_reserved_percent", 0)
    if isinstance(percent, bool) or not isinstance(percent, (int, float)) or not 0 <= percent <= 100:
        errors.append("policy.personal_reserved_percent must be a number from 0 through 100")
    schedule = normalized.get("personal_reserved_schedule")
    if schedule is not None and not isinstance(schedule, (str, dict)):
        errors.append("policy.personal_reserved_schedule must be a string, object, or null")
    shared_with = normalized.get("shared_with_member_ids", [])
    if not isinstance(shared_with, list) or any(not valid_id(member) for member in shared_with):
        errors.append("policy.shared_with_member_ids must be an array of member ids")
    normalized["mode"] = mode
    normalized["state"] = state
    normalized["personal_reserved_percent"] = percent
    normalized["personal_reserved_schedule"] = schedule
    normalized["shared_with_member_ids"] = sorted(set(shared_with)) if isinstance(shared_with, list) else shared_with
    return normalized


def _validate_pools(document: dict, errors: list[str]) -> list[dict]:
    pools = document.get("pools")
    if pools is None:
        pools = [
            {
                "pool_id": stable_id(
                    "pool",
                    document.get("tenant_id"),
                    document.get("provider"),
                    document.get("account"),
                    document.get("seat"),
                    "account",
                ),
                "scope": "account",
                "windows": copy.deepcopy(document.get("windows") or []),
                "renewal": copy.deepcopy(document.get("renewal")),
                "declared_cost": copy.deepcopy(document.get("declared_cost")),
            }
        ]
    if not isinstance(pools, list) or not pools:
        errors.append("pools must be a non-empty array when supplied")
        return []
    normalized = []
    seen = set()
    for index, pool in enumerate(pools):
        path = f"pools[{index}]"
        if not isinstance(pool, dict):
            errors.append(f"{path} must be an object")
            continue
        item = copy.deepcopy(pool)
        scope = item.get("scope", "account")
        if not isinstance(scope, str) or not scope.strip():
            errors.append(f"{path}.scope must be a non-empty string")
            scope = "account"
        item["scope"] = scope
        pool_id = item.get("pool_id") or stable_id(
            "pool",
            document.get("tenant_id"),
            document.get("provider"),
            document.get("account"),
            document.get("seat"),
            scope,
        )
        if not valid_id(pool_id):
            errors.append(f"{path}.pool_id must be an opaque id (1-128 chars; no slash or whitespace)")
        item["pool_id"] = pool_id
        key = (pool_id, scope)
        if key in seen:
            errors.append(f"{path} duplicates pool_id/scope")
        seen.add(key)
        _optional_object(item, "renewal", errors)
        _optional_object(item, "declared_cost", errors)
        _optional_list(item, "windows", errors)
        item.setdefault("windows", [])
        normalized.append(item)
    return normalized


def _validate_collectors(document: dict, errors: list[str]) -> list[dict]:
    collectors = document.get("collectors", [])
    if collectors is None:
        collectors = []
    if not isinstance(collectors, list):
        errors.append("collectors must be an array")
        return []
    normalized = []
    for index, collector in enumerate(collectors):
        path = f"collectors[{index}]"
        if not isinstance(collector, dict):
            errors.append(f"{path} must be an object")
            continue
        item = copy.deepcopy(collector)
        registration_id = item.get("registration_id") or stable_id(
            "collector",
            document.get("tenant_id"),
            document.get("entitlement_id"),
            item.get("node"),
            item.get("harness"),
            item.get("probe"),
        )
        if not valid_id(registration_id):
            errors.append(f"{path}.registration_id must be an opaque id (1-128 chars; no slash or whitespace)")
        item["registration_id"] = registration_id
        for field in ("node", "harness", "probe"):
            if item.get(field) is not None and not isinstance(item[field], str):
                errors.append(f"{path}.{field} must be a string or null")
        status = item.get("status", "active")
        if status not in COLLECTOR_STATUSES:
            errors.append(f"{path}.status must be active, paused, or revoked")
        item["status"] = status
        item["owner_member_id"] = item.get("owner_member_id") or document.get("owner_member_id")
        normalized.append(item)
    return normalized


def validate_entitlement_request(document: Any) -> tuple[list[str], dict | None]:
    """Validate and normalize a PUT /v1/portfolio/entitlements document."""
    if not isinstance(document, dict):
        return ["entitlement request must be an object"], None
    errors = _reject_secrets(document)
    normalized = copy.deepcopy(document)
    tenant_id = normalized.get("tenant_id", DEFAULT_TENANT_ID)
    normalized["tenant_id"] = tenant_id
    entitlement_id = normalized.get("entitlement_id")
    owner_member_id = normalized.get("owner_member_id", DEFAULT_MEMBER_ID)
    normalized["owner_member_id"] = owner_member_id
    for field, value in (
        ("tenant_id", tenant_id),
        ("entitlement_id", entitlement_id),
        ("owner_member_id", owner_member_id),
    ):
        if not valid_id(value):
            errors.append(f"{field} is required and must be an opaque id (1-128 chars; no slash or whitespace)")
    for field in ("provider", "seat"):
        if not isinstance(normalized.get(field), str) or not normalized[field].strip():
            errors.append(f"{field} is required and must be a non-empty string")
    account = normalized.get("account")
    if account is not None and not isinstance(account, str):
        errors.append("account must be a string or null")
    ownership_type = normalized.get("ownership_type", "personal")
    if ownership_type not in OWNERSHIP_TYPES:
        errors.append("ownership_type must be personal, assigned, org_shared, or service")
    normalized["ownership_type"] = ownership_type
    status = normalized.get("status", "active")
    if status not in ENTITLEMENT_STATUSES:
        errors.append("status must be active or revoked")
    normalized["status"] = status
    for field in ("plan", "authorized_scope", "collection_source", "renewal", "declared_cost", "metadata"):
        _optional_object(normalized, field, errors)
    for field in ("permitted_execution_identities", "model_harness_mappings", "windows"):
        _optional_list(normalized, field, errors)
    normalized.setdefault("permitted_execution_identities", [])
    normalized.setdefault("model_harness_mappings", [])
    normalized.setdefault("windows", [])
    if normalized.get("collection_source") is None:
        normalized["collection_source"] = {"kind": "operator-declared"}
    if errors:
        return errors, None
    normalized["policy"] = _validate_policy(normalized.get("policy"), errors)
    normalized["pools"] = _validate_pools(normalized, errors)
    normalized["collectors"] = _validate_collectors(normalized, errors)
    if errors:
        return errors, None
    normalized["schema_version"] = "metewright.entitlement.v1"
    return [], normalized


def caller_principal(headers) -> tuple[str, str]:
    """Return (tenant_id, member_id) for a portfolio caller.

    These headers are a principal assertion from the local operator or trusted
    proxy. They are intentionally not credentials; bearer auth remains the
    transport authorization layer.
    """
    tenant = headers.get(TENANT_HEADER) or DEFAULT_TENANT_ID
    member = headers.get(MEMBER_HEADER) or DEFAULT_MEMBER_ID
    return tenant, member


def can_read_entitlement(entitlement: dict, tenant_id: str, member_id: str, members: list[dict]) -> bool:
    if entitlement.get("tenant_id") != tenant_id:
        return False
    if entitlement.get("owner_member_id") == member_id:
        return True
    if entitlement.get("status", "active") != "active":
        return False
    caller = next(
        (row for row in members if row.get("tenant_id") == tenant_id and row.get("member_id") == member_id), None
    )
    if caller is None or caller.get("status") != "active":
        return False
    policy = entitlement.get("policy") or {}
    if policy.get("state", "enabled") != "enabled" or policy.get("mode", "private") == "private":
        return False
    shared_with = set(policy.get("shared_with_member_ids") or [])
    return not shared_with or member_id in shared_with


def visible_entitlements(entitlements: list[dict], members: list[dict], tenant_id: str, member_id: str) -> list[dict]:
    return [row for row in entitlements if can_read_entitlement(row, tenant_id, member_id, members)]
