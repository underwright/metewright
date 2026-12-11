"""Mutable seat registry (gh-111).

``config.json`` stays the boot source of seats; the store-backed registry layers API writes on
top of it so the HTTP surface can register, update and decommission seats without touching a
file collectors read. Precedence, per canonical ``(provider, account, seat)`` triple:

* a registry row with ``status=active`` overlays the config seat (registry fields win, config
  fields not named by the registry document are kept) or adds a seat config does not list;
* a registry row with ``status=disabled`` removes the seat from every derived surface
  (status, forecast, pick, identity resolution) while its journal rows stay queryable;
* config seats with no registry row are used unchanged.

Registry rows survive restart because they live in the store, not in process memory.
"""

from metewright.config import _contains_secretish_key, _validate_alerts, _validate_capabilities

SEAT_STATUSES = {"active", "disabled"}
STRING_FIELDS = ("model_family", "node", "harness", "plan")
ALLOWED_FIELDS = {"provider", "account", "seat", "capabilities", "metadata", "alerts", *STRING_FIELDS}
MAX_NOTE_CHARS = 4000


def identity_key(seat: dict) -> tuple:
    return (seat["provider"], seat.get("account"), seat["seat"])


def validate_seat_document(document) -> list[str]:
    """Return a list of validation errors for a PUT/POST /v1/seats body (empty means valid)."""
    if not isinstance(document, dict):
        return ["body must be a JSON object"]
    errors = []
    unknown = sorted(set(document) - ALLOWED_FIELDS)
    if unknown:
        errors.append(f"unsupported fields: {', '.join(unknown)} (probe/auth config stays in config.json)")
    for field in ("provider", "seat"):
        value = document.get(field)
        if not isinstance(value, str) or not value.strip():
            errors.append(f"{field} must be a non-empty string")
        elif "/" in value:
            errors.append(f"{field} must not contain '/'")
    account = document.get("account")
    if account is not None and (not isinstance(account, str) or not account.strip()):
        errors.append("account must be a non-empty string or null")
    for field in STRING_FIELDS:
        if field in document and (not isinstance(document[field], str) or not document[field]):
            errors.append(f"{field} must be a non-empty string")
    if "capabilities" in document:
        try:
            _validate_capabilities(document["capabilities"], "capabilities")
        except ValueError as exc:
            errors.append(str(exc))
    if "metadata" in document and not isinstance(document["metadata"], dict):
        errors.append("metadata must be an object")
    if "alerts" in document:
        try:
            _validate_alerts(document["alerts"], "alerts")
        except ValueError as exc:
            errors.append(str(exc))
    secret_error = _contains_secretish_key(document, "seat")
    if secret_error:
        errors.append(secret_error)
    return errors


def _registry(store) -> list[dict]:
    registry = getattr(store, "seat_registry", None)
    return registry() if registry else []


def disabled_identity_keys(store) -> set[tuple]:
    return {
        (record["provider"], record["account"], record["seat"])
        for record in _registry(store)
        if record["status"] == "disabled"
    }


def effective_seats(config: dict, store) -> list[dict]:
    """Config seats overlaid with the store registry (see module docstring for precedence)."""
    records = {(r["provider"], r["account"], r["seat"]): r for r in _registry(store)}
    seats = []
    seen = set()
    for seat in config.get("seats", []):
        key = identity_key(seat)
        seen.add(key)
        record = records.get(key)
        if record is None:
            seats.append(seat)
        elif record["status"] == "active":
            seats.append({**seat, **record["document"], "registry": "store"})
    for key, record in records.items():
        if key not in seen and record["status"] == "active":
            seats.append({**record["document"], "registry": "store"})
    return seats


def effective_config(config: dict, store) -> dict:
    """Shallow copy of ``config`` whose ``seats`` reflect the store registry."""
    if not _registry(store):
        return config
    return {**config, "seats": effective_seats(config, store)}


def _apply_capability_matrix(config: dict, document: dict) -> dict:
    inherited = config.get("capability_matrix", {}).get(document["provider"], {}).get(document.get("model_family"), {})
    if inherited:
        return {**document, "capabilities": {**inherited, **document.get("capabilities", {})}}
    return document


def upsert_seat(store, config: dict, document: dict) -> dict:
    """Register or update a seat; a re-PUT of a disabled seat re-activates it."""
    normalized = dict(document)
    normalized["provider"] = normalized["provider"].strip()
    normalized["seat"] = normalized["seat"].strip()
    normalized["account"] = normalized["account"].strip() if normalized.get("account") else None
    normalized = _apply_capability_matrix(config, normalized)
    record = store.put_seat_record(
        normalized["provider"], normalized["account"], normalized["seat"], "active", normalized
    )
    return record


def known_seat(store, config: dict, provider: str, account: str | None, seat: str) -> bool:
    key = (provider, account, seat)
    if store.get_seat_record(provider, account, seat) is not None:
        return True
    if any(identity_key(item) == key for item in config.get("seats", [])):
        return True
    return key in store.identity_keys()


def disable_seat(store, config: dict, provider: str, account: str | None, seat: str) -> dict:
    """Soft delete: mark the seat disabled; journal history is untouched."""
    existing = store.get_seat_record(provider, account, seat)
    if existing is not None:
        document = existing["document"]
    else:
        configured = next(
            (item for item in config.get("seats", []) if identity_key(item) == (provider, account, seat)), None
        )
        document = (
            {k: v for k, v in configured.items() if k in ALLOWED_FIELDS}
            if configured
            else {"provider": provider, "account": account, "seat": seat}
        )
    return store.put_seat_record(provider, account, seat, "disabled", document)


def hard_delete_seat(store, provider: str, account: str | None, seat: str) -> tuple[bool, str | None]:
    """Remove the registry row only when the journal holds no observations for the seat."""
    observed = store.seat_observations().get((provider, account, seat))
    if observed and observed["observation_count"]:
        return False, "seat_has_observations"
    if not store.delete_seat_record(provider, account, seat):
        return False, "seat_not_registered"
    return True, None


def validate_annotation(document) -> list[str]:
    if not isinstance(document, dict):
        return ["body must be a JSON object"]
    errors = []
    unknown = sorted(set(document) - {"observation_id", "note", "author"})
    if unknown:
        errors.append(f"unsupported fields: {', '.join(unknown)}")
    if not isinstance(document.get("observation_id"), str) or not document.get("observation_id"):
        errors.append("observation_id must be a non-empty string")
    note = document.get("note")
    if not isinstance(note, str) or not note.strip():
        errors.append("note must be a non-empty string")
    elif len(note) > MAX_NOTE_CHARS:
        errors.append(f"note must be at most {MAX_NOTE_CHARS} characters")
    author = document.get("author")
    if author is not None and (not isinstance(author, str) or not author):
        errors.append("author must be a non-empty string or null")
    return errors


def registry_document(store, config: dict) -> dict:
    from metewright.store import utc_now

    return {
        "schema_version": "metewright.seat_registry.v1",
        "generated_at": utc_now(),
        "precedence": "store registry overlays config.json seats; disabled rows hide a seat from derived surfaces",
        "seats": _registry(store),
    }
