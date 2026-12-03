from metewright.security import sanitize_observation
from metewright.store import IdempotencyConflictError
from metewright.validation import validate_observation


def ingest_validated(store, observation) -> dict:
    observation = sanitize_observation(observation)
    errors = validate_observation(observation)
    if errors:
        return {"accepted": False, "errors": errors}
    try:
        result = store.ingest(observation)
    except IdempotencyConflictError as exc:
        return {"accepted": False, "errors": [str(exc)]}
    return {"accepted": True, "duplicate": result["duplicate"], "sequence": result["sequence"]}
