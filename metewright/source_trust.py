"""Source-trust support matrix helpers (gh-206).

The authoritative matrix is the `source_trust` object on each entry in
`metewright/agents.json`. This module validates that data and exposes small
helpers used by CLI/API surfaces and evidence derivation. It deliberately has
no module-level dependency on `registry` so registry can enforce matrix shape
while loading the manifest.
"""

from datetime import date

DECISION_CLASSES = {"strict-capable", "advisory-only", "display-only"}
REQUIRED_TRUST_FIELDS = {
    "decision_class",
    "scopes",
    "method",
    "unit_reset_semantics",
    "authorized_configurations",
    "known_limitations",
    "fixture_refs",
    "verified_at",
    "freshness",
    "reconciliation",
    "authorization",
    "stability",
}
ADAPTER_FAILURE_CLASSES = {"misconfigured", "provider_error", "aborted_or_timeout", "unknown"}


def _nonempty_string_list(value) -> bool:
    return isinstance(value, list) and bool(value) and all(isinstance(item, str) and item for item in value)


def validate_source_trust_entry(agent: dict) -> list[str]:
    """Structural/policy errors for one manifest agent's source-trust entry."""
    probe = agent.get("probe", "<unknown>")
    trust = agent.get("source_trust")
    if not isinstance(trust, dict):
        return [f"{probe}: missing source_trust matrix entry"]
    errors = []
    missing = REQUIRED_TRUST_FIELDS - set(trust)
    if missing:
        errors.append(f"{probe}: source_trust missing field(s) {sorted(missing)}")
        return errors
    if trust["decision_class"] not in DECISION_CLASSES:
        errors.append(f"{probe}: unsupported decision_class {trust['decision_class']!r}")
    if not _nonempty_string_list(trust["scopes"]):
        errors.append(f"{probe}: source_trust.scopes must be a non-empty string list")
    for key in ("method", "unit_reset_semantics", "reconciliation", "verified_at"):
        if not isinstance(trust.get(key), str) or not trust[key]:
            errors.append(f"{probe}: source_trust.{key} must be a non-empty string")
    for key in ("authorized_configurations", "known_limitations", "fixture_refs"):
        if not _nonempty_string_list(trust[key]):
            errors.append(f"{probe}: source_trust.{key} must be a non-empty string list")
    try:
        date.fromisoformat(str(trust.get("verified_at")))
    except ValueError:
        errors.append(f"{probe}: source_trust.verified_at must be an ISO date")
    freshness = trust.get("freshness")
    if not isinstance(freshness, dict):
        errors.append(f"{probe}: source_trust.freshness must be an object")
    else:
        stale = freshness.get("evidence_stale_seconds")
        if isinstance(stale, bool) or not isinstance(stale, int) or stale < 1:
            errors.append(f"{probe}: freshness.evidence_stale_seconds must be a positive integer")
        if not isinstance(freshness.get("failed_collection"), str) or not freshness["failed_collection"]:
            errors.append(f"{probe}: freshness.failed_collection must be documented")
        scope_stale = freshness.get("scope_stale_seconds")
        if not isinstance(scope_stale, dict) or set(scope_stale) != set(trust.get("scopes") or []):
            errors.append(f"{probe}: freshness.scope_stale_seconds must cover every declared scope")
        elif any(isinstance(value, bool) or not isinstance(value, int) or value < 1 for value in scope_stale.values()):
            errors.append(f"{probe}: freshness.scope_stale_seconds values must be positive integers")
    for key, labels in {"authorization": ("basis", "note"), "stability": ("risk", "fallback")}.items():
        value = trust.get(key)
        if not isinstance(value, dict):
            errors.append(f"{probe}: source_trust.{key} must be an object")
            continue
        for label in labels:
            if not isinstance(value.get(label), str) or not value[label]:
                errors.append(f"{probe}: source_trust.{key}.{label} must be documented")
    if probe == "copilot-internal-user-probe":
        note = (trust.get("authorization") or {}).get("note")
        if not isinstance(note, str) or "authorization" not in note.lower():
            errors.append(f"{probe}: Copilot source_trust.authorization.note must document the authorization review")
    return errors


def trust_for_probe(probe: str, agents: list[dict] | None = None) -> dict | None:
    """Matrix entry for a registered probe, or None when unregistered/matrix-less."""
    if agents is None:
        from metewright.registry import AGENTS

        agents = AGENTS
    for agent in agents:
        if agent.get("probe") == probe:
            return agent.get("source_trust")
    return None


def support_summary(probe: str) -> dict:
    """Compact source-trust label safe for CLI/API/status surfaces."""
    trust = trust_for_probe(probe)
    if trust is None:
        return {
            "decision_class": "unregistered",
            "strict_eligible": False,
            "verified_at": None,
            "reason": "probe is absent from the source-trust matrix",
        }
    return {
        "decision_class": trust["decision_class"],
        "strict_eligible": trust["decision_class"] == "strict-capable",
        "verified_at": trust["verified_at"],
        "scopes": list(trust["scopes"]),
        "limitations": list(trust["known_limitations"]),
    }


def signal_trust_label(observation: dict) -> dict:
    """Compact label for a snapshot signal without mislabeling non-probe evidence."""
    provenance = observation.get("provenance") or {}
    if provenance.get("kind") not in {"probe", "functional"}:
        return {"decision_class": "non-probe", "strict_eligible": False, "verified_at": None}
    return support_summary(provenance.get("source") or "")


def strict_evidence_assessment(observation: dict | None) -> dict:
    """Whether one selected observation may drive a strict capacity decision.

    Only evidence emitted by a matrix-covered strict-capable probe is eligible.
    Manual, inferred, foreign, and unregistered sources are deliberately refused:
    absence of a matrix entry is never interpreted as strict authority.
    """
    if observation is None:
        return {"strict_eligible": False, "decision_class": "none", "reason": "no selected evidence"}
    provenance = observation.get("provenance") or {}
    source = provenance.get("source")
    kind = provenance.get("kind")
    if kind not in {"probe", "functional"} or not source:
        return {
            "strict_eligible": False,
            "decision_class": "non-probe",
            "reason": f"provenance kind {kind or 'unknown'} is outside the probe source-trust matrix",
        }
    trust = trust_for_probe(source)
    if trust is None:
        return {
            "strict_eligible": False,
            "decision_class": "unregistered",
            "reason": f"source {source} has no source-trust matrix entry",
        }
    decision_class = trust["decision_class"]
    return {
        "strict_eligible": decision_class == "strict-capable",
        "decision_class": decision_class,
        "verified_at": trust["verified_at"],
        "reason": "matrix strict-capable evidence"
        if decision_class == "strict-capable"
        else f"matrix class {decision_class}",
    }
