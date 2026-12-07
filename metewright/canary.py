"""Functional canaries (gh-70): the only proof a seat works is a real call.

A canary runs the harness's cheapest real headless call ("reply OK") and
validates the RESPONSE PAYLOAD — never the exit code (pplx returns error JSON
on stdout at exit 0). Results journal as seat_state with provenance
"functional"; failures are classified failure_observations.
"""

import json
import logging
import re
import subprocess

from metewright.security import redact_text

log = logging.getLogger(__name__)

CANARY_PROMPT = "Reply with the single word OK."
CANARY_TIMEOUT_SECONDS = 60

# Seats whose canary calls cost real money per request — require explicit
# `canary: true` in the probe's config options.
BILLING_PROBES = {"perplexity-usage-probe"}

_AUTH_CODES = re.compile(r"AUTH|UNAUTHOR|401|FORBIDDEN|403|CREDENTIAL|TOKEN", re.IGNORECASE)
_QUOTA_CODES = re.compile(r"RATE|QUOTA|429|THROTTL|LIMIT_EXCEED|INSUFFICIENT", re.IGNORECASE)
_BILLING_CODES = re.compile(r"BILLING|PAYMENT|SUBSCRIPTION|PLAN|INVOICE", re.IGNORECASE)


def classify_canary_output(stdout: str, stderr: str, returncode: int) -> tuple[str | None, str]:
    """Classify canary output -> (failure_class or None when healthy, detail).

    Checks JSON error envelopes on stdout FIRST (pplx et al. emit error JSON
    at exit 0), then keyword fallbacks, then the exit code.
    """
    for line in stdout.splitlines():
        line = line.strip()
        if not line.startswith("{"):
            continue
        try:
            obj = json.loads(line)
        except json.JSONDecodeError:
            continue
        error = obj.get("error") if isinstance(obj, dict) else None
        if isinstance(error, dict):
            code = str(error.get("code") or error.get("type") or "")
            message = str(error.get("message") or "")
            detail = f"{code}: {message}".strip(": ")[:300]
            if _AUTH_CODES.search(code):
                return "auth_expired", detail
            if _QUOTA_CODES.search(code):
                return "exhausted", detail
            if _BILLING_CODES.search(code):
                return "billing", detail
            return "provider_error", detail or "provider returned an error envelope"
        if isinstance(obj, dict) and obj.get("status") == "error":
            return "provider_error", str(obj.get("message") or "provider error")[:300]

    combined = f"{stdout}\n{stderr}".strip()
    lowered = combined.lower()
    if re.search(r"not logged in|not authenticated|unauthorized|invalid api key|authentication", lowered):
        return "auth_expired", redact_text(combined)[:300]
    if re.search(r"rate.?limit|429|quota exceeded|insufficient_quota|too many requests", lowered):
        return "exhausted", redact_text(combined)[:300]
    if re.search(r"billing|payment required|subscription (expired|inactive|cancelled)", lowered):
        return "billing", redact_text(combined)[:300]
    if returncode != 0:
        return "provider_error", redact_text(combined)[:300] or f"exit {returncode}"
    if not stdout.strip():
        return "provider_error", "canary produced no output"
    return None, "canary response received"


def run_canary_call(argv: list[str], timeout: float) -> tuple[str | None, str, int]:
    """Run the canary; returns (failure_class, detail, elapsed_ms)."""
    import time

    started = time.monotonic()
    try:
        result = subprocess.run(
            argv,
            text=True,
            capture_output=True,
            timeout=min(timeout, CANARY_TIMEOUT_SECONDS),
            env=None,
            check=False,
        )
    except subprocess.TimeoutExpired:
        return "aborted_or_timeout", f"canary timed out after {timeout}s", int((time.monotonic() - started) * 1000)
    except OSError as exc:
        return "misconfigured", f"cannot run canary: {exc}", int((time.monotonic() - started) * 1000)
    elapsed = int((time.monotonic() - started) * 1000)
    failure_class, detail = classify_canary_output(result.stdout, result.stderr, result.returncode)
    return failure_class, detail, elapsed
