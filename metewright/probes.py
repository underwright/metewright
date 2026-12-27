import base64
import hashlib
import json
import logging
import os
import queue
import re
import shutil
import socket
import subprocess
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path

from metewright.canary import CANARY_PROMPT, CANARY_TIMEOUT_SECONDS, run_canary_call
from metewright.derive import FAILURE_STATES
from metewright.registry import PROBE_CLASSES
from metewright.reset_times import extract_reset_at
from metewright.security import redact_text
from metewright.source_trust import support_summary

log = logging.getLogger(__name__)

CLAUDE_USAGE_URL = "https://api.anthropic.com/api/oauth/usage"


def utc_now() -> str:
    return datetime.now(UTC).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def iso_after(seconds: int) -> str:
    return (datetime.now(UTC) + timedelta(seconds=seconds)).isoformat(timespec="milliseconds").replace("+00:00", "Z")


@dataclass
class ProbeResult:
    observations: list[dict]
    status: str
    error_class: str | None
    detail: str
    duration_ms: int


class Probe:
    name = "base"
    version = "0.1.0"
    cost_class = "non-generative"
    canary_args: tuple[str, ...] | None = None  # "{prompt}" marks the prompt position; appended if absent
    canary_billing = False  # per-request billing: requires explicit `canary: true` opt-in
    canary_unsupported_reason = "no documented headless prompt mode"

    def discover(self, options: dict) -> dict:
        return {"available": True, "detail": "no discovery requirements"}

    def collect(self, options: dict) -> ProbeResult:
        raise NotImplementedError

    def canary_binary(self, options: dict) -> str | None:
        explicit = options.get("probe_bin")
        if explicit:
            path = Path(explicit).expanduser()
            return str(path) if path.is_file() and os.access(path, os.X_OK) else None
        return None

    def canary(self, options: dict) -> ProbeResult:
        started = time.monotonic()
        if self.canary_args is None:
            return ProbeResult([], "error", "misconfigured", self.canary_unsupported_reason, elapsed_ms(started))
        binary = self.canary_binary(options)
        if not binary:
            obs = failure_observation(
                options, self.name, "misconfigured", "canary binary not found", provenance="functional"
            )
            return ProbeResult([obs], "error", "misconfigured", "canary binary not found", elapsed_ms(started))
        argv = [binary] + [CANARY_PROMPT if a == "{prompt}" else a for a in self.canary_args]
        if "{prompt}" not in self.canary_args:
            argv.append(CANARY_PROMPT)
        log.info("%s functional canary: %s", self.name, binary)
        failure_class, detail, _call_ms = run_canary_call(
            argv, _float_option(options, "timeout", CANARY_TIMEOUT_SECONDS)
        )
        if failure_class is None:
            obs = base_observation(
                options,
                {
                    "type": "seat_state",
                    "unit": None,
                    "window": None,
                    "facts": {"state": "available", "reset_at": None, "reason": f"functional canary: {detail}"},
                },
                "functional",
                self.name,
            )
            return ProbeResult([obs], "ok", None, "functional-canary", elapsed_ms(started))
        seat = base_observation(
            options,
            {
                "type": "seat_state",
                "unit": None,
                "window": None,
                "facts": {
                    "state": FAILURE_STATES.get(failure_class, "unknown"),
                    "reset_at": None,
                    "reason": redact_text(str(detail))[:300],
                },
            },
            "functional",
            self.name,
        )
        failure = failure_observation(options, self.name, failure_class, detail, provenance="functional")
        return ProbeResult([failure, seat], "error", failure_class, detail, elapsed_ms(started))


def _float_option(options: dict, key: str, default: float) -> float:
    """Option read tolerant of missing/None/garbage values."""
    value = options.get(key)
    if value is None:
        return default
    try:
        return float(value)
    except (TypeError, ValueError):
        return default


def _identity_account(options: dict) -> str | None:
    account = options.get("account")
    return account if isinstance(account, str) and account else None


def base_observation(options: dict, signal: dict, provenance_kind: str, source: str) -> dict:
    observed_at = options.get("observed_at") or utc_now()
    capture_nonce = options.get("capture_nonce") or uuid.uuid4().hex
    account = _identity_account(options)
    key_material = json.dumps(
        {
            "source": source,
            "provider": options.get("provider") or "unknown",
            "account": account,
            "seat": options.get("seat") or "unknown",
            "observed_at": observed_at,
            "capture_nonce": capture_nonce,
            "signal": signal,
        },
        sort_keys=True,
    )
    key_hash = hashlib.sha256(key_material.encode("utf-8")).hexdigest()[:24]
    return {
        "schema_version": "metewright.observation.v1",
        "observation_id": f"obs-{uuid.uuid4()}",
        "idempotency_key": f"{source}/{key_hash}",
        "identity": {
            "provider": options.get("provider") or "unknown",
            "account": account,
            "seat": options.get("seat") or "unknown",
            "observer": {"node": options.get("node"), "harness": options.get("harness")},
        },
        "provenance": {"kind": provenance_kind, "source": source},
        "observed_at": observed_at,
        "stale_after": options.get("stale_after") or iso_after(int(_float_option(options, "stale_seconds", 900))),
        "signal": signal,
    }


def failure_observation(
    options: dict,
    source: str,
    failure_class: str,
    detail: str,
    *,
    reset_at: str | None = None,
    extra_facts: dict | None = None,
    provenance: str = "probe",
) -> dict:
    extracted_reset = extract_reset_at(detail)
    log.warning("%s failure class=%s: %s", source, failure_class, detail[:200])
    facts = {"class": failure_class, "reset_at": None, "redacted_excerpt": detail[:300]}
    if extracted_reset is not None:
        facts["reset_at"] = extracted_reset["reset_at"]
        facts["reset_at_extraction"] = {
            "confidence": extracted_reset["confidence"],
            "provenance": extracted_reset["provenance"],
        }
    if reset_at is not None:
        facts["reset_at"] = reset_at
    if extra_facts:
        facts.update(extra_facts)
    return base_observation(
        options,
        {
            "type": "failure_observation",
            "unit": None,
            "window": None,
            "facts": facts,
        },
        provenance,
        source,
    )


# --- rate-limit capacity class (gh-153) -------------------------------------
# Providers expose RPM/TPM ceilings in response headers. Three header
# families are recognised; every value is numeric/time metadata, never a
# credential, so nothing here needs redaction beyond dropping unknown headers.
#   GitHub-style:    x-ratelimit-{limit,remaining,used,reset}         (requests)
#   OpenAI-style:    x-ratelimit-{limit,remaining,reset}-{requests,tokens}
#   Anthropic-style: anthropic-ratelimit-{requests,tokens}-{limit,remaining,reset}
# `retry-after` on a 429 with no explicit remaining count is recorded as an
# at-ceiling `requests` reading (remaining=0) resetting after the delay.
_RATE_DURATION_PART = re.compile(r"(\d+(?:\.\d+)?)(ms|h|m|s)")


def _rate_reset_at(value, observed: datetime) -> str | None:
    if value is None:
        return None
    text = str(value).strip()
    if not text:
        return None
    try:
        number = float(text)
    except ValueError:
        number = None
    if number is not None:
        if number >= 1_000_000_000_000:  # epoch milliseconds
            moment = datetime.fromtimestamp(number / 1000, UTC)
        elif number >= 1_000_000_000:  # epoch seconds
            moment = datetime.fromtimestamp(number, UTC)
        else:  # relative seconds
            moment = observed + timedelta(seconds=number)
        return moment.isoformat(timespec="seconds").replace("+00:00", "Z")
    parts = _RATE_DURATION_PART.findall(text)
    if parts and "".join(n + u for n, u in parts) == text:
        scale = {"ms": 0.001, "s": 1, "m": 60, "h": 3600}
        seconds = sum(float(n) * scale[u] for n, u in parts)
        return (observed + timedelta(seconds=seconds)).isoformat(timespec="seconds").replace("+00:00", "Z")
    try:
        parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        return None
    return parsed.astimezone(UTC).isoformat(timespec="seconds").replace("+00:00", "Z")


def _rate_number(value):
    if value is None:
        return None
    try:
        number = float(str(value).strip())
    except ValueError:
        return None
    return int(number) if number.is_integer() else number


def parse_rate_limit_headers(headers, *, observed_at: str | None = None, rate_limited: bool = False) -> list[dict]:
    """Normalise provider rate-limit headers into `rate_limit` fact dicts.

    Returns ``[{"unit", "limit", "remaining", "used", "reset_at", "retry_after_seconds"}]``,
    one per unit (requests/tokens) found. Missing values stay None — never guessed.
    """
    if not headers:
        return []
    lowered = {str(k).lower(): v for k, v in dict(headers.items() if hasattr(headers, "items") else headers).items()}
    observed = datetime.fromisoformat((observed_at or utc_now()).replace("Z", "+00:00")).astimezone(UTC)
    readings = {}

    def put(unit, field, raw):
        if raw is None:
            return
        entry = readings.setdefault(unit, {})
        entry[field] = _rate_reset_at(raw, observed) if field == "reset_at" else _rate_number(raw)

    for unit in ("requests", "tokens"):
        for field in ("limit", "remaining", "reset"):
            target = "reset_at" if field == "reset" else field
            put(unit, target, lowered.get(f"x-ratelimit-{field}-{unit}"))
            put(unit, target, lowered.get(f"anthropic-ratelimit-{unit}-{field}"))
    if not readings and any(f"x-ratelimit-{f}" in lowered for f in ("limit", "remaining")):
        put("requests", "limit", lowered.get("x-ratelimit-limit"))
        put("requests", "remaining", lowered.get("x-ratelimit-remaining"))
        put("requests", "used", lowered.get("x-ratelimit-used"))
        put("requests", "reset_at", lowered.get("x-ratelimit-reset"))
    retry_after = _rate_number(lowered.get("retry-after"))
    if rate_limited and retry_after is not None:
        entry = readings.setdefault("requests", {})
        entry.setdefault("remaining", 0)
        if entry.get("reset_at") is None:
            entry["reset_at"] = _rate_reset_at(retry_after, observed)
        entry["retry_after_seconds"] = retry_after
    result = []
    for unit, entry in sorted(readings.items()):
        if entry.get("remaining") is None and entry.get("used") is None:
            continue
        result.append(
            {
                "unit": unit,
                "limit": entry.get("limit"),
                "remaining": entry.get("remaining"),
                "used": entry.get("used"),
                "reset_at": entry.get("reset_at"),
                "retry_after_seconds": entry.get("retry_after_seconds"),
            }
        )
    return result


def rate_limit_observations(
    options: dict,
    source: str,
    headers,
    *,
    rate_limited: bool = False,
    provenance: str = "probe",
    window_duration: str | None = None,
) -> list[dict]:
    """`rate_limit` observations from provider response headers (empty when none exposed)."""
    observed_at = options.get("observed_at") or utc_now()
    observations = []
    for reading in parse_rate_limit_headers(headers, observed_at=observed_at, rate_limited=rate_limited):
        facts = {key: reading[key] for key in ("limit", "remaining", "used", "reset_at")}
        if reading["retry_after_seconds"] is not None:
            facts["retry_after_seconds"] = reading["retry_after_seconds"]
        observations.append(
            base_observation(
                {**options, "observed_at": observed_at},
                {
                    "type": "rate_limit",
                    "unit": reading["unit"],
                    "window": {"kind": "rolling", "duration": window_duration},
                    "facts": facts,
                },
                provenance,
                source,
            )
        )
    return observations


class FixtureProbe(Probe):
    name = "fixture"
    canary_unsupported_reason = "fixture replays recorded observations; nothing to call"
    version = "0.1.0"

    def discover(self, options: dict) -> dict:
        path = options.get("fixture_file")
        return {"available": bool(path and Path(path).is_file()), "detail": f"fixture_file={path}"}

    def collect(self, options: dict) -> ProbeResult:
        started = time.monotonic()
        try:
            payload = json.loads(Path(options["fixture_file"]).read_text(encoding="utf-8"))
            observations = payload if isinstance(payload, list) else [payload]
            return ProbeResult(observations, "ok", None, "fixture replay", elapsed_ms(started))
        except (OSError, json.JSONDecodeError) as exc:
            return ProbeResult([], "error", "misconfigured", f"cannot load fixture: {exc}", elapsed_ms(started))


class ClaudeCodeUsageProbe(Probe):
    name = "claude-code-usage-probe"
    canary_args = ("-p",)

    def canary_binary(self, options: dict) -> str | None:
        explicit = options.get("claude_bin") or options.get("probe_bin")
        if explicit:
            path = Path(explicit).expanduser()
            if path.is_file() and os.access(path, os.X_OK):
                return str(path)
        return shutil.which("claude")

    version = "0.1.0"

    def discover(self, options: dict) -> dict:
        if options.get("claude_recorded_response"):
            available = Path(options["claude_recorded_response"]).is_file()
            return {"available": available, "detail": "recorded response fixture"}
        config_dir = Path(options.get("claude_config_dir") or "~/.claude").expanduser()
        return {"available": (config_dir / ".credentials.json").is_file(), "detail": f"config_dir={config_dir}"}

    def collect(self, options: dict) -> ProbeResult:
        started = time.monotonic()
        try:
            if options.get("claude_recorded_response"):
                payload = json.loads(Path(options["claude_recorded_response"]).read_text(encoding="utf-8"))
                method = "recorded-response"
            else:
                payload = self._fetch_live(options)
                method = "oauth-usage-endpoint"
            observations = self._map_payload(payload, options)
            return ProbeResult(observations, "ok", None, method, elapsed_ms(started))
        except AuthError as exc:
            return ProbeResult(
                [failure_observation(options, self.name, "auth_expired", str(exc))],
                "error",
                "auth_expired",
                str(exc),
                elapsed_ms(started),
            )
        except (OSError, ValueError, urllib.error.URLError) as exc:
            failure_class = "aborted_or_timeout" if is_timeout(exc) else "provider_error"
            return ProbeResult(
                [failure_observation(options, self.name, failure_class, str(exc))],
                "error",
                failure_class,
                str(exc),
                elapsed_ms(started),
            )

    def _fetch_live(self, options: dict) -> dict:
        config_dir = Path(options.get("claude_config_dir") or "~/.claude").expanduser()
        credentials_path = config_dir / ".credentials.json"
        try:
            credentials = json.loads(credentials_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            raise AuthError("Claude credentials are unavailable or unreadable; authenticate with Claude Code") from exc
        oauth = credentials.get("claudeAiOauth", {})
        token = oauth.get("accessToken")
        expires_at = oauth.get("expiresAt")
        if not token:
            raise AuthError("Claude OAuth access token is absent; authenticate with Claude Code")
        if expires_at and float(expires_at) / 1000 <= time.time():
            raise AuthError("Claude OAuth access token is expired; refresh through Claude Code")
        usage_url = options.get("claude_usage_url") or CLAUDE_USAGE_URL
        if usage_url != CLAUDE_USAGE_URL:
            host = urllib.parse.urlsplit(usage_url).hostname
            if host not in {"127.0.0.1", "localhost", "::1"}:
                raise ValueError("Claude usage URL override is restricted to loopback test servers")
        request = urllib.request.Request(
            usage_url,
            headers={
                "Authorization": f"Bearer {token}",
                "anthropic-beta": "oauth-2025-04-20",
                "Accept": "application/json",
            },
        )
        with urllib.request.urlopen(request, timeout=_float_option(options, "timeout", 10)) as response:
            return json.loads(response.read().decode("utf-8"))

    # Window duration lookup for known limit kinds; unknown kinds carry
    # duration=None rather than dropping the window.
    _CLAUDE_DURATIONS = {
        "session": "PT5H",
        "five_hour": "PT5H",
        "weekly_all": "P7D",
        "seven_day": "P7D",
        "weekly_scoped": "P7D",
        "seven_day_opus": "P7D",
        "seven_day_sonnet": "P7D",
        "seven_day_oauth_apps": "P7D",
        "seven_day_cowork": "P7D",
        "seven_day_omelette": "P7D",
        "promo_credits": "P30D",
        "daily": "P1D",
    }

    @staticmethod
    def _claude_percent(item: dict):
        # precise fields exist alongside rounded ones — keep the precise value.
        for key in ("percent_precise", "utilization_precise", "percent", "utilization"):
            value = item.get(key)
            if isinstance(value, (int, float)) and not isinstance(value, bool):
                return float(value)
        return None

    def _map_payload(self, payload: dict, options: dict) -> list[dict]:
        windows = []
        for item in payload.get("limits", []) if isinstance(payload.get("limits"), list) else []:
            if not isinstance(item, dict):
                continue
            kind = item.get("kind")
            percent = self._claude_percent(item)
            reset_at = _clean_reset_at(item.get("resets_at") or item.get("reset_at"))
            duration = self._CLAUDE_DURATIONS.get(kind)
            if kind and isinstance(percent, (int, float)):
                scope = item.get("scope") or {}
                model = scope.get("model") or {}
                windows.append(
                    (
                        kind,
                        percent,
                        reset_at,
                        duration,
                        model.get("display_name") or scope.get("surface"),
                        {
                            "group": item.get("group"),
                            "severity": item.get("severity"),
                            "is_active": item.get("is_active"),
                        },
                    )
                )
        # Top-level window objects: five_hour/seven_day plus any per-model or
        # promo windows the API adds (seven_day_opus, tangelo, ...) — take
        # everything shaped like {utilization|percent, resets_at} — spend-style
        # blocks are account_details facts, not quota windows.
        for key, item in payload.items():
            if not isinstance(item, dict) or key in {"spend", "extra_usage"}:
                continue
            percent = self._claude_percent(item)
            reset_at = _clean_reset_at(item.get("resets_at") or item.get("reset_at"))
            if not isinstance(percent, (int, float)):
                continue
            # canonicalize: top-level five_hour/seven_day are the same windows
            # limits[] reports as session/weekly_all.
            kind = {"five_hour": "session", "seven_day": "weekly_all"}.get(key, key)
            extra = {
                "limit_dollars": item.get("limit_dollars"),
                "used_dollars": item.get("used_dollars"),
                "remaining_dollars": item.get("remaining_dollars"),
                "locked_reason": item.get("locked_reason"),
            }
            windows.append((kind, percent, reset_at, self._CLAUDE_DURATIONS.get(key), None, extra))
        deduped = []
        seen = set()
        for window in windows:
            key = (window[0], window[2], window[4])
            if key not in seen:
                seen.add(key)
                deduped.append(window)
        if not deduped:
            raise ValueError("Claude usage response did not contain recognized quota windows")
        observations = []
        batch_options = dict(options)
        batch_options["observed_at"] = utc_now()
        for kind, percent, reset_at, duration, model, extra in deduped:
            facts = {
                "used": float(percent),
                "limit": 100.0,
                "remaining": round(100.0 - float(percent), 3),
                "reset_at": reset_at,
                "limit_kind": kind,
            }
            if model:
                facts["model"] = model
            facts.update({k: v for k, v in (extra or {}).items() if v is not None})
            observations.append(
                base_observation(
                    batch_options,
                    {
                        "type": "quota_usage",
                        "unit": "percent",
                        "window": {"kind": "rolling", "duration": duration},
                        "facts": facts,
                    },
                    "probe",
                    self.name,
                )
            )
        # Non-window account detail: spend credits, extra_usage overage plan,
        # promo fields, dashboard flags — whatever the API reports.
        details = {}
        for block_key in ("spend", "extra_usage"):
            block = payload.get(block_key)
            if isinstance(block, dict):
                details[block_key] = {k: v for k, v in block.items() if v is not None}
        for key in ("member_dashboard_available", "pace", "indicator", "message_limit", "usage_scopes"):
            if payload.get(key) is not None:
                details[key] = payload.get(key)
        if details:
            observations.append(
                base_observation(
                    batch_options,
                    {
                        "type": "account_details",
                        "unit": None,
                        "window": None,
                        "facts": details,
                    },
                    "probe",
                    self.name,
                )
            )
        # gh-126: consumers (underwright seat_states) key capacity on explicit
        # seat_state signals — quota_usage alone is invisible to dispatch.
        # A spent window only binds when active; inactive scoped windows are
        # informational (e.g. weekly_opus while sonnet remains usable).
        spent = any(
            isinstance((facts := (obs.get("signal") or {}).get("facts") or {}).get("remaining"), (int, float))
            and not isinstance(facts["remaining"], bool)
            and facts["remaining"] <= 0
            and facts.get("is_active") is not False
            for obs in observations
            if (obs.get("signal") or {}).get("type") == "quota_usage"
        )
        state, reason = _derived_seat_state(spent, "Claude")
        observations.append(
            _seat_state_obs(batch_options, self.name, state, reason, {"reset_at": _binding_reset(observations)})
        )
        return observations


MUSE_MINIMUM_USAGE_VERSION = (1, 4, 13)


def parse_semver(value: str) -> tuple[int, int, int] | None:
    match = re.search(r"(\d+)\.(\d+)\.(\d+)", value)
    if not match:
        return None
    return tuple(int(part) for part in match.groups())


def iso_from_epoch_ms(value) -> str | None:
    if not isinstance(value, (int, float)) or value <= 0:
        return None
    return datetime.fromtimestamp(value / 1000, UTC).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def _parse_short_reset(text: str) -> str | None:
    # "January 6, 08:00" — no year, no zone: resolve as the next UTC occurrence.
    for fmt in ("%B %d, %H:%M", "%b %d, %H:%M"):
        try:
            parsed = datetime.strptime(text.strip(), fmt)
        except ValueError:
            continue
        now = datetime.now(UTC)
        candidate = parsed.replace(year=now.year, tzinfo=UTC)
        if candidate <= now:
            candidate = candidate.replace(year=now.year + 1)
        return candidate.isoformat(timespec="seconds").replace("+00:00", "Z")
    return None


def find_muse_binary(options: dict) -> str | None:
    explicit = options.get("muse_bin")
    if explicit:
        path = Path(explicit).expanduser()
        return str(path) if path.is_file() and os.access(path, os.X_OK) else None
    found = shutil.which("muse")
    if found:
        return found
    for candidate in [Path("~/.local/bin/muse").expanduser(), Path("/usr/local/bin/muse")]:
        if candidate.is_file() and os.access(candidate, os.X_OK):
            return str(candidate)
    return None


def muse_environment() -> dict:
    env = os.environ.copy()
    env.update({"MUSE_NO_AUTO_UPDATE": "1", "MUSE_LOGIN": "0", "MUSE_LAUNCHER_INSTALL": "0"})
    return env


def muse_usage_supported(binary: str, timeout: float) -> tuple[bool, str]:
    binary_path = Path(binary)
    version_paths = [binary_path.parent / ".muse-version", binary_path.resolve().parent / ".muse-version"]
    for version_path in dict.fromkeys(version_paths):
        if not version_path.is_file():
            continue
        try:
            version = parse_semver(version_path.read_text(encoding="utf-8", errors="replace"))
        except OSError:
            version = None
        if version is not None:
            if version >= MUSE_MINIMUM_USAGE_VERSION:
                return True, f"muse {'.'.join(str(part) for part in version)} supports usage --json"
            return False, f"muse {'.'.join(str(part) for part in version)} predates safe usage --json support"
    try:
        result = subprocess.run(
            [binary, "--help"],
            text=True,
            capture_output=True,
            timeout=min(float(timeout), 2.0),
            env=muse_environment(),
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        return False, f"cannot inspect muse help safely: {exc}"
    help_text = f"{result.stdout}\n{result.stderr}"
    if result.returncode == 0 and re.search(r"(?m)^\s+usage(?:\s|$)", help_text):
        return True, "muse help lists usage"
    return False, "muse help does not advertise usage; refusing to risk treating it as a prompt"


class MuseUsageProbe(Probe):
    name = "muse-usage-probe"
    version = "0.1.0"
    canary_args = ("exec",)

    def canary_binary(self, options: dict) -> str | None:
        explicit = options.get("muse_bin") or options.get("probe_bin")
        if explicit:
            path = Path(explicit).expanduser()
            if path.is_file() and os.access(path, os.X_OK):
                return str(path)
        return find_muse_binary(options)

    def discover(self, options: dict) -> dict:
        if options.get("muse_recorded_response"):
            available = Path(options["muse_recorded_response"]).is_file()
            return {"available": available, "detail": "recorded response fixture"}
        binary = find_muse_binary(options)
        if not binary:
            return {"available": False, "detail": "muse CLI not found"}
        supported, detail = muse_usage_supported(binary, _float_option(options, "timeout", 10))
        return {"available": supported, "detail": detail}

    def collect(self, options: dict) -> ProbeResult:
        started = time.monotonic()
        try:
            if options.get("muse_recorded_response"):
                payload = json.loads(Path(options["muse_recorded_response"]).read_text(encoding="utf-8"))
                method = "recorded-response"
            else:
                payload = self._fetch_live(options)
                method = "muse-usage-json"
            observations = self._map_payload(payload, options)
            return ProbeResult(observations, "ok", None, method, elapsed_ms(started))
        except MuseConfigurationError as exc:
            return ProbeResult(
                [failure_observation(options, self.name, "misconfigured", str(exc))],
                "error",
                "misconfigured",
                str(exc),
                elapsed_ms(started),
            )
        except MuseAuthError as exc:
            return ProbeResult(
                [failure_observation(options, self.name, "auth_expired", str(exc))],
                "error",
                "auth_expired",
                str(exc),
                elapsed_ms(started),
            )
        except subprocess.TimeoutExpired as exc:
            return ProbeResult(
                [failure_observation(options, self.name, "aborted_or_timeout", str(exc))],
                "error",
                "aborted_or_timeout",
                str(exc),
                elapsed_ms(started),
            )
        except (OSError, ValueError, json.JSONDecodeError) as exc:
            return ProbeResult(
                [failure_observation(options, self.name, "provider_error", str(exc))],
                "error",
                "provider_error",
                str(exc),
                elapsed_ms(started),
            )

    def _fetch_live(self, options: dict) -> dict:
        binary = find_muse_binary(options)
        if not binary:
            raise MuseConfigurationError("Muse CLI not found; install Muse Code 1.4.13 or newer")
        supported, detail = muse_usage_supported(binary, _float_option(options, "timeout", 10))
        if not supported:
            raise MuseConfigurationError(detail)
        result = subprocess.run(
            [binary, "usage", "--json"],
            text=True,
            capture_output=True,
            timeout=_float_option(options, "timeout", 10),
            env=muse_environment(),
            check=False,
        )
        combined = f"{result.stdout}\n{result.stderr}".strip()
        if result.returncode != 0:
            if re.search(r"not logged in|login required|unauthorized|authentication", combined, re.IGNORECASE):
                raise MuseAuthError("Muse CLI is not logged in")
            raise ValueError(f"muse usage --json failed with exit {result.returncode}")
        try:
            return json.loads(result.stdout)
        except json.JSONDecodeError as exc:
            raise ValueError("muse usage returned invalid JSON") from exc

    def _map_payload(self, payload: dict, options: dict) -> list[dict]:
        if not isinstance(payload, dict) or payload.get("schemaVersion") != 1:
            raise ValueError("unsupported muse usage schemaVersion")
        allowance = payload.get("allowance")
        batch_options = dict(options)
        if isinstance(allowance, dict):
            as_of_ms = allowance.get("asOfMs")
            as_of = iso_from_epoch_ms(as_of_ms)
            if as_of:
                batch_options["observed_at"] = as_of
                batch_options["stale_after"] = iso_from_epoch_ms(
                    as_of_ms + int(_float_option(options, "stale_seconds", 900)) * 1000
                )
        if allowance is None:
            reason = payload.get("reason") or "unknown"
            detail = f"Muse allowance unavailable: {reason}"
            if reason in {"api_key", "no_allowance", "no_subscription", "server_sent_no_usage"}:
                return [
                    base_observation(
                        batch_options,
                        {
                            "type": "seat_state",
                            "unit": None,
                            "window": None,
                            "facts": {"state": "unknown", "reset_at": None, "reason": detail[:300]},
                        },
                        "probe",
                        self.name,
                    )
                ]
            raise ValueError(detail)
        if not isinstance(allowance, dict):
            raise ValueError("muse usage allowance is not an object")
        tier = allowance.get("tier") if isinstance(allowance.get("tier"), str) else None
        source = allowance.get("source") if isinstance(allowance.get("source"), str) else None
        windows = []
        for field, limit_kind, duration in [("window", "five_hour", "PT5H"), ("weekly", "weekly", "P7D")]:
            item = allowance.get(field)
            if not isinstance(item, dict):
                continue
            percent = item.get("usedPercent")
            if not isinstance(percent, (int, float)):
                continue
            windows.append((field, limit_kind, duration, float(percent), iso_from_epoch_ms(item.get("resetsAtMs"))))
        if not windows:
            raise ValueError("muse usage response did not contain recognized quota windows")
        observations = []
        for field, limit_kind, duration, percent, reset_at in windows:
            facts = {
                "used": percent,
                "limit": 100.0,
                "remaining": round(100.0 - float(percent), 3),
                "reset_at": reset_at,
                "limit_kind": limit_kind,
                "subscription_tier": tier,
                "source": source,
            }
            observations.append(
                base_observation(
                    batch_options,
                    {
                        "type": "quota_usage",
                        "unit": "percent",
                        "window": {"kind": "rolling" if field == "window" else "weekly", "duration": duration},
                        "facts": facts,
                    },
                    "probe",
                    self.name,
                )
            )
        return observations


class MuseConfigurationError(ValueError):
    pass


class MuseAuthError(ValueError):
    pass


class CodexConfigurationError(ValueError):
    pass


class CodexAuthError(ValueError):
    pass


class CodexUnsupportedError(ValueError):
    pass


class _JsonRpcError(ValueError):
    def __init__(self, error):
        self.code = error.get("code") if isinstance(error, dict) else None
        self.message = error.get("message") if isinstance(error, dict) else str(error)
        super().__init__(self.message)


class _JsonRpcSession:
    """Minimal line-delimited JSON-RPC client for a stdio app-server child."""

    def __init__(self, process: subprocess.Popen, timeout: float):
        self.process = process
        self.timeout = max(0.1, float(timeout))
        self._messages: queue.Queue = queue.Queue()
        self._reader = threading.Thread(target=self._read_messages, name="metewright-codex-app-server", daemon=True)
        self._reader.start()

    def _read_messages(self):
        try:
            for line in self.process.stdout:
                line = line.strip()
                if not line:
                    continue
                try:
                    self._messages.put(json.loads(line))
                except json.JSONDecodeError:
                    continue
        finally:
            self._messages.put(None)

    def _write(self, message: dict):
        self.process.stdin.write(json.dumps(message) + "\n")
        self.process.stdin.flush()

    def notify(self, method: str, params=None):
        self._write({"jsonrpc": "2.0", "method": method, "params": params})

    def request(self, method: str, params, request_id: int):
        self._write({"jsonrpc": "2.0", "id": request_id, "method": method, "params": params})
        deadline = time.monotonic() + self.timeout
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise subprocess.TimeoutExpired(method, self.timeout)
            try:
                message = self._messages.get(timeout=remaining)
            except queue.Empty as exc:
                raise subprocess.TimeoutExpired(method, self.timeout) from exc
            if message is None:
                raise ValueError(f"codex app-server exited before answering {method}")
            if message.get("id") != request_id or ("result" not in message and "error" not in message):
                continue
            if "error" in message:
                raise _JsonRpcError(message["error"])
            return message.get("result")


def iso_from_epoch_seconds(value) -> str | None:
    if not isinstance(value, (int, float)) or isinstance(value, bool) or value <= 0:
        return None
    return datetime.fromtimestamp(value, UTC).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def codex_window_shape(minutes) -> tuple[str, str | None, str]:
    if not isinstance(minutes, (int, float)) or isinstance(minutes, bool) or minutes <= 0:
        return "unknown", None, "unknown"
    minutes = int(minutes)
    if minutes == 300:
        return "rolling", "PT5H", "five_hour"
    if minutes == 10080:
        return "weekly", "P7D", "weekly"
    if minutes % 1440 == 0:
        return "rolling", f"P{minutes // 1440}D", f"window_{minutes}m"
    if minutes % 60 == 0:
        return "rolling", f"PT{minutes // 60}H", f"window_{minutes}m"
    return "rolling", f"PT{minutes}M", f"window_{minutes}m"


def find_codex_binary(options: dict) -> str | None:
    explicit = options.get("codex_bin")
    if explicit:
        path = Path(explicit).expanduser()
        return str(path) if path.is_file() and os.access(path, os.X_OK) else None
    found = shutil.which("codex")
    if found:
        return found
    for candidate in [Path("~/.local/bin/codex").expanduser(), Path("/usr/local/bin/codex")]:
        if candidate.is_file() and os.access(candidate, os.X_OK):
            return str(candidate)
    return None


def codex_environment(options: dict) -> dict:
    env = os.environ.copy()
    if options.get("codex_home"):
        env["CODEX_HOME"] = str(Path(options["codex_home"]).expanduser())
    env["CODEX_INTERNAL_APP_SERVER_REMOTE_CONTROL_DISABLED"] = "1"
    return env


class CodexAppServerProbe(Probe):
    name = "codex-appserver-probe"
    canary_args = ("exec",)

    def canary_binary(self, options: dict) -> str | None:
        return find_codex_binary(options)

    version = "0.1.0"

    def discover(self, options: dict) -> dict:
        if options.get("codex_recorded_response"):
            available = Path(options["codex_recorded_response"]).is_file()
            return {"available": available, "detail": "recorded response fixture"}
        binary = find_codex_binary(options)
        if not binary:
            return {"available": False, "detail": "codex CLI not found"}
        try:
            result = subprocess.run(
                [binary, "app-server", "--help"],
                text=True,
                capture_output=True,
                timeout=min(_float_option(options, "timeout", 10), 3.0),
                env=codex_environment(options),
                check=False,
            )
        except (OSError, subprocess.TimeoutExpired) as exc:
            return {"available": False, "detail": f"cannot inspect codex app-server: {type(exc).__name__}"}
        available = result.returncode == 0
        detail = "codex app-server available" if available else "codex app-server unavailable; upgrade Codex CLI"
        return {"available": available, "detail": detail}

    def collect(self, options: dict) -> ProbeResult:
        started = time.monotonic()
        try:
            if options.get("codex_recorded_response"):
                payload = self._load_recorded(options)
                method = "recorded-response"
            else:
                payload = self._read_live(options)
                method = "app-server-json-rpc"
            observations = self._map_payload(payload, options)
            return ProbeResult(observations, "ok", None, method, elapsed_ms(started))
        except CodexConfigurationError as exc:
            return ProbeResult(
                [failure_observation(options, self.name, "misconfigured", str(exc))],
                "error",
                "misconfigured",
                str(exc),
                elapsed_ms(started),
            )
        except CodexAuthError as exc:
            return ProbeResult(
                [failure_observation(options, self.name, "auth_expired", str(exc))],
                "error",
                "auth_expired",
                str(exc),
                elapsed_ms(started),
            )
        except CodexUnsupportedError as exc:
            return ProbeResult(
                [failure_observation(options, self.name, "misconfigured", str(exc))],
                "error",
                "misconfigured",
                str(exc),
                elapsed_ms(started),
            )
        except subprocess.TimeoutExpired as exc:
            return ProbeResult(
                [failure_observation(options, self.name, "aborted_or_timeout", str(exc))],
                "error",
                "aborted_or_timeout",
                str(exc),
                elapsed_ms(started),
            )
        except (OSError, ValueError, json.JSONDecodeError) as exc:
            return ProbeResult(
                [failure_observation(options, self.name, "provider_error", redact_text(str(exc)))],
                "error",
                "provider_error",
                redact_text(str(exc)),
                elapsed_ms(started),
            )

    def _load_recorded(self, options: dict) -> dict:
        try:
            payload = json.loads(Path(options["codex_recorded_response"]).read_text(encoding="utf-8"))
        except OSError as exc:
            raise CodexConfigurationError(f"cannot load codex recorded response: {exc}") from exc
        if isinstance(payload, dict) and "jsonrpc" in payload and "result" in payload:
            return payload["result"]
        return payload

    def _read_live(self, options: dict) -> dict:
        binary = find_codex_binary(options)
        if not binary:
            raise CodexConfigurationError("Codex CLI not found; install Codex CLI with app-server support")
        timeout = _float_option(options, "timeout", 10)
        process = subprocess.Popen(
            [binary, "app-server", "--listen", "stdio://"],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            text=True,
            bufsize=1,
            env=codex_environment(options),
        )
        try:
            session = _JsonRpcSession(process, timeout)
            session.request(
                "initialize",
                {
                    "clientInfo": {"name": "metewright", "version": self.version},
                    "capabilities": {"experimentalApi": False},
                },
                1,
            )
            session.notify("initialized", {})
            return session.request(
                "account/rateLimits/read",
                {"excludeResetCreditDetails": False},
                2,
            )
        except _JsonRpcError as exc:
            raise self._classify_rpc_error(exc) from exc
        finally:
            self._stop(process)

    @staticmethod
    def _stop(process: subprocess.Popen):
        if process.poll() is not None:
            return
        process.terminate()
        try:
            process.wait(timeout=2)
        except subprocess.TimeoutExpired:
            process.kill()
            try:
                process.wait(timeout=2)
            except subprocess.TimeoutExpired:
                pass

    @staticmethod
    def _classify_rpc_error(exc: _JsonRpcError) -> Exception:
        message = redact_text(str(exc.message or "")).strip()
        lowered = message.lower()
        if exc.code == -32601 or "method not found" in lowered:
            return CodexUnsupportedError("codex app-server does not support account/rateLimits/read; upgrade Codex CLI")
        if re.search(r"login|log in|logged|auth|unauthorized|not signed in|expired|401", lowered):
            return CodexAuthError("Codex CLI is not logged in or its session is expired")
        return ValueError(f"codex app-server rate-limit read failed: {message[:200]}")

    def _map_payload(self, payload: dict, options: dict) -> list[dict]:
        if not isinstance(payload, dict):
            raise ValueError("codex rate-limit response is not an object")
        snapshots = self._snapshots(payload)
        blocked = self._blocked_failure(payload, snapshots, options)
        if blocked is not None:
            return [blocked]
        observations = []
        multi_bucket = len(snapshots) > 1
        for limit_id, snapshot in snapshots:
            for slot in ("primary", "secondary"):
                window = snapshot.get(slot)
                if not isinstance(window, dict):
                    continue
                used = window.get("usedPercent")
                if not isinstance(used, (int, float)) or isinstance(used, bool):
                    continue
                minutes = window.get("windowDurationMins")
                kind, duration, base_kind = codex_window_shape(minutes)
                limit_kind = f"{limit_id}:{base_kind}" if multi_bucket else base_kind
                facts = {
                    "used": float(used),
                    "limit": 100.0,
                    "remaining": round(100.0 - float(used), 3),
                    "reset_at": iso_from_epoch_seconds(window.get("resetsAt")),
                    "limit_kind": limit_kind,
                    "window_duration_mins": int(minutes)
                    if isinstance(minutes, (int, float)) and not isinstance(minutes, bool)
                    else None,
                    "limit_id": limit_id,
                    "plan_type": snapshot.get("planType"),
                    "limit_name": snapshot.get("limitName"),
                    "normal_model_slug": snapshot.get("normalModelSlug"),
                }
                observations.append(
                    base_observation(
                        options,
                        {
                            "type": "quota_usage",
                            "unit": "percent",
                            "window": {"kind": kind, "duration": duration},
                            "facts": facts,
                        },
                        "probe",
                        self.name,
                    )
                )
        if not observations:
            observations.append(
                base_observation(
                    options,
                    {
                        "type": "seat_state",
                        "unit": None,
                        "window": None,
                        "facts": {
                            "state": "unknown",
                            "reset_at": None,
                            "reason": "codex app-server returned no rate-limit windows",
                        },
                    },
                    "probe",
                    self.name,
                )
            )
        details = self._account_details(payload, snapshots)
        if details:
            observations.append(
                base_observation(
                    options,
                    {
                        "type": "account_details",
                        "unit": None,
                        "window": None,
                        "facts": details,
                    },
                    "probe",
                    self.name,
                )
            )
        return observations

    @staticmethod
    def _account_details(payload: dict, snapshots: list[tuple[str, dict]]) -> dict:
        # Deliberately excludes credit balances and account identifiers — the
        # validator asserts neither is persisted. Flags and reset-credit
        # availability are quota metadata, safe to journal.
        details = {}
        for limit_id, snapshot in snapshots:
            credits = snapshot.get("credits")
            if isinstance(credits, dict) and credits.get("hasCredits") is not None:
                details[f"credits.{limit_id}"] = {
                    "has_credits": credits.get("hasCredits"),
                    "unlimited": credits.get("unlimited"),
                }
            if snapshot.get("planType"):
                details.setdefault("plan_type", snapshot.get("planType"))
        reset_credits = payload.get("rateLimitResetCredits")
        if isinstance(reset_credits, dict):
            granted = []
            for credit in reset_credits.get("credits") or []:
                if isinstance(credit, dict):
                    granted.append(
                        {
                            "reset_type": credit.get("resetType"),
                            "status": credit.get("status"),
                            "title": credit.get("title"),
                            "granted_at": iso_from_epoch_seconds(credit.get("grantedAt")),
                            "expires_at": iso_from_epoch_seconds(credit.get("expiresAt")),
                        }
                    )
            details["rate_limit_reset_credits"] = {
                "available_count": reset_credits.get("availableCount"),
                "credits": granted,
            }
        if payload.get("ordinaryUsageAllowed") is not None:
            details["ordinary_usage_allowed"] = payload.get("ordinaryUsageAllowed")
        if payload.get("rateLimitUpsell") is not None:
            details["rate_limit_upsell"] = payload.get("rateLimitUpsell")
        return details

    @staticmethod
    def _snapshots(payload: dict) -> list[tuple[str, dict]]:
        snapshots = []
        by_id = payload.get("rateLimitsByLimitId")
        if isinstance(by_id, dict) and by_id:
            for limit_id, snapshot in sorted(by_id.items()):
                if isinstance(snapshot, dict):
                    snapshots.append((str(snapshot.get("limitId") or limit_id), snapshot))
            if snapshots:
                return snapshots
        snapshot = payload.get("rateLimits")
        if not isinstance(snapshot, dict):
            raise ValueError("codex rate-limit response did not contain rateLimits")
        return [(str(snapshot.get("limitId") or "codex"), snapshot)]

    def _blocked_failure(self, payload: dict, snapshots: list[tuple[str, dict]], options: dict) -> dict | None:
        reasons = []
        if payload.get("ordinaryUsageAllowed") is False:
            reasons.append("ordinary usage is not allowed")
        for limit_id, snapshot in snapshots:
            reached = snapshot.get("rateLimitReachedType")
            if isinstance(reached, str) and reached:
                reasons.append(f"{limit_id}: {reached}")
            if snapshot.get("spendControlReached") is True:
                reasons.append(f"{limit_id}: spend control reached")
        if not reasons:
            return None
        lowered = " ".join(reasons).lower()
        if "credits_depleted" in lowered or "spend control" in lowered:
            failure_class = "billing_or_credits"
        else:
            failure_class = "quota_exhausted"
        reset_at = None
        for _limit_id, snapshot in snapshots:
            for slot in ("primary", "secondary"):
                window = snapshot.get(slot)
                if isinstance(window, dict):
                    reset_at = reset_at or iso_from_epoch_seconds(window.get("resetsAt"))
        detail = "codex app-server reports unusable capacity: " + "; ".join(reasons)
        return failure_observation(
            options,
            self.name,
            failure_class,
            redact_text(detail),
            reset_at=reset_at,
            extra_facts={"reasons": reasons},
        )


COPILOT_USER_URL = "https://api.github.com/copilot_internal/user"
COPILOT_TOKEN_ENV_VARS = ("COPILOT_GITHUB_TOKEN", "GH_TOKEN", "GITHUB_TOKEN")


class CopilotConfigurationError(ValueError):
    pass


class CopilotAuthError(ValueError):
    pass


class CopilotRateLimitedError(ValueError):
    pass


def copilot_user_url(options: dict) -> str:
    override = options.get("copilot_user_url")
    if not override:
        return COPILOT_USER_URL
    host = urllib.parse.urlsplit(override).hostname
    if host not in {"127.0.0.1", "localhost", "::1"}:
        raise CopilotConfigurationError("Copilot user URL override is restricted to loopback test servers")
    return override


def find_copilot_token(options: dict) -> tuple[str | None, str | None]:
    explicit_env = options.get("copilot_token_env")
    if explicit_env:
        token = os.environ.get(explicit_env)
        return (token, f"env:{explicit_env}") if token else (None, None)
    for name in COPILOT_TOKEN_ENV_VARS:
        token = os.environ.get(name)
        if token:
            return token, f"env:{name}"
    gh = shutil.which("gh")
    if not gh:
        return None, None
    try:
        result = subprocess.run(
            [gh, "auth", "token"],
            text=True,
            capture_output=True,
            timeout=min(_float_option(options, "timeout", 10), 3.0),
            env=os.environ.copy(),
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        return None, None
    token = result.stdout.strip()
    if result.returncode == 0 and token:
        return token, "gh auth token"
    return None, None


def copilot_reset_at(payload: dict, snapshot: dict | None = None) -> str | None:
    if isinstance(snapshot, dict):
        snapshot_reset = iso_from_epoch_seconds(snapshot.get("quota_reset_at"))
        if snapshot_reset:
            return snapshot_reset
    value = payload.get("quota_reset_date_utc") or payload.get("quota_reset_date")
    if not isinstance(value, str) or not value:
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        if len(value) != 10:
            return None
        parsed = parsed.replace(tzinfo=UTC)
    return parsed.astimezone(UTC).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def _copilot_quota_bearing(snapshot: dict) -> bool:
    entitlement = snapshot.get("entitlement")
    if isinstance(entitlement, (int, float)) and not isinstance(entitlement, bool) and entitlement > 0:
        return True
    remaining = snapshot.get("quota_remaining", snapshot.get("remaining"))
    return isinstance(remaining, (int, float)) and not isinstance(remaining, bool)


def copilot_percent_used(snapshot: dict) -> float | None:
    percent_remaining = snapshot.get("percent_remaining")
    if isinstance(percent_remaining, (int, float)) and not isinstance(percent_remaining, bool):
        return max(0.0, min(100.0, 100.0 - float(percent_remaining)))
    remaining = snapshot.get("quota_remaining", snapshot.get("remaining"))
    entitlement = snapshot.get("entitlement")
    if (
        isinstance(remaining, (int, float))
        and not isinstance(remaining, bool)
        and isinstance(entitlement, (int, float))
        and not isinstance(entitlement, bool)
        and entitlement > 0
    ):
        return max(0.0, min(100.0, 100.0 * (entitlement - remaining) / entitlement))
    return None


class CopilotInternalUserProbe(Probe):
    name = "copilot-internal-user-probe"
    canary_args = ("-p",)

    def canary_binary(self, options: dict) -> str | None:
        explicit = options.get("copilot_bin") or options.get("probe_bin")
        if explicit:
            path = Path(explicit).expanduser()
            if path.is_file() and os.access(path, os.X_OK):
                return str(path)
        return shutil.which("copilot")

    version = "0.1.0"

    def discover(self, options: dict) -> dict:
        if options.get("copilot_recorded_response"):
            available = Path(options["copilot_recorded_response"]).is_file()
            return {"available": available, "detail": "recorded response fixture"}
        token, source = find_copilot_token(options)
        if token:
            return {"available": True, "detail": f"token source: {source}"}
        explicit_env = options.get("copilot_token_env")
        if explicit_env:
            return {"available": False, "detail": f"{explicit_env} is not set"}
        return {"available": False, "detail": "no GitHub token found for Copilot"}

    def collect(self, options: dict) -> ProbeResult:
        started = time.monotonic()
        try:
            if options.get("copilot_recorded_response"):
                payload = json.loads(Path(options["copilot_recorded_response"]).read_text(encoding="utf-8"))
                method = "recorded-response"
            else:
                payload = self._fetch_live(options)
                method = "copilot-internal-user-endpoint"
            observations = self._map_payload(payload, options)
            return ProbeResult(observations, "ok", None, method, elapsed_ms(started))
        except CopilotConfigurationError as exc:
            return ProbeResult(
                [failure_observation(options, self.name, "misconfigured", str(exc))],
                "error",
                "misconfigured",
                str(exc),
                elapsed_ms(started),
            )
        except CopilotAuthError as exc:
            return ProbeResult(
                [failure_observation(options, self.name, "auth_expired", str(exc))],
                "error",
                "auth_expired",
                str(exc),
                elapsed_ms(started),
            )
        except CopilotRateLimitedError as exc:
            return ProbeResult(
                [failure_observation(options, self.name, "rate_limited", str(exc))]
                + rate_limit_observations(options, self.name, getattr(exc, "headers", None), rate_limited=True),
                "error",
                "rate_limited",
                str(exc),
                elapsed_ms(started),
            )
        except (OSError, ValueError, urllib.error.URLError) as exc:
            failure_class = "aborted_or_timeout" if is_timeout(exc) else "provider_error"
            detail = redact_text(str(exc))
            return ProbeResult(
                [failure_observation(options, self.name, failure_class, detail)],
                "error",
                failure_class,
                detail,
                elapsed_ms(started),
            )

    def _fetch_live(self, options: dict) -> dict:
        token, source = find_copilot_token(options)
        if not token:
            raise CopilotAuthError(
                "no GitHub token found; set COPILOT_GITHUB_TOKEN, GH_TOKEN, or GITHUB_TOKEN, or run gh auth login"
            )
        request = urllib.request.Request(
            copilot_user_url(options),
            headers={
                "Authorization": f"token {token}",
                "Accept": "application/vnd.github+json",
                "X-GitHub-Api-Version": "2022-11-28",
                "User-Agent": f"metewright/{self.version}",
            },
        )
        try:
            with urllib.request.urlopen(request, timeout=_float_option(options, "timeout", 10)) as response:
                body = response.read().decode("utf-8")
        except urllib.error.HTTPError as exc:
            if exc.code in {401, 403}:
                raise CopilotAuthError(f"GitHub rejected the Copilot token (HTTP {exc.code}) from {source}") from exc
            if exc.code == 429:
                error = CopilotRateLimitedError("GitHub rate-limited the Copilot user request")
                error.headers = exc.headers
                raise error from exc
            raise ValueError(f"Copilot user request failed with HTTP {exc.code}") from exc
        try:
            return json.loads(body)
        except json.JSONDecodeError as exc:
            raise ValueError("Copilot user endpoint returned invalid JSON") from exc

    def _map_payload(self, payload: dict, options: dict) -> list[dict]:
        if not isinstance(payload, dict):
            raise ValueError("Copilot user response is not an object")
        snapshots = payload.get("quota_snapshots")
        if not isinstance(snapshots, dict) or not snapshots:
            raise ValueError("Copilot user response did not contain quota_snapshots")
        reset_at = copilot_reset_at(payload)
        plan_type = payload.get("copilot_plan") if isinstance(payload.get("copilot_plan"), str) else None
        sku = payload.get("access_type_sku") if isinstance(payload.get("access_type_sku"), str) else None
        observations = []
        unlimited_kinds = []
        for name in sorted(snapshots):
            snapshot = snapshots[name]
            if not isinstance(snapshot, dict):
                continue
            if snapshot.get("unlimited") is True:
                if snapshot.get("has_quota") is False:
                    continue
                unlimited_kinds.append(name)
                continue
            if snapshot.get("has_quota") is False and not _copilot_quota_bearing(snapshot):
                continue
            used = copilot_percent_used(snapshot)
            if used is None:
                continue
            facts = {
                "used": used,
                "limit": 100.0,
                "reset_at": copilot_reset_at(payload, snapshot) or reset_at,
                "limit_kind": name,
                "plan_type": plan_type,
                "access_type_sku": sku,
                "quota_remaining": snapshot.get("quota_remaining", snapshot.get("remaining"))
                if isinstance(snapshot.get("quota_remaining", snapshot.get("remaining")), (int, float))
                and not isinstance(snapshot.get("quota_remaining", snapshot.get("remaining")), bool)
                else None,
                "entitlement": snapshot.get("entitlement")
                if isinstance(snapshot.get("entitlement"), (int, float))
                and not isinstance(snapshot.get("entitlement"), bool)
                else None,
                "overage_count": snapshot.get("overage_count")
                if isinstance(snapshot.get("overage_count"), (int, float))
                and not isinstance(snapshot.get("overage_count"), bool)
                else None,
                "overage_permitted": snapshot.get("overage_permitted")
                if isinstance(snapshot.get("overage_permitted"), bool)
                else None,
            }
            observations.append(
                base_observation(
                    options,
                    {
                        "type": "quota_usage",
                        "unit": "percent",
                        "window": {"kind": "monthly", "duration": "P1M"},
                        "facts": facts,
                    },
                    "probe",
                    self.name,
                )
            )
        if observations:
            return observations
        if unlimited_kinds:
            return [
                base_observation(
                    options,
                    {
                        "type": "seat_state",
                        "unit": None,
                        "window": None,
                        "facts": {
                            "state": "available",
                            "reset_at": reset_at,
                            "reason": "Copilot quotas are unlimited for this seat",
                            "limit_kinds": unlimited_kinds,
                            "plan_type": plan_type,
                        },
                    },
                    "probe",
                    self.name,
                )
            ]
        return [
            base_observation(
                options,
                {
                    "type": "seat_state",
                    "unit": None,
                    "window": None,
                    "facts": {
                        "state": "unknown",
                        "reset_at": reset_at,
                        "reason": "Copilot user response contained no usable quota snapshots",
                        "plan_type": plan_type,
                    },
                },
                "probe",
                self.name,
            )
        ]


DEVIN_CLOUD_SERVICE = "exa.seat_management_pb.SeatManagementService"
DEVIN_COMPAT_VERSION = "1.108.2"
DEVIN_DEFAULT_API_SERVER = "https://server.codeium.com"
DEVIN_DEFAULT_CREDENTIALS = Path("~/.local/share/devin/credentials.toml")


class DevinConfigurationError(Exception):
    pass


class DevinAuthError(Exception):
    pass


class DevinRateLimitedError(Exception):
    pass


def _devin_credentials_from_toml(path: Path) -> tuple[str | None, str | None]:
    """Read the Devin CLI's flat `key = "value"` credentials file without a
    TOML dependency (requires-python >= 3.10 predates tomllib)."""
    api_key = api_server = None
    try:
        for line in path.read_text(encoding="utf-8").splitlines():
            match = re.match(r'^\s*(\w+)\s*=\s*"([^"]*)"', line)
            if not match:
                continue
            if match.group(1) == "windsurf_api_key":
                api_key = match.group(2)
            elif match.group(1) == "api_server_url":
                api_server = match.group(2)
    except OSError:
        return None, None
    return api_key, api_server


def find_devin_credential(options: dict) -> tuple[str | None, str | None, str | None]:
    """(api_key, api_server_url, source) — explicit options first, then
    DEVIN_API_KEY, then the CLI's credentials.toml."""
    if options.get("devin_api_key"):
        return options["devin_api_key"], options.get("devin_api_server_url"), "option:devin_api_key"
    explicit_env = options.get("devin_api_key_env")
    if explicit_env:
        token = os.environ.get(explicit_env)
        return (token, options.get("devin_api_server_url"), f"env:{explicit_env}") if token else (None, None, None)
    token = os.environ.get("DEVIN_API_KEY")
    if token:
        return token, options.get("devin_api_server_url"), "env:DEVIN_API_KEY"
    path = Path(options.get("devin_credentials_path") or DEVIN_DEFAULT_CREDENTIALS).expanduser()
    api_key, api_server = _devin_credentials_from_toml(path)
    if api_key:
        return api_key, api_server, f"file:{path}"
    return None, None, None


def devin_user_status_url(options: dict, api_server: str | None) -> str:
    override = options.get("devin_api_server_url")
    if override:
        host = urllib.parse.urlsplit(override).hostname
        if host not in {"127.0.0.1", "localhost", "::1"}:
            raise DevinConfigurationError("Devin api_server_url override is restricted to loopback test servers")
        base = override
    else:
        base = api_server or DEVIN_DEFAULT_API_SERVER
    return f"{base.rstrip('/')}/{DEVIN_CLOUD_SERVICE}/GetUserStatus"


class DevinUsageProbe(Probe):
    """Devin seat quota via the internal Connect RPC SeatManagementService/
    GetUserStatus (gh-125). Reads the local `devin auth login` session —
    credentials.toml windsurf_api_key, DEVIN_API_KEY, or explicit options —
    and maps planStatus quota surfaces into quota_usage windows. The RPC is
    a non-generative read; the session token is sent only inside Connect
    metadata, never persisted. Percent windows are extracted generically —
    every <period>QuotaRemainingPercent field (daily/weekly today; the free
    tier's short-cycle bucket and any future period map without probe
    changes) — with a measured reset_in_seconds so the real cadence is
    visible even when the field is named "daily". hideDailyQuota folds the
    daily value into weekly; hideWeeklyQuota is honored symmetrically
    (gh-183). ACU/dollar limits and credit pools emit their own windows;
    the -1 sentinel in credit fields means "no balance", not zero."""

    name = "devin-usage-probe"
    version = "0.1.0"

    def discover(self, options: dict) -> dict:
        if options.get("devin_recorded_response"):
            available = Path(options["devin_recorded_response"]).is_file()
            return {"available": available, "detail": "recorded response fixture"}
        api_key, _server, source = find_devin_credential(options)
        if api_key:
            return {"available": True, "detail": f"credential source: {source}"}
        explicit_env = options.get("devin_api_key_env")
        if explicit_env:
            return {"available": False, "detail": f"{explicit_env} is not set"}
        return {
            "available": False,
            "detail": "no Devin credential (run `devin auth login` or set DEVIN_API_KEY)",
        }

    def collect(self, options: dict) -> ProbeResult:
        started = time.monotonic()
        try:
            if options.get("devin_recorded_response"):
                payload = json.loads(Path(options["devin_recorded_response"]).read_text(encoding="utf-8"))
                method = "recorded-response"
            else:
                payload = self._fetch_live(options)
                method = "devin-user-status-rpc"
            observations = self._map_payload(payload, options)
            return ProbeResult(observations, "ok", None, method, elapsed_ms(started))
        except DevinConfigurationError as exc:
            return ProbeResult(
                [failure_observation(options, self.name, "misconfigured", str(exc))],
                "error",
                "misconfigured",
                str(exc),
                elapsed_ms(started),
            )
        except DevinAuthError as exc:
            return ProbeResult(
                [failure_observation(options, self.name, "auth_expired", str(exc))],
                "error",
                "auth_expired",
                str(exc),
                elapsed_ms(started),
            )
        except DevinRateLimitedError as exc:
            return ProbeResult(
                [failure_observation(options, self.name, "rate_limited", str(exc))]
                + rate_limit_observations(options, self.name, getattr(exc, "headers", None), rate_limited=True),
                "error",
                "rate_limited",
                str(exc),
                elapsed_ms(started),
            )
        except (OSError, ValueError, urllib.error.URLError) as exc:
            failure_class = "aborted_or_timeout" if is_timeout(exc) else "provider_error"
            detail = redact_text(str(exc))
            return ProbeResult(
                [failure_observation(options, self.name, failure_class, detail)],
                "error",
                failure_class,
                detail,
                elapsed_ms(started),
            )

    def _fetch_live(self, options: dict) -> dict:
        api_key, api_server, source = find_devin_credential(options)
        if not api_key:
            raise DevinConfigurationError(
                "no Devin credential; run `devin auth login`, set DEVIN_API_KEY, "
                "or pass --devin-credentials-path/--devin-api-key"
            )
        request = urllib.request.Request(
            devin_user_status_url(options, api_server),
            data=json.dumps(
                {
                    "metadata": {
                        "apiKey": api_key,
                        "ideName": "devin",
                        "ideVersion": DEVIN_COMPAT_VERSION,
                        "extensionName": "devin",
                        "extensionVersion": DEVIN_COMPAT_VERSION,
                        "locale": "en",
                    }
                }
            ).encode("utf-8"),
            headers={
                "Content-Type": "application/json",
                "Connect-Protocol-Version": "1",
                "User-Agent": f"metewright/{self.version}",
            },
        )
        try:
            with urllib.request.urlopen(request, timeout=_float_option(options, "timeout", 10)) as response:
                body = response.read().decode("utf-8")
        except urllib.error.HTTPError as exc:
            if exc.code in {401, 403}:
                raise DevinAuthError(f"Devin rejected the session key (HTTP {exc.code}) from {source}") from exc
            if exc.code == 429:
                error = DevinRateLimitedError("Devin rate-limited the user-status request")
                error.headers = exc.headers
                raise error from exc
            raise ValueError(f"Devin user-status request failed with HTTP {exc.code}") from exc
        try:
            return json.loads(body)
        except json.JSONDecodeError as exc:
            raise ValueError("Devin user-status endpoint returned invalid JSON") from exc

    @staticmethod
    def _unix_to_iso(value) -> str | None:
        if not isinstance(value, (int, float, str)) or isinstance(value, bool):
            return None
        try:
            seconds = float(value)
        except (TypeError, ValueError):
            return None
        if seconds <= 0:
            return None
        return datetime.fromtimestamp(seconds, tz=UTC).isoformat(timespec="milliseconds").replace("+00:00", "Z")

    @staticmethod
    def _number(value) -> float | None:
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            return None
        return float(value)

    def _map_payload(self, payload: dict, options: dict) -> list[dict]:
        if not isinstance(payload, dict):
            raise ValueError("Devin user-status response is not an object")
        user_status = payload.get("userStatus")
        if not isinstance(user_status, dict):
            raise ValueError("Devin user-status response did not contain userStatus")
        plan_status = user_status.get("planStatus")
        plan_status = plan_status if isinstance(plan_status, dict) else {}
        plan_info = plan_status.get("planInfo")
        plan_info = plan_info if isinstance(plan_info, dict) else {}
        plan_name = plan_info.get("planName") if isinstance(plan_info.get("planName"), str) else None
        hide_daily = plan_info.get("hideDailyQuota") is True
        hide_weekly = plan_info.get("hideWeeklyQuota") is True
        plan_facts = {
            "plan_name": plan_name,
            "teams_tier": plan_info.get("teamsTier"),
            "billing_strategy": plan_info.get("billingStrategy"),
            "plan_start": plan_status.get("planStart"),
            "plan_end": plan_status.get("planEnd"),
            "pro": user_status.get("pro"),
            "top_up_status": plan_status.get("topUpStatus"),
            "grace_period_status": plan_status.get("gracePeriodStatus"),
        }

        now_ts = time.time()

        def _num(value):
            n = self._number(value)
            if n is None and isinstance(value, str):
                try:
                    n = float(value)
                except ValueError:
                    n = None
            return n

        def _reset_of(period: str):
            unix = _num(plan_status.get(f"{period}QuotaResetAtUnix"))
            if unix is None:
                return None, None
            return self._unix_to_iso(unix), max(0, int(unix - now_ts))

        # Every <period>QuotaRemainingPercent field is a quota window — the
        # provider adds periods (e.g. the free tier's short-cycle bucket)
        # without needing a probe change. A period hidden via hide_*_quota is
        # skipped; a hidden daily's reported value stands in for weekly.
        _PERIOD_DURATIONS = {"hourly": "PT1H", "daily": "P1D", "weekly": "P1W", "monthly": "P1M"}
        # window.kind is a schema enum (rolling/daily/weekly/monthly/billing_period);
        # sub-day or unknown periods are rolling windows — the real period name
        # stays accurate in facts.limit_kind and window duration.
        _PERIOD_WINDOW_KINDS = {"daily": "daily", "weekly": "weekly", "monthly": "monthly"}
        hidden = {p for p, flag in (("daily", hide_daily), ("weekly", hide_weekly)) if flag}
        remaining_windows = {}
        for key, value in plan_status.items():
            match = re.fullmatch(r"([a-z]+)QuotaRemainingPercent", key)
            if match:
                remaining = _num(value)
                if remaining is not None:
                    remaining_windows[match.group(1)] = remaining
        if "weekly" not in remaining_windows and hide_daily and "daily" in remaining_windows:
            remaining_windows["weekly"] = remaining_windows["daily"]

        observations = []
        exhausted = False
        for period in sorted(remaining_windows):
            if period in hidden:
                continue
            remaining = remaining_windows[period]
            reset_iso, reset_seconds = _reset_of(period)
            observations.append(
                _quota_window_obs(
                    options,
                    self.name,
                    duration=_PERIOD_DURATIONS.get(period),
                    limit_kind=period,
                    used=100.0 - remaining,
                    limit=100.0,
                    reset_at=reset_iso,
                    window_kind=_PERIOD_WINDOW_KINDS.get(period, "rolling"),
                    extra_facts={
                        **plan_facts,
                        "remaining_percent": remaining,
                        "reset_in_seconds": reset_seconds,
                    },
                )
            )
            exhausted = exhausted or remaining <= 0

        # ACU/dollar plan limits — self-serve plans may meter ACUs instead of
        # (or alongside) percent windows. Only a positive limit is a window;
        # consumed/limit pairs emit used vs limit.
        for limit_field, consumed_field, kind, unit in (
            ("acuLimit", "acuConsumed", "acu", "acu"),
            ("primaryAcuLimit", "acuConsumed", "acu_primary", "acu"),
            ("dollarsLimit", "acuConsumed", "dollars", "usd"),
            ("primaryDollarsLimit", "acuConsumed", "dollars_primary", "usd"),
        ):
            limit = _num(plan_status.get(limit_field))
            if limit is None or limit <= 0:
                continue
            consumed = _num(plan_status.get(consumed_field))
            observations.append(
                _quota_window_obs(
                    options,
                    self.name,
                    duration="P1M",
                    limit_kind=kind,
                    used=consumed if consumed is not None else 0.0,
                    limit=limit,
                    reset_at=None,
                    unit=unit,
                    window_kind="billing_period",
                    extra_facts={**plan_facts},
                )
            )

        # Credit pools: sentinel -1 means "not a balance" — only real pools emit.
        credit_pools = {
            k: v
            for k, v in (
                ("prompt", _num(plan_status.get("availablePromptCredits"))),
                ("flow", _num(plan_status.get("availableFlowCredits"))),
                ("flex", _num(plan_status.get("availableFlexCredits"))),
            )
            if v is not None and v >= 0
        }
        if credit_pools:
            used_credits = {
                k: v
                for k, v in (
                    ("used_prompt_credits", _num(plan_status.get("usedPromptCredits"))),
                    ("used_flow_credits", _num(plan_status.get("usedFlowCredits"))),
                    ("used_flex_credits", _num(plan_status.get("usedFlexCredits"))),
                )
                if v is not None
            }
            total = sum(credit_pools.values())
            observations.append(
                _quota_window_obs(
                    options,
                    self.name,
                    duration="P1M",
                    limit_kind="credit_balance",
                    used=0.0,
                    limit=total,
                    reset_at=None,
                    unit="credits",
                    window_kind="billing_period",
                    extra_facts={
                        **plan_facts,
                        "available_prompt_credits": credit_pools.get("prompt"),
                        "available_flow_credits": credit_pools.get("flow"),
                        "available_flex_credits": credit_pools.get("flex"),
                        **{k: v for k, v in used_credits.items()},
                    },
                )
            )
            exhausted = exhausted or total <= 0

        overage_micros = plan_status.get("overageBalanceMicros")
        if isinstance(overage_micros, (int, float, str)) and not isinstance(overage_micros, bool):
            try:
                overage_usd = max(0.0, float(overage_micros)) / 1_000_000.0
            except (TypeError, ValueError):
                overage_usd = None
            if overage_usd is not None:
                observations.append(
                    _quota_window_obs(
                        options,
                        self.name,
                        duration="P1M",
                        limit_kind="overage_balance",
                        used=0.0,
                        limit=overage_usd,
                        reset_at=None,
                        unit="usd",
                        window_kind="billing_period",
                        extra_facts={
                            **plan_facts,
                            "overage_balance_micros": overage_micros,
                            "note": "add-on overage balance, clamped to >=0",
                        },
                    )
                )

        if observations:
            spent = any(
                (f := (o["signal"]["facts"])).get("remaining") is not None and f["remaining"] <= 0 and f.get("limit")
                for o in observations
            )
            exhausted = exhausted or spent
            state, reason = _derived_seat_state(exhausted, "Devin")
            observations.append(
                _seat_state_obs(
                    options,
                    self.name,
                    state,
                    reason,
                    {**plan_facts, "reset_at": _binding_reset(observations)},
                )
            )
            return observations
        return [
            _seat_state_obs(
                options,
                self.name,
                "unknown",
                "Devin user-status response contained no usable quota windows",
                plan_facts,
            )
        ]


class CliStatusProbe(Probe):
    version = "0.1.0"
    binary_names: tuple[str, ...] = ()
    status_cmd: list[str] = []
    help_cmd: list[str] = ["--help"]
    provider_name = ""
    harness_name = ""
    no_quota_reason = "CLI exposes no machine-readable quota; status only"

    def canary_binary(self, options: dict) -> str | None:
        return self._find_binary(options)

    def _find_binary(self, options: dict) -> str | None:
        key = self.name.replace("-", "_") + "_bin"
        explicit = options.get(key) or options.get("probe_bin")
        if explicit:
            path = Path(explicit).expanduser()
            return str(path) if path.is_file() and os.access(path, os.X_OK) else None
        for name in self.binary_names:
            found = shutil.which(name)
            if found:
                return found
        return None

    def discover(self, options: dict) -> dict:
        recorded = options.get(self.name.replace("-", "_") + "_recorded_response") or options.get(
            "probe_recorded_response"
        )
        if recorded:
            return {"available": Path(recorded).is_file(), "detail": "recorded response fixture"}
        binary = self._find_binary(options)
        return {
            "available": bool(binary),
            "detail": f"binary={binary}" if binary else f"{self.binary_names[0]} CLI not found",
        }

    def _parse_status(self, stdout: str, stderr: str, returncode: int) -> dict:
        text = f"{stdout}\n{stderr}".strip()
        lowered = text.lower()
        if returncode != 0:
            if re.search(
                r"not logged in|login required|unauthorized|authentication|sign in|not authenticated", lowered
            ):
                return {"state": "expired", "reason": f"{self.provider_name} CLI is not authenticated"}
            return {"state": "unknown", "reason": f"{self.provider_name} status command failed"}
        if re.search(r"not logged in|not authenticated|unauthorized|sign in", lowered):
            return {"state": "expired", "reason": f"{self.provider_name} CLI is not authenticated"}
        if re.search(r"logged in|authenticated|username|email|account|version", lowered):
            return {"state": "unknown", "reason": self.no_quota_reason}
        return {"state": "unknown", "reason": self.no_quota_reason}

    def _api_quota(self, options: dict):
        return None

    def _cli_quota(self, options: dict):
        # Optional per-probe hook: some CLIs do print plan quota as text
        # (e.g. `cursor-agent usage`) even though they lack a JSON status
        # surface. Runs between the API path and the CLI-status fallback.
        return None

    def collect(self, options: dict) -> ProbeResult:
        started = time.monotonic()
        base = self.name.replace("-", "_")
        status_fixture = options.get(base + "_recorded_response") or options.get("probe_recorded_response")
        api_fixture = options.get(base + "_api_recorded_response")
        cli_fixture = options.get(base + "_cli_recorded_response")
        if not status_fixture or api_fixture:
            try:
                api_obs = self._api_quota(options)
                if api_obs:
                    return ProbeResult(api_obs, "ok", None, "api-quota", elapsed_ms(started))
            except ApiAuthError as exc:
                obs = _seat_state_obs(options, self.name, "expired", str(exc))
                return ProbeResult([obs], "ok", None, "api-quota", elapsed_ms(started))
            except Exception as exc:
                if api_fixture:
                    return ProbeResult(
                        [failure_observation(options, self.name, "provider_error", redact_text(str(exc)))],
                        "error",
                        "provider_error",
                        redact_text(str(exc)),
                        elapsed_ms(started),
                    )
                log.warning("%s api quota path failed; falling back to cli status: %s", self.name, exc)
        if not status_fixture or cli_fixture:
            try:
                cli_obs = self._cli_quota(options)
                if cli_obs:
                    return ProbeResult(cli_obs, "ok", None, "cli-quota", elapsed_ms(started))
            except Exception as exc:
                log.warning("%s cli quota path failed; falling back to cli status: %s", self.name, exc)
        try:
            recorded_key = self.name.replace("-", "_") + "_recorded_response"
            recorded = options.get(recorded_key) or options.get("probe_recorded_response")
            if recorded:
                payload = json.loads(Path(recorded).read_text(encoding="utf-8"))
                method = "recorded-response"
                parsed = (
                    payload if isinstance(payload, dict) else {"state": "unknown", "reason": "invalid recorded payload"}
                )
            else:
                binary = self._find_binary(options)
                if not binary:
                    raise AntigravityConfigurationError(f"{self.provider_name} CLI not found")
                timeout = _float_option(options, "timeout", 10)
                log.debug("%s invoking %s timeout=%ss", self.name, [binary, *self.status_cmd], timeout)
                result = subprocess.run(
                    [binary, *self.status_cmd],
                    text=True,
                    capture_output=True,
                    timeout=timeout,
                    env=os.environ.copy(),
                    check=False,
                )
                log.debug("%s exited rc=%s in %dms", self.name, result.returncode, elapsed_ms(started))
                method = "cli-status"
                parsed = self._parse_status(result.stdout, result.stderr, result.returncode)
                log.info("%s seat_state=%s (%s)", self.name, parsed.get("state"), method)
            obs = base_observation(
                options,
                {
                    "type": "seat_state",
                    "unit": None,
                    "window": None,
                    "facts": {
                        "state": parsed.get("state", "unknown"),
                        "reset_at": parsed.get("reset_at"),
                        "reason": redact_text(str(parsed.get("reason", self.no_quota_reason)))[:300],
                    },
                },
                "probe",
                self.name,
            )
            return ProbeResult([obs], "ok", None, method, elapsed_ms(started))
        except AntigravityConfigurationError as exc:
            return ProbeResult(
                [failure_observation(options, self.name, "misconfigured", str(exc))],
                "error",
                "misconfigured",
                str(exc),
                elapsed_ms(started),
            )
        except subprocess.TimeoutExpired as exc:
            return ProbeResult(
                [failure_observation(options, self.name, "aborted_or_timeout", str(exc))],
                "error",
                "aborted_or_timeout",
                str(exc),
                elapsed_ms(started),
            )
        except (OSError, ValueError, json.JSONDecodeError) as exc:
            return ProbeResult(
                [failure_observation(options, self.name, "provider_error", redact_text(str(exc)))],
                "error",
                "provider_error",
                redact_text(str(exc)),
                elapsed_ms(started),
            )


class ApiAuthError(Exception):
    """Provider quota API rejected the credential (401/403)."""


def _api_get_json(url: str, token: str | None, timeout: float, extra_headers: dict | None = None) -> dict:
    headers = {"Accept": "application/json", "User-Agent": "metewright-probe/0.2"}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    if extra_headers:
        headers.update(extra_headers)
    request = urllib.request.Request(url, headers=headers)
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            return json.loads(response.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        if exc.code in {401, 403}:
            raise ApiAuthError(f"quota API rejected credentials (HTTP {exc.code})") from exc
        raise ValueError(f"quota API returned HTTP {exc.code}") from exc


def _api_post_json(url: str, body: dict, timeout: float, headers: dict) -> dict:
    merged = {
        "Accept": "application/json",
        "Content-Type": "application/json",
        "User-Agent": "metewright-probe/0.2",
        **headers,
    }
    request = urllib.request.Request(url, data=json.dumps(body).encode("utf-8"), headers=merged, method="POST")
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            return json.loads(response.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        if exc.code in {401, 403}:
            raise ApiAuthError(f"quota API rejected credentials (HTTP {exc.code})") from exc
        raise ValueError(f"quota API returned HTTP {exc.code}") from exc


def _iso_from_epoch_ms(ms) -> str | None:
    if not isinstance(ms, (int, float)) or ms <= 0:
        return None
    return iso_from_epoch_ms(ms)


def _clean_reset_at(value) -> str | None:
    """Normalize a provider-supplied reset timestamp.

    Capture it when present; treat missing/empty/epoch-0 sentinels (providers
    return 1970-01-01 for "no scheduled reset") as absent rather than emitting
    a bogus reset date."""
    if not isinstance(value, str) or not value.strip():
        return None
    text = value.strip()
    try:
        parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return text  # non-ISO format we don't understand — keep verbatim
    return None if parsed <= datetime(1970, 1, 2, tzinfo=UTC) else text


def _cline_usd(value) -> float | None:
    """Convert a cline money field to dollars.

    The account API doesn't label units, but observed values only make sense
    at 1e-6 USD each: balance 4,999,665 on a $9.99 plan ⇒ ~$5.00, and the
    30-day inference cap 5,000,000,000 ⇒ $5,000 (internal staff plan).
    Divide when the magnitude indicates that scale; small values pass through
    unchanged."""
    if not isinstance(value, (int, float)) or isinstance(value, bool):
        return None
    return float(value) / 1_000_000.0 if abs(value) > 10_000 else float(value)


def _quota_window_obs(
    options: dict,
    probe_name: str,
    *,
    duration: str,
    limit_kind: str,
    used: float,
    limit: float,
    reset_at,
    unit: str = "percent",
    window_kind: str = "rolling",
    extra_facts: dict | None = None,
) -> dict:
    facts = {
        "used": round(float(used), 3),
        "limit": round(float(limit), 3),
        "remaining": round(float(limit) - float(used), 3),
        "limit_kind": limit_kind,
        "reset_at": reset_at,
    }
    if extra_facts:
        facts.update(extra_facts)
    return base_observation(
        options,
        {
            "type": "quota_usage",
            "unit": unit,
            "window": {"kind": window_kind, "duration": duration},
            "facts": facts,
        },
        "probe",
        probe_name,
    )


def _seat_state_obs(options: dict, probe_name: str, state: str, reason: str, extra_facts: dict | None = None) -> dict:
    facts = {"state": state, "reset_at": None, "reason": redact_text(str(reason))[:300]}
    if extra_facts:
        facts.update(extra_facts)
    return base_observation(
        options,
        {
            "type": "seat_state",
            "unit": None,
            "window": None,
            "facts": facts,
        },
        "probe",
        probe_name,
    )


def _binding_reset(observations: list[dict]) -> str | None:
    """Latest reset_at among metered windows reporting exhaustion — a seat is
    only as usable as its last-recovering spent window. None when no spent
    window carries a reset."""
    resets = []
    for obs in observations:
        signal = obs.get("signal") or {}
        if signal.get("type") not in {"quota_usage", "cost_budget"}:
            continue
        facts = signal.get("facts") or {}
        if signal.get("type") == "cost_budget":
            used, limit, remaining = facts.get("spent"), facts.get("cap"), None
        else:
            used, limit, remaining = facts.get("used"), facts.get("limit"), facts.get("remaining")
        spent = (isinstance(remaining, (int, float)) and remaining <= 0) or (
            isinstance(used, (int, float)) and isinstance(limit, (int, float)) and limit > 0 and used >= limit
        )
        if spent and isinstance(facts.get("reset_at"), str):
            resets.append(facts["reset_at"])
    return max(resets) if resets else None


def _derived_seat_state(exhausted: bool, provider_label: str) -> tuple[str, str]:
    return (
        ("exhausted", f"{provider_label} quota window exhausted (provider API)")
        if exhausted
        else ("available", f"{provider_label} quota within limits (provider API)")
    )


def _plan_usage_observations(text: str, options: dict, probe_name: str, provider_label: str):
    """Parse `<cli> usage` plan text into a monthly-plan window + seat_state.

    Expected shape (cursor-agent / grok CLI — the same Anysphere codebase):
        Plan: Pro
        Monthly limit: 30%
        Next reset: January 6, 08:00
    """
    used = reset_at = plan = None
    for line in text.splitlines():
        match = re.match(r"\s*([A-Za-z ]+):\s*(.+?)\s*$", line)
        if not match:
            continue
        label, value = match.group(1).lower(), match.group(2)
        if label == "monthly limit":
            percent = re.match(r"([\d.]+)\s*%", value)
            if percent:
                used = float(percent.group(1))
        elif label == "next reset":
            reset_at = _parse_short_reset(value)
        elif label == "plan":
            plan = value
    if used is None:
        return None
    obs = [
        _quota_window_obs(
            options,
            probe_name,
            duration="P1M",
            limit_kind="monthly_plan" if not plan else f"monthly_plan/{plan.lower()}",
            used=used,
            limit=100.0,
            reset_at=reset_at,
        )
    ]
    state = "exhausted" if used >= 100.0 else "available"
    reason = f"{provider_label} plan {plan or '?'} monthly limit {used}% used"
    obs.append(_seat_state_obs(options, probe_name, state, reason, {"reset_at": _binding_reset(obs)}))
    return obs


class ApiQuotaCliProbe(CliStatusProbe):
    """CliStatusProbe upgraded with a direct provider-API quota path (gh-86).

    The CLIs these probes wrap mostly expose auth status only; the billing
    APIs behind them do publish quota windows. Resolution order:
    <name>_api_recorded_response fixture → _api_fetch_live (returns None when
    no credential/endpoint is configured → fall back to the CLI status path).
    API 401/403 → seat_state=expired; transport/parse failures log and fall
    back so availability is still reported."""

    def _api_recorded_key(self) -> str:
        return self.name.replace("-", "_") + "_api_recorded_response"

    def _api_token(self, options: dict) -> str | None:
        return None

    def _api_url(self, options: dict) -> str | None:
        return None

    def _api_headers(self, options: dict) -> dict:
        return {}

    def _api_fetch_live(self, options: dict):
        token = self._api_token(options)
        url = self._api_url(options)
        if not token or not url:
            return None
        payload = _api_get_json(url, token, _float_option(options, "timeout", 10), self._api_headers(options))
        return self._api_map(payload, options)

    def _api_map(self, payload, options: dict):
        raise NotImplementedError

    def _api_quota(self, options: dict):
        recorded = options.get(self._api_recorded_key())
        if recorded:
            payload = json.loads(Path(recorded).read_text(encoding="utf-8"))
            return self._api_map(payload, options)
        return self._api_fetch_live(options)

    def discover(self, options: dict) -> dict:
        # Dual-surface fixtures also satisfy discovery: a recorded api or cli
        # response means collect() has real data to work with even when the
        # binary is absent — without this, fixture-driven validation passes
        # only on hosts that happen to have the CLI installed.
        base = self.name.replace("-", "_")
        given = [options.get(f"{base}_api_recorded_response"), options.get(f"{base}_cli_recorded_response")]
        fixtures = [p for p in given if p]
        if fixtures:
            return {"available": any(Path(p).is_file() for p in fixtures), "detail": "recorded response fixture"}
        return super().discover(options)


class CursorUsageProbe(ApiQuotaCliProbe):
    name = "cursor-usage-probe"
    canary_args = ("-p",)
    binary_names = ("cursor-agent", "agent")
    status_cmd = ["status", "--format", "json"]
    provider_name = "Cursor"
    harness_name = "cursor-agent"
    no_quota_reason = "Cursor CLI exposes auth status but no machine-readable quota/reset endpoint"

    # The agent CLI prints plan quota as text — `cursor-agent usage` (the
    # binary is being rebranded `grok build`, so alternates are tried too):
    #   Plan: Pro
    #   Monthly limit: 0%
    #   Next reset: January 6, 08:00
    def _cli_quota(self, options: dict):
        recorded = options.get("cursor_usage_probe_cli_recorded_response")
        if recorded:
            return self._map_usage_output(Path(recorded).read_text(encoding="utf-8"), options)
        commands = []
        binary = self._find_binary(options)
        if binary:
            commands.append([binary, "usage"])
        commands.extend((["grok-build", "usage"], ["grok", "build", "usage"]))
        timeout = max(_float_option(options, "timeout", 10), 20)
        for cmd in commands:
            try:
                proc = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
            except (OSError, subprocess.TimeoutExpired):
                continue
            if proc.returncode != 0:
                continue
            obs = self._map_usage_output(proc.stdout, options)
            if obs:
                return obs
        return None

    def _map_usage_output(self, text: str, options: dict):
        return _plan_usage_observations(text, options, self.name, self.provider_name)

    def _parse_status(self, stdout: str, stderr: str, returncode: int) -> dict:
        if returncode != 0:
            return super()._parse_status(stdout, stderr, returncode)
        try:
            payload = json.loads(stdout)
        except Exception:
            return super()._parse_status(stdout, stderr, returncode)
        if payload.get("isAuthenticated") is True:
            return {"state": "unknown", "reason": self.no_quota_reason}
        return {"state": "expired", "reason": "Cursor CLI is not authenticated"}

    # Team Admin API — POST /teams/spend (Basic auth: admin key as username).
    # Requires CURSOR_ADMIN_API_KEY or cursor_admin_api_key option; personal
    # CLI tokens are rejected, so without an admin key this probe falls back.
    def _api_token(self, options: dict) -> str | None:
        return os.environ.get("CURSOR_ADMIN_API_KEY") or options.get("cursor_admin_api_key")

    def _api_fetch_live(self, options: dict):
        key = self._api_token(options)
        if not key:
            return None
        import base64

        payload = _api_post_json(
            "https://api.cursor.com/teams/spend",
            {},
            _float_option(options, "timeout", 10),
            {"Authorization": "Basic " + base64.b64encode(f"{key}:".encode()).decode()},
        )
        return self._api_map(payload, options)

    def _api_map(self, payload, options: dict):
        members = (payload or {}).get("teamMemberSpend") or []
        target = options.get("cursor_member_email") or os.environ.get("CURSOR_MEMBER_EMAIL")
        rows = [m for m in members if not target or str(m.get("email", "")).lower() == str(target).lower()]
        if not rows:
            return None
        obs = []
        exhausted = False
        for member in rows:
            spend = member.get("overallSpendCents")
            limit_d = member.get("effectivePerUserLimitDollars") or member.get("monthlyLimitDollars")
            if not isinstance(spend, (int, float)) or not isinstance(limit_d, (int, float)) or limit_d <= 0:
                continue
            obs.append(
                base_observation(
                    options,
                    {
                        "type": "cost_budget",
                        "unit": "usd",
                        "window": {"kind": "billing_period", "duration": "P1M"},
                        "facts": {
                            "spent": round(float(spend) / 100.0, 3),
                            "cap": round(float(limit_d), 3),
                            "currency": "USD",
                            "reset_at": None,
                            "label": "team_cycle_spend",
                        },
                    },
                    "probe",
                    self.name,
                )
            )
            if spend / 100.0 >= float(limit_d):
                exhausted = True
        if not obs:
            return None
        state, reason = _derived_seat_state(exhausted, "Cursor")
        obs.append(_seat_state_obs(options, self.name, state, reason, {"reset_at": _binding_reset(obs)}))
        return obs


class QoderUsageProbe(ApiQuotaCliProbe):
    name = "qoder-usage-probe"
    canary_args = ("-p",)
    canary_billing = True  # the micro-prompt burns plan credits per call
    binary_names = ("qodercli",)
    status_cmd = ["status"]
    provider_name = "Qoder"
    harness_name = "qodercli"
    no_quota_reason = "Qoder CLI exposes account status but no machine-readable quota/reset endpoint"

    # No documented personal REST usage endpoint and the CLI's credential is
    # encrypted — but a headless micro-prompt IS the truthful quota signal:
    # an out-of-credits account answers 403 {"pricingUrl": ...} on inference.
    # That rejection is per-model-tier, not per-account: the default model can
    # be exhausted while named models still serve, so on a billing rejection
    # we retry each model from --list-models before calling the seat dead.
    def _cli_quota(self, options: dict):
        recorded = options.get("qoder_usage_probe_cli_recorded_response")
        if recorded:
            return self._map_prompt_output(Path(recorded).read_text(encoding="utf-8"), options)
        binary = self._find_binary(options)
        if not binary:
            return None
        timeout = max(_float_option(options, "timeout", 10), 30)
        models = [None, *self._list_models(binary, timeout)]
        billing_result = None
        for model in models:
            args = [binary, *(["-m", model] if model else []), "-p", "Reply with the single word OK."]
            try:
                proc = subprocess.run(args, capture_output=True, text=True, timeout=timeout)
            except (OSError, subprocess.TimeoutExpired):
                continue
            result = self._map_prompt_output(f"{proc.stdout}\n{proc.stderr}", options, model=model)
            if result is None:
                continue
            if not self._is_billing(result):
                if billing_result:
                    # Plan/default model rejected out of credits but a fallback
                    # tier still serves: report BOTH facts — the billing failure
                    # and the degraded residual capability — instead of hiding
                    # the exhaustion behind a bare "available".
                    return billing_result + [
                        _seat_state_obs(
                            options,
                            self.name,
                            "constrained",
                            f"{self.provider_name} default model rejected (out of credits); "
                            f"fallback model {model} still serves inference",
                            extra_facts={"working_model": model},
                        )
                    ]
                return result
            billing_result = billing_result or result
        return billing_result

    @staticmethod
    def _list_models(binary: str, timeout: float) -> list[str]:
        try:
            proc = subprocess.run([binary, "--list-models"], capture_output=True, text=True, timeout=min(timeout, 15))
        except (OSError, subprocess.TimeoutExpired):
            return []
        models = []
        for line in proc.stdout.splitlines():
            line = line.strip()
            if line and line.upper() != "MODEL" and " " not in line:
                models.append(line)
        return models

    @staticmethod
    def _is_billing(observations) -> bool:
        for obs in observations:
            if obs["signal"]["type"] == "failure_observation":
                if (obs["signal"].get("facts") or {}).get("class") == "billing_or_credits":
                    return True
        return False

    # Phrasings observed across qodercli versions/surfaces for credit exhaustion
    # (headless 403 JSON and TUI-style "credit usage limit" copy).
    _BILLING_PHRASES = (
        "pricingurl",
        "credit usage limit",
        "credit limit",
        "out of credits",
        "no credits",
        "insufficient credit",
        "quota exceeded",
        "upgrade your subscription",
        "upgrade your plan",
    )

    def _map_prompt_output(self, text: str, options: dict, model: str | None = None):
        lowered = text.lower()
        billing = any(phrase in lowered for phrase in self._BILLING_PHRASES) or (
            "403" in lowered and any(word in lowered for word in ("credit", "quota", "pricing"))
        )
        if billing:
            return [
                failure_observation(
                    options,
                    self.name,
                    "billing_or_credits",
                    f"{self.provider_name} headless inference rejected (out of credits)"
                    + (f" on model {model}" if model else "")
                    + f": {text.strip()[:200]}",
                )
            ]
        # The prompt asks for the single word OK; only a real OK round-trip is
        # "available". Anything else (banner text, usage notices, empty) is not
        # evidence of capacity — return None rather than a false positive.
        if re.search(r"\bOK\b", text):
            return [
                _seat_state_obs(
                    options,
                    self.name,
                    "available",
                    f"{self.provider_name} headless inference round-trip ok"
                    + (f" via model {model} (default model rejected)" if model else ""),
                    extra_facts={"working_model": model} if model else None,
                )
            ]
        return None

    # No documented personal REST usage endpoint; the SDK's getUsageInfo shape
    # is mapped when an endpoint is supplied via qoder_usage_url + token.
    def _api_url(self, options: dict) -> str | None:
        return options.get("qoder_usage_url") or os.environ.get("QODER_USAGE_URL")

    def _api_token(self, options: dict) -> str | None:
        return os.environ.get("QODER_API_KEY") or options.get("qoder_api_token")

    def _api_map(self, payload, options: dict):
        quota = (payload or {}).get("userQuota") or {}
        total, used, remaining = quota.get("total"), quota.get("used"), quota.get("remaining")
        percent = quota.get("percentage")
        exhausted = bool(payload.get("isQuotaExceeded"))
        extra = {"percentage": percent if isinstance(percent, (int, float)) else None}
        if isinstance(used, (int, float)) and isinstance(total, (int, float)) and total > 0:
            obs = [
                _quota_window_obs(
                    options,
                    self.name,
                    duration="P1M",
                    limit_kind="plan_credits",
                    used=float(used),
                    limit=float(total),
                    reset_at=None,
                    unit="credits",
                    extra_facts={**extra, "remaining_reported": remaining},
                )
            ]
        elif isinstance(percent, (int, float)):
            obs = [
                _quota_window_obs(
                    options,
                    self.name,
                    duration="P1M",
                    limit_kind="plan_credits",
                    used=float(percent),
                    limit=100.0,
                    reset_at=None,
                    extra_facts=extra,
                )
            ]
            exhausted = exhausted or percent >= 100.0
        else:
            return None
        state, reason = _derived_seat_state(exhausted, "Qoder")
        obs.append(_seat_state_obs(options, self.name, state, reason, {"reset_at": _binding_reset(obs)}))
        return obs


class CommandCodeUsageProbe(ApiQuotaCliProbe):
    name = "command-code-usage-probe"
    canary_unsupported_reason = "cmdc positional prompt is not verified headless"
    binary_names = ("cmdc", "command-code")
    status_cmd = ["status"]
    provider_name = "Command Code"
    harness_name = "command-code"
    no_quota_reason = "Command Code CLI exposes auth status but no machine-readable quota/reset endpoint"

    # Undocumented but stable billing surface used by the CLI's own /usage:
    # GET https://api.commandcode.ai/alpha/billing/credits
    def _api_url(self, options: dict) -> str:
        return options.get("command_code_usage_url") or "https://api.commandcode.ai/alpha/billing/credits"

    def _api_token(self, options: dict) -> str | None:
        token = os.environ.get("COMMAND_CODE_API_KEY") or options.get("command_code_api_key")
        if token:
            return token
        auth_file = Path("~/.commandcode/auth.json").expanduser()
        try:
            key = json.loads(auth_file.read_text(encoding="utf-8")).get("apiKey")
            return key if isinstance(key, str) and key else None
        except (OSError, ValueError):
            return None

    def _api_map(self, payload, options: dict):
        payload = payload or {}
        windows = payload.get("windowLimits") or {}
        obs = []
        exhausted = windows.get("exceeded") in {"fiveHour", "weekly"}
        for key, duration, limit_kind in [("fiveHour", "PT5H", "five_hour"), ("weekly", "P7D", "weekly")]:
            window = windows.get(key)
            if not isinstance(window, dict):
                continue
            used, cap = window.get("used"), window.get("cap")
            if not isinstance(used, (int, float)) or not isinstance(cap, (int, float)) or cap <= 0:
                continue
            obs.append(
                _quota_window_obs(
                    options,
                    self.name,
                    duration=duration,
                    limit_kind=limit_kind,
                    used=used,
                    limit=cap,
                    reset_at=_iso_from_epoch_ms(window.get("resetAt")),
                    unit="credits",
                    extra_facts={"exceeded": bool(window.get("exceeded"))},
                )
            )
            if window.get("exceeded") is True:
                exhausted = True

        # Absolute credit balance: monthly + purchased + free pools.
        credits = payload.get("credits") or {}
        pools = {
            k: credits.get(k)
            for k in ("monthlyCredits", "purchasedCredits", "freeCredits")
            if isinstance(credits.get(k), (int, float))
        }
        if pools:
            total = sum(pools.values())
            obs.append(
                _quota_window_obs(
                    options,
                    self.name,
                    duration="P1M",
                    limit_kind="credit_balance",
                    used=0.0,
                    limit=float(total),
                    reset_at=None,
                    unit="credits",
                    extra_facts={
                        **{k: round(v, 6) for k, v in pools.items()},
                        "below_threshold": credits.get("belowThreshold"),
                        "credit_threshold": credits.get("creditThreshold"),
                    },
                )
            )
            if total <= 0:
                exhausted = True

        # Sandbox minutes are a separate consumable.
        sandbox = payload.get("sandboxMinutes") or {}
        s_used, s_cap = sandbox.get("usedMinutes"), sandbox.get("limitMinutes")
        if isinstance(s_used, (int, float)) and isinstance(s_cap, (int, float)) and s_cap > 0:
            obs.append(
                _quota_window_obs(
                    options,
                    self.name,
                    duration="P1M",
                    limit_kind="sandbox_minutes",
                    used=s_used,
                    limit=s_cap,
                    reset_at=_iso_from_epoch_ms(sandbox.get("resetAt")),
                    unit="minutes",
                    extra_facts={"overage_usd": sandbox.get("overageUsd")},
                )
            )

        if not obs:
            return None
        state, reason = _derived_seat_state(exhausted, "Command Code")
        obs.append(
            _seat_state_obs(
                options,
                self.name,
                state,
                reason,
                extra_facts={
                    "window_limits_limited": windows.get("limited"),
                    "window_limits_exceeded": windows.get("exceeded"),
                    "sandbox_access": payload.get("sandboxAccess"),
                    "reset_at": _binding_reset(obs),
                },
            )
        )
        return obs


class KimiUsageProbe(ApiQuotaCliProbe):
    name = "kimi-usage-probe"
    canary_args = ("-p",)
    binary_names = ("kimi", "kimi-code")
    status_cmd = ["--version"]
    provider_name = "Kimi"
    harness_name = "kimi-cli"
    no_quota_reason = "Kimi CLI exposes no machine-readable quota/reset endpoint"

    # Subscription quota: GET https://api.kimi.ai/coding/v1/usages (verified
    # live — the kimi-code oauth bearer in ~/.kimi-code/credentials/ works;
    # KIMI_API_KEY sk-kimi-* platform keys also accepted).
    def _api_url(self, options: dict) -> str:
        return options.get("kimi_usage_url") or "https://api.kimi.ai/coding/v1/usages"

    # Access tokens live ~15 min (expires_in 900); the credential file carries
    # a rotating refresh_token. Refresh via the CLI's own grant — POST
    # https://auth.kimi.ai/api/oauth/token, form-encoded, public client id
    # 17e5f671-d194-4dfb-9706-5516cb48c098 — and write the rotated tokens back.
    _KIMI_CLIENT_ID = "17e5f671-d194-4dfb-9706-5516cb48c098"
    _KIMI_TOKEN_URL = "https://auth.kimi.ai/api/oauth/token"

    def _api_token(self, options: dict) -> str | None:
        token = os.environ.get("KIMI_API_KEY") or options.get("kimi_api_key")
        if token:
            return token
        creds = Path(options.get("kimi_credentials_dir") or "~/.kimi-code/credentials").expanduser()
        try:
            # env-scoped credential files carry the live session token first
            candidates = sorted(creds.glob("kimi-code-env-*.json")) + sorted(creds.glob("kimi-code.json"))
            for candidate in candidates:
                data = json.loads(candidate.read_text(encoding="utf-8"))
                token = data.get("access_token")
                if not isinstance(token, str) or not token:
                    continue
                expires_at = data.get("expires_at")
                if isinstance(expires_at, (int, float)) and expires_at > time.time() + 60:
                    return token
                return self._refresh_kimi_token(candidate, data, token, options)
        except (OSError, ValueError):
            pass
        return None

    def _refresh_kimi_token(self, path: Path, data: dict, stale_token: str, options: dict) -> str | None:
        refresh = data.get("refresh_token")
        if not isinstance(refresh, str) or not refresh:
            return stale_token  # let the API 401 report the real expired state
        try:
            body = urllib.parse.urlencode(
                {
                    "grant_type": "refresh_token",
                    "refresh_token": refresh,
                    "client_id": self._KIMI_CLIENT_ID,
                }
            ).encode()
            req = urllib.request.Request(
                self._KIMI_TOKEN_URL,
                data=body,
                method="POST",
                headers={"User-Agent": "kimi-code/2.9.0"},  # auth host 403s urllib's default UA
            )
            with urllib.request.urlopen(req, timeout=_float_option(options, "timeout", 10)) as resp:
                payload = json.loads(resp.read().decode("utf-8"))
        except Exception as exc:
            log.warning("%s token refresh failed: %s", self.name, exc)
            return stale_token
        token = payload.get("access_token")
        if not isinstance(token, str) or not token:
            return stale_token
        data.update(payload)
        data["expires_at"] = time.time() + float(payload.get("expires_in") or 900)
        try:
            path.write_text(json.dumps(data), encoding="utf-8")
        except OSError as exc:
            log.warning("%s could not persist refreshed token: %s", self.name, exc)
        return token

    def _api_map(self, payload, options: dict):
        obs = []
        exhausted = False
        payload = payload or {}
        usages = payload.get("usages") or {}

        # Absolute units where the API provides them: `usage` carries weekly
        # used/limit totals, `limits[].detail` carries remaining/resetTime per
        # window. Fall back to used_ratio percent rows when absent.
        emitted_kinds = set()
        usage = payload.get("usage") or {}
        try:
            w_used, w_limit = float(usage.get("used")), float(usage.get("limit"))
        except (TypeError, ValueError):
            w_used = w_limit = None
        if w_limit and w_limit > 0:
            obs.append(
                _quota_window_obs(
                    options,
                    self.name,
                    duration="P7D",
                    limit_kind="limit_7d",
                    used=w_used,
                    limit=w_limit,
                    reset_at=_clean_reset_at(usage.get("resetTime")),
                    unit="quota_units",
                )
            )
            if w_used >= w_limit:
                exhausted = True
            emitted_kinds.add("limit_7d")

        for entry in payload.get("limits") or []:
            if not isinstance(entry, dict):
                continue
            detail = entry.get("detail") or {}
            window = entry.get("window") or {}
            duration = (
                "PT5H" if window.get("duration") == 300 and "MINUTE" in str(window.get("timeUnit", "")) else "P7D"
            )
            try:
                cap, remaining = float(detail.get("limit")), float(detail.get("remaining"))
            except (TypeError, ValueError):
                continue
            key = "limit_5h" if duration == "PT5H" else "limit_7d"
            if key in emitted_kinds:
                continue
            obs.append(
                _quota_window_obs(
                    options,
                    self.name,
                    duration=duration,
                    limit_kind=key,
                    used=cap - remaining,
                    limit=cap,
                    reset_at=_clean_reset_at(detail.get("resetTime")),
                    unit="quota_units",
                )
            )
            if remaining <= 0:
                exhausted = True
            emitted_kinds.add(key)

        for key, window in usages.items():
            if not isinstance(window, dict) or key in emitted_kinds:
                continue
            ratio = window.get("used_ratio")
            if not isinstance(ratio, (int, float)):
                continue
            duration = {"limit_5h": "PT5H", "limit_7d": "P7D"}.get(key, "P7D")
            obs.append(
                _quota_window_obs(
                    options,
                    self.name,
                    duration=duration,
                    limit_kind=key,
                    used=float(ratio) * 100.0,
                    limit=100.0,
                    reset_at=_clean_reset_at(window.get("reset_time")),
                )
            )
            if float(ratio) >= 1.0:
                exhausted = True
        if not obs:
            return None
        state, reason = _derived_seat_state(exhausted, "Kimi")
        obs.append(_seat_state_obs(options, self.name, state, reason, {"reset_at": _binding_reset(obs)}))
        return obs


class GrokUsageProbe(ApiQuotaCliProbe):
    name = "grok-usage-probe"
    canary_unsupported_reason = "grok [PROMPT] starts an interactive session, not a headless call"
    binary_names = ("grok",)
    status_cmd = ["--version"]
    provider_name = "Grok"
    harness_name = "grok-cli"
    no_quota_reason = "Grok Build CLI exposes no machine-readable quota/reset endpoint"

    # Same billing surface the CLI's /usage reads:
    # GET https://cli-chat-proxy.grok.com/v1/billing?format=credits
    def _api_url(self, options: dict) -> str:
        return options.get("grok_usage_url") or "https://cli-chat-proxy.grok.com/v1/billing?format=credits"

    # ~/.grok/auth.json holds entries keyed "<issuer>::<client_id>" — including
    # non-grok sessions (e.g. `cursor::session`). Only auth.x.ai credentials
    # authenticate the billing API; picking the first entry 401s.
    _GROK_ISSUER = "auth.x.ai"
    _GROK_TOKEN_URL = "https://auth.x.ai/oauth2/token"

    def _api_token(self, options: dict) -> str | None:
        token = os.environ.get("GROK_API_KEY") or options.get("grok_api_key")
        if token:
            return token
        auth_file = Path(options.get("grok_auth_path") or "~/.grok/auth.json").expanduser()
        try:
            entries = json.loads(auth_file.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return None
        for key, entry in entries.items():
            if not isinstance(entry, dict) or not isinstance(entry.get("key"), str) or not entry["key"]:
                continue
            if self._GROK_ISSUER not in str(key) and self._GROK_ISSUER not in str(entry.get("oidc_issuer")):
                continue
            try:
                expires = datetime.fromisoformat(str(entry.get("expires_at", "")).replace("Z", "+00:00"))
            except ValueError:
                expires = None
            if expires is None or expires > datetime.now(UTC) + timedelta(seconds=60):
                return entry["key"]
            return self._refresh_grok_token(auth_file, entries, key, entry, options)
        return None

    def _refresh_grok_token(self, path: Path, entries: dict, entry_key: str, entry: dict, options: dict) -> str | None:
        refresh = entry.get("refresh_token")
        client_id = entry.get("oidc_client_id") or str(entry_key).split("::")[-1]
        if not isinstance(refresh, str) or not refresh or not client_id:
            return entry["key"]  # let the API 401 report the real expired state
        try:
            body = urllib.parse.urlencode(
                {"grant_type": "refresh_token", "refresh_token": refresh, "client_id": client_id}
            ).encode()
            req = urllib.request.Request(self._GROK_TOKEN_URL, data=body, method="POST")
            with urllib.request.urlopen(req, timeout=_float_option(options, "timeout", 10)) as resp:
                payload = json.loads(resp.read().decode("utf-8"))
        except Exception as exc:
            log.warning("%s token refresh failed: %s", self.name, exc)
            return entry["key"]
        token = payload.get("access_token")
        if not isinstance(token, str) or not token:
            return entry["key"]
        entry["key"] = token
        if isinstance(payload.get("refresh_token"), str):
            entry["refresh_token"] = payload["refresh_token"]
        entry["expires_at"] = (
            datetime.now(UTC) + timedelta(seconds=float(payload.get("expires_in", 21600)))
        ).isoformat()
        try:
            path.write_text(json.dumps(entries, indent=2), encoding="utf-8")
        except OSError as exc:
            log.warning("%s could not persist refreshed token: %s", self.name, exc)
        return token

    def _api_map(self, payload, options: dict):
        config = (payload or {}).get("config") or {}
        percent = config.get("creditUsagePercent")
        if not isinstance(percent, (int, float)):
            return None
        period = config.get("currentPeriod") or {}
        duration = "P7D" if "WEEKLY" in str(period.get("type", "")) else "P1M"
        exhausted = float(percent) >= 100.0

        def _val(block):
            return block.get("val") if isinstance(block, dict) else None

        obs = [
            _quota_window_obs(
                options,
                self.name,
                duration=duration,
                limit_kind="credit_pool",
                used=float(percent),
                limit=100.0,
                reset_at=_clean_reset_at(period.get("end")),
                extra_facts={
                    "period_start": period.get("start"),
                    "period_type": period.get("type"),
                    "prepaid_balance": _val(config.get("prepaidBalance")),
                    "on_demand_cap": _val(config.get("onDemandCap")),
                    "on_demand_used": _val(config.get("onDemandUsed")),
                    "top_up_method": config.get("topUpMethod"),
                    "billing_period_start": config.get("billingPeriodStart"),
                    "billing_period_end": config.get("billingPeriodEnd"),
                    "is_unified_billing_user": config.get("isUnifiedBillingUser"),
                    "product_usage": {
                        p["product"]: p["usagePercent"]
                        for p in (config.get("productUsage") or [])
                        if isinstance(p, dict)
                        and isinstance(p.get("product"), str)
                        and isinstance(p.get("usagePercent"), (int, float))
                    }
                    or None,
                },
            )
        ]
        state, reason = _derived_seat_state(exhausted, "Grok")
        obs.append(_seat_state_obs(options, self.name, state, reason, {"reset_at": _binding_reset(obs)}))
        return obs

    # `grok usage` prints the plan quota (monthly window) as text — a
    # different quota axis than the billing API's weekly credit pool, so
    # both surfaces are collected and merged (isUnifiedBillingUser means the
    # pool and the plan still resolve separately today).
    def _cli_quota(self, options: dict):
        # collect() falls back to super().collect() when both quota surfaces
        # are empty — that cascade calls this hook again, so memoize to avoid
        # spawning `grok usage` (and its ~20s daemon start) twice per cycle.
        if getattr(self, "_cli_quota_attempted", False):
            return self._cli_quota_result
        self._cli_quota_attempted = True
        self._cli_quota_result = self._cli_quota_run(options)
        return self._cli_quota_result

    def _cli_quota_run(self, options: dict):
        recorded = options.get("grok_usage_probe_cli_recorded_response")
        if recorded:
            return _plan_usage_observations(
                Path(recorded).read_text(encoding="utf-8"), options, self.name, self.provider_name
            )
        commands = []
        binary = self._find_binary(options)
        if binary:
            commands.append([binary, "usage"])
        commands.append(["grok-build", "usage"])
        # the plan read starts the agent-host daemon on demand (~15-20s cold)
        timeout = max(_float_option(options, "timeout", 10), 25)
        for cmd in commands:
            try:
                proc = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
            except (OSError, subprocess.TimeoutExpired):
                continue
            if proc.returncode != 0:
                continue
            obs = _plan_usage_observations(proc.stdout, options, self.name, self.provider_name)
            if obs:
                return obs
        return None

    def collect(self, options: dict) -> ProbeResult:
        started = time.monotonic()
        self._cli_quota_attempted = False
        base = self.name.replace("-", "_")
        status_fixture = options.get(base + "_recorded_response") or options.get("probe_recorded_response")
        api_fixture = options.get(base + "_api_recorded_response")
        cli_fixture = options.get(base + "_cli_recorded_response")
        api_obs = None
        if not status_fixture or api_fixture:
            try:
                api_obs = self._api_quota(options)
            except ApiAuthError as exc:
                obs = _seat_state_obs(options, self.name, "expired", str(exc))
                return ProbeResult([obs], "ok", None, "api-quota", elapsed_ms(started))
            except Exception as exc:
                if api_fixture:
                    return ProbeResult(
                        [failure_observation(options, self.name, "provider_error", redact_text(str(exc)))],
                        "error",
                        "provider_error",
                        redact_text(str(exc)),
                        elapsed_ms(started),
                    )
                log.warning("%s api quota path failed; trying cli usage: %s", self.name, exc)
        cli_obs = None
        if not status_fixture or cli_fixture:
            try:
                cli_obs = self._cli_quota(options)
            except Exception as exc:
                log.warning("%s cli usage path failed: %s", self.name, exc)
        windows = []
        methods = []
        for source, method in ((api_obs, "api-quota"), (cli_obs, "cli-quota")):
            found = [obs for obs in source or [] if (obs.get("signal") or {}).get("type") == "quota_usage"]
            if found:
                windows.extend(found)
                methods.append(method)
        if not windows:
            return super().collect(options)
        spent = sorted(
            {
                str(obs["signal"]["facts"].get("limit_kind") or "quota")
                for obs in windows
                if (obs["signal"]["facts"].get("remaining") or 0) <= 0
                or (
                    (obs["signal"]["facts"].get("limit") or 0) > 0
                    and obs["signal"]["facts"].get("used", 0) >= obs["signal"]["facts"]["limit"]
                )
            }
        )
        exhausted = bool(spent)
        reason = (
            f"Grok quota window exhausted ({', '.join(spent)})"
            if exhausted
            else "Grok plan and credit-pool quota within limits (usage + billing API)"
        )
        windows.append(
            _seat_state_obs(
                options,
                self.name,
                "exhausted" if exhausted else "available",
                reason,
                {"reset_at": _binding_reset(windows)},
            )
        )
        return ProbeResult(windows, "ok", None, "+".join(methods), elapsed_ms(started))


class ClineUsageProbe(ApiQuotaCliProbe):
    name = "cline-usage-probe"
    canary_unsupported_reason = "cline exposes no documented headless prompt mode"
    binary_names = ("cline",)
    status_cmd = ["--version"]
    provider_name = "Cline"
    harness_name = "cline-cli"
    no_quota_reason = "Cline CLI exposes no machine-readable quota/reset endpoint"

    # Cline Account API: api.cline.bot/api/v1/users/{id}/balance + /users/me/plan.
    # Token: the CLI's stored WorkOS bearer or CLINE_API_KEY / cline_auth_token.
    # Access tokens live ~60min; auth carries a rotating refreshToken — refresh
    # via the CLI's own grant (POST api.workos.com/user_management/authenticate,
    # cline's public WorkOS client id) and persist the rotated pair.
    _CLINE_WORKOS_CLIENT_ID = "client_01K3A541FN8TA3EPPHTD2325AR"
    _CLINE_TOKEN_URL = "https://api.workos.com/user_management/authenticate"

    def _api_token(self, options: dict) -> str | None:
        token = os.environ.get("CLINE_API_KEY") or options.get("cline_auth_token")
        if token:
            return token
        settings = Path(options.get("cline_settings_path") or "~/.cline/data/settings/providers.json").expanduser()
        try:
            data = json.loads(settings.read_text(encoding="utf-8"))
            auth = data["providers"]["cline"]["settings"]["auth"]
            token = auth.get("accessToken")
            if not isinstance(token, str) or not token:
                return None
            expires_at = auth.get("expiresAt")
            if isinstance(expires_at, (int, float)) and expires_at > time.time() * 1000 + 60_000:
                return token
            return self._refresh_cline_token(settings, data, token, options)
        except (OSError, ValueError, KeyError):
            return None

    def _refresh_cline_token(self, path: Path, data: dict, stale_token: str, options: dict) -> str | None:
        auth = data["providers"]["cline"]["settings"]["auth"]
        refresh = auth.get("refreshToken")
        if not isinstance(refresh, str) or not refresh:
            return stale_token  # let the API 401 report the real expired state
        try:
            body = urllib.parse.urlencode(
                {
                    "grant_type": "refresh_token",
                    "refresh_token": refresh,
                    "client_id": self._CLINE_WORKOS_CLIENT_ID,
                }
            ).encode()
            req = urllib.request.Request(self._CLINE_TOKEN_URL, data=body, method="POST")
            with urllib.request.urlopen(req, timeout=_float_option(options, "timeout", 10)) as resp:
                payload = json.loads(resp.read().decode("utf-8"))
        except Exception as exc:
            log.warning("%s token refresh failed: %s", self.name, exc)
            return stale_token
        token = payload.get("access_token")
        if not isinstance(token, str) or not token:
            return stale_token
        # the account API expects `Bearer workos:<jwt>` — the prefix is part
        # of the CLI's stored credential convention, keep it.
        token = token if token.startswith("workos:") else f"workos:{token}"
        auth["accessToken"] = token
        if isinstance(payload.get("refresh_token"), str):
            auth["refreshToken"] = payload["refresh_token"]
        # no expires_in in the response — the JWT's own exp claim is the truth
        try:
            claims = json.loads(base64.urlsafe_b64decode(token.split(".")[1] + "=="))
            auth["expiresAt"] = int(claims["exp"]) * 1000
        except Exception:
            auth.pop("expiresAt", None)
        try:
            path.write_text(json.dumps(data, indent=2), encoding="utf-8")
        except OSError as exc:
            log.warning("%s could not persist refreshed token: %s", self.name, exc)
        return token

    def _api_base(self, options: dict) -> str:
        return options.get("cline_api_base") or "https://api.cline.bot/api/v1"

    def _api_fetch_live(self, options: dict):
        token = self._api_token(options)
        if not token:
            return None
        base, timeout = self._api_base(options), _float_option(options, "timeout", 10)
        me = _api_get_json(f"{base}/users/me", token, timeout).get("data") or {}
        payload = {"me": me}
        uid = me.get("id") or me.get("uid")
        if uid:
            try:
                payload["balance"] = _api_get_json(f"{base}/users/{uid}/balance", token, timeout).get("data")
            except (ValueError, ApiAuthError):
                payload["balance"] = None
        try:
            payload["plan"] = _api_get_json(f"{base}/users/me/plan", token, timeout).get("data")
        except (ValueError, ApiAuthError):
            payload["plan"] = None
        return self._api_map(payload, options)

    def _api_map(self, payload, options: dict):
        balance = (payload or {}).get("balance") or {}
        plan = (payload or {}).get("plan") or {}
        obs = []
        exhausted = False
        plan_obj = plan.get("plan") if isinstance(plan.get("plan"), dict) else {}
        period_end = plan.get("currentPeriodEnd") if isinstance(plan, dict) else None
        amount = _cline_usd(balance.get("balance") if isinstance(balance, dict) else None)
        if amount is None and isinstance(balance, dict):
            amount = _cline_usd(balance.get("creditBalanceMicrocents", balance.get("credit_balance")))
        if isinstance(amount, (int, float)):
            entitlements = plan_obj.get("entitlements") if isinstance(plan_obj.get("entitlements"), dict) else {}
            cline_pass = entitlements.get("cline_pass") if isinstance(entitlements.get("cline_pass"), dict) else {}
            caps = cline_pass.get("inferenceCapThreshold")
            obs.append(
                _quota_window_obs(
                    options,
                    self.name,
                    duration="P1M",
                    limit_kind="credit_balance",
                    used=0.0,
                    limit=float(amount),
                    reset_at=period_end,
                    unit="usd",
                    extra_facts={
                        "plan_name": plan_obj.get("displayName") or plan_obj.get("name"),
                        "plan_interval": plan_obj.get("interval"),
                        "period_start": plan.get("currentPeriodStart"),
                        "inference_caps_usd": {
                            "PT5H": _cline_usd(caps.get("last5HoursUsageCostUSDPerUser")),
                            "P7D": _cline_usd(caps.get("last7daysUsageCostUSDPerUser")),
                            "P30D": _cline_usd(caps.get("last30daysUsageCostUSDPerUser")),
                        }
                        if isinstance(caps, dict)
                        else None,
                        "refund_cap": _cline_usd(cline_pass.get("refundCap")),
                    },
                )
            )
            exhausted = amount <= 0.0
        if not obs and not period_end:
            return None
        state, reason = _derived_seat_state(exhausted, "Cline")
        obs.append(_seat_state_obs(options, self.name, state, reason, {"reset_at": _binding_reset(obs)}))
        return obs


class OpenCodeUsageProbe(ApiQuotaCliProbe):
    name = "opencode-usage-probe"
    canary_args = ("run",)
    binary_names = ("opencode",)
    status_cmd = ["--version"]
    provider_name = "OpenCode"
    harness_name = "opencode"
    no_quota_reason = "OpenCode CLI exposes local stats but no subscription quota/reset endpoint"

    # Official subscription quota endpoint (opencode #16513):
    # GET https://opencode.ai/zen/go/v1/usage — rolling/weekly/monthly windows.
    def _api_url(self, options: dict) -> str:
        return options.get("opencode_usage_url") or "https://opencode.ai/zen/go/v1/usage"

    def _api_token(self, options: dict) -> str | None:
        token = os.environ.get("OPENCODE_API_KEY") or options.get("opencode_api_key")
        if token:
            return token
        db = Path("~/.local/share/opencode/opencode.db").expanduser()
        if not db.is_file():
            return None
        try:
            import sqlite3

            row = (
                sqlite3.connect(str(db))
                .execute("SELECT value FROM credential WHERE active=1 ORDER BY time_updated DESC LIMIT 1")
                .fetchone()
            )
            if not row:
                return None
            value = json.loads(row[0])
            return value.get("access") or value.get("refresh")
        except (OSError, ValueError, KeyError, sqlite3.Error):
            return None

    def _api_map(self, payload, options: dict):
        usage = (payload or {}).get("usage") or {}
        obs = []
        exhausted = False
        for key, duration, limit_kind in [
            ("rolling", "PT5H", "five_hour"),
            ("weekly", "P7D", "weekly"),
            ("monthly", "P1M", "monthly"),
        ]:
            window = usage.get(key)
            if not isinstance(window, dict):
                continue
            percent = window.get("percent")
            if not isinstance(percent, (int, float)):
                continue
            obs.append(
                _quota_window_obs(
                    options,
                    self.name,
                    duration=duration,
                    limit_kind=limit_kind,
                    used=float(percent),
                    limit=100.0,
                    reset_at=_clean_reset_at(window.get("resetsAt")),
                    extra_facts={"window_status": window.get("status")},
                )
            )
            if window.get("status") == "rate-limited" or float(percent) >= 100.0:
                exhausted = True
        if not obs:
            return None
        state, reason = _derived_seat_state(exhausted, "OpenCode")
        obs.append(_seat_state_obs(options, self.name, state, reason, {"reset_at": _binding_reset(obs)}))
        return obs


class KiloUsageProbe(CliStatusProbe):
    name = "kilo-usage-probe"
    canary_args = ("run",)
    binary_names = ("kilo", "kilocode")
    status_cmd = ["auth", "list"]
    provider_name = "Kilo"
    harness_name = "kilo"
    no_quota_reason = "Kilo CLI exposes credential status but no machine-readable quota/reset endpoint"

    def _parse_status(self, stdout: str, stderr: str, returncode: int) -> dict:
        if returncode != 0:
            return super()._parse_status(stdout, stderr, returncode)
        match = re.search(r"(\d+)\s+credential", f"{stdout}\n{stderr}")
        if match:
            if int(match.group(1)) > 0:
                return {"state": "unknown", "reason": self.no_quota_reason}
            return {"state": "expired", "reason": "Kilo CLI has no configured credentials"}
        return {"state": "unknown", "reason": self.no_quota_reason}


class PerplexityUsageProbe(CliStatusProbe):
    name = "perplexity-usage-probe"
    canary_args = ("search", "web", "{prompt}", "-n", "1")
    canary_billing = True
    binary_names = ("pplx",)
    status_cmd = ["--version"]
    provider_name = "Perplexity"
    harness_name = "pplx"
    no_quota_reason = "pplx CLI exposes no machine-readable quota/reset endpoint"

    def _parse_status(self, stdout: str, stderr: str, returncode: int) -> dict:
        parsed = super()._parse_status(stdout, stderr, returncode)
        if returncode != 0:
            return parsed
        # pplx has no auth-status subcommand and `search` bills API calls, so
        # auth state comes from the credential surface the CLI itself reads.
        creds = Path(os.environ.get("XDG_CONFIG_HOME", "~/.config")).expanduser() / "perplexity" / "credentials.json"
        if os.environ.get("PERPLEXITY_API_KEY") or creds.is_file():
            return {"state": "unknown", "reason": self.no_quota_reason}
        return {
            "state": "expired",
            "reason": "Perplexity CLI is not authenticated (no PERPLEXITY_API_KEY or stored key)",
        }


class AntigravityConfigurationError(ValueError):
    pass


def find_agy_binary(options: dict) -> str | None:
    explicit = options.get("agy_bin")
    if explicit:
        path = Path(explicit).expanduser()
        return str(path) if path.is_file() and os.access(path, os.X_OK) else None
    for name in ("agy", "antigravity"):
        found = shutil.which(name)
        if found:
            return found
    for candidate in [Path("~/.local/bin/agy").expanduser(), Path("/usr/local/bin/agy")]:
        if candidate.is_file() and os.access(candidate, os.X_OK):
            return str(candidate)
    return None


def agy_window_shape(window: str | None) -> tuple[str, str | None]:
    if window == "weekly":
        return "weekly", "P7D"
    if window in {"5h", "five_hour", "5-hour"}:
        return "rolling", "PT5H"
    if isinstance(window, str) and window:
        return "unknown", None
    return "unknown", None


class AntigravityUsageProbe(Probe):
    name = "antigravity-usage-probe"
    canary_args = ("-p",)

    def canary_binary(self, options: dict) -> str | None:
        return find_agy_binary(options)

    version = "0.1.0"

    def discover(self, options: dict) -> dict:
        if options.get("agy_recorded_response"):
            available = Path(options["agy_recorded_response"]).is_file()
            return {"available": available, "detail": "recorded response fixture"}
        binary = find_agy_binary(options)
        if not binary:
            return {"available": False, "detail": "agy CLI not found"}
        return {"available": True, "detail": f"binary={binary}"}

    def collect(self, options: dict) -> ProbeResult:
        started = time.monotonic()
        try:
            if options.get("agy_recorded_response"):
                payload = json.loads(Path(options["agy_recorded_response"]).read_text(encoding="utf-8"))
                method = "recorded-response"
            else:
                payload = self._fetch_live(options)
                method = "agy-usage-json"
            observations = self._map_payload(payload, options)
            return ProbeResult(observations, "ok", None, method, elapsed_ms(started))
        except AntigravityConfigurationError as exc:
            return ProbeResult(
                [failure_observation(options, self.name, "misconfigured", str(exc))],
                "error",
                "misconfigured",
                str(exc),
                elapsed_ms(started),
            )
        except subprocess.TimeoutExpired as exc:
            return ProbeResult(
                [failure_observation(options, self.name, "aborted_or_timeout", str(exc))],
                "error",
                "aborted_or_timeout",
                str(exc),
                elapsed_ms(started),
            )
        except (OSError, ValueError, json.JSONDecodeError) as exc:
            return ProbeResult(
                [failure_observation(options, self.name, "provider_error", redact_text(str(exc)))],
                "error",
                "provider_error",
                redact_text(str(exc)),
                elapsed_ms(started),
            )

    def _fetch_live(self, options: dict) -> dict:
        binary = find_agy_binary(options)
        if not binary:
            raise AntigravityConfigurationError("Antigravity/agy CLI not found")
        result = subprocess.run(
            [binary, "usage", "--json"],
            text=True,
            capture_output=True,
            timeout=_float_option(options, "timeout", 10),
            env=os.environ.copy(),
            check=False,
        )
        combined = f"{result.stdout}\n{result.stderr}".strip()
        if result.returncode != 0:
            if re.search(r"not logged in|login required|unauthorized|authentication|sign in", combined, re.IGNORECASE):
                raise ValueError("agy is not logged in")
            raise ValueError(f"agy usage --json failed with exit {result.returncode}")
        try:
            return json.loads(result.stdout)
        except json.JSONDecodeError as exc:
            raise ValueError("agy usage returned invalid JSON") from exc

    def _map_payload(self, payload: dict, options: dict) -> list[dict]:
        if not isinstance(payload, dict):
            raise ValueError("agy usage response is not an object")
        command = payload.get("command") if isinstance(payload.get("command"), dict) else {}
        data = command.get("data") if isinstance(command.get("data"), dict) else {}
        groups = data.get("groups")
        if not isinstance(groups, list) or not groups:
            raise ValueError("agy usage response did not contain quota groups")
        observations = []
        for group in groups:
            if not isinstance(group, dict):
                continue
            group_name = group.get("name") if isinstance(group.get("name"), str) else None
            buckets = group.get("buckets")
            if not isinstance(buckets, list):
                continue
            for bucket in buckets:
                if not isinstance(bucket, dict):
                    continue
                disabled = bucket.get("disabled") is True
                remaining = bucket.get("remaining_fraction")
                if not disabled and (not isinstance(remaining, (int, float)) or isinstance(remaining, bool)):
                    continue
                if disabled:
                    # A disabled bucket is a real signal ("5h limit does not
                    # apply — weekly hit"), not an absence of one. Journal it
                    # under the same window key with null usage so it supersedes
                    # the last live reading and derives `unknown` rather than
                    # leaving a stale `available` ghost.
                    used = None
                    limit = None
                    remaining_out = None
                else:
                    used = max(0.0, min(100.0, round((1.0 - float(remaining)) * 100.0, 6)))
                    limit = 100.0
                    remaining_out = round(100.0 - used, 3)
                window_kind, duration = agy_window_shape(bucket.get("window"))
                reset_at = _clean_reset_at(bucket.get("reset_time"))
                facts = {
                    "used": used,
                    "limit": limit,
                    "remaining": remaining_out,
                    "reset_at": reset_at,
                    "disabled": disabled or None,
                    "limit_kind": bucket.get("id") or bucket.get("name") or group_name,
                    "group": group_name,
                    "bucket": bucket.get("name") if isinstance(bucket.get("name"), str) else None,
                    "bucket_description": bucket.get("description")
                    if isinstance(bucket.get("description"), str)
                    else None,
                    "group_description": group.get("description")
                    if isinstance(group.get("description"), str)
                    else None,
                    "remaining_fraction": float(remaining)
                    if isinstance(remaining, (int, float)) and not isinstance(remaining, bool)
                    else None,
                }
                observations.append(
                    base_observation(
                        options,
                        {
                            "type": "quota_usage",
                            "unit": "percent",
                            "window": {"kind": window_kind, "duration": duration},
                            "facts": facts,
                        },
                        "probe",
                        self.name,
                    )
                )
        if observations:
            return observations
        return [
            base_observation(
                options,
                {
                    "type": "seat_state",
                    "unit": None,
                    "window": None,
                    "facts": {
                        "state": "unknown",
                        "reset_at": None,
                        "reason": "agy usage returned no usable quota buckets",
                    },
                },
                "probe",
                self.name,
            )
        ]


LOCAL_COMPUTE_FACT_KEYS = (
    "free_vram_bytes",
    "total_vram_bytes",
    "gpu_util",
    "cpu_load",
    "free_mem_bytes",
    "total_mem_bytes",
)
MIB = 1024 * 1024


def _local_number(value):
    if isinstance(value, bool):
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    if number < 0:
        return None
    return int(number) if number.is_integer() else number


def read_nvidia_smi(binary: str, timeout: float) -> dict:
    """Sum free/total VRAM across GPUs, report peak utilization (percent)."""
    completed = subprocess.run(
        [binary, "--query-gpu=memory.free,memory.total,utilization.gpu", "--format=csv,noheader,nounits"],
        capture_output=True,
        text=True,
        timeout=timeout,
        check=False,
    )
    if completed.returncode != 0:
        raise ValueError(f"nvidia-smi exited {completed.returncode}: {completed.stderr.strip()[:200]}")
    free = total = 0.0
    util = None
    gpus = 0
    for line in completed.stdout.splitlines():
        parts = [part.strip() for part in line.split(",")]
        if len(parts) < 3:
            continue
        free_mib, total_mib, gpu_util = (_local_number(part) for part in parts[:3])
        if free_mib is None or total_mib is None:
            continue
        gpus += 1
        free += free_mib * MIB
        total += total_mib * MIB
        if gpu_util is not None:
            util = gpu_util if util is None else max(util, gpu_util)
    if not gpus:
        raise ValueError("nvidia-smi reported no GPUs")
    return {"free_vram_bytes": int(free), "total_vram_bytes": int(total), "gpu_util": util, "gpu_count": gpus}


def read_meminfo(path: str = "/proc/meminfo") -> dict:
    values = {}
    with open(path, encoding="utf-8") as handle:
        for line in handle:
            name, _, rest = line.partition(":")
            fields = rest.split()
            if fields and name in {"MemAvailable", "MemTotal"}:
                values[name] = int(fields[0]) * 1024
    return {"free_mem_bytes": values.get("MemAvailable"), "total_mem_bytes": values.get("MemTotal")}


class LocalComputeProbe(Probe):
    """Node-local GPU/CPU headroom as allocatable capacity (gh-157).

    Emits one `local_compute` observation per cycle bound to the configured
    seat and its `node`. Unmeasurable resources are null (cold-start honesty),
    never zero or free. Declared floors (`min_free_vram_bytes`,
    `min_free_mem_bytes`) — the footprint of the model the seat serves — ride
    along in facts so derivation can mark the seat exhausted below them.
    """

    name = "local-compute-probe"
    version = "0.1.0"
    canary_unsupported_reason = "local compute is measured, not called; no functional canary"

    def _nvidia_smi(self, options: dict) -> str | None:
        explicit = options.get("nvidia_smi_bin")
        if explicit:
            path = Path(explicit).expanduser()
            return str(path) if path.is_file() and os.access(path, os.X_OK) else None
        return shutil.which("nvidia-smi")

    def discover(self, options: dict) -> dict:
        recorded = options.get("local_compute_recorded_response")
        if recorded:
            return {"available": Path(recorded).is_file(), "detail": "recorded response fixture"}
        if not options.get("node"):
            return {"available": False, "detail": "local compute seat must be bound to a node"}
        meminfo = Path(options.get("meminfo_path") or "/proc/meminfo")
        smi = self._nvidia_smi(options)
        available = meminfo.is_file() or smi is not None
        return {"available": available, "detail": f"nvidia_smi={smi or 'absent'} meminfo={meminfo.is_file()}"}

    def _measure(self, options: dict) -> tuple[dict, str]:
        recorded = options.get("local_compute_recorded_response")
        if recorded:
            payload = json.loads(Path(recorded).read_text(encoding="utf-8"))
            if not isinstance(payload, dict):
                raise ValueError("recorded local compute response must be an object")
            return payload, "recorded-response"
        facts: dict = {}
        methods = []
        smi = self._nvidia_smi(options)
        if smi:
            try:
                facts.update(read_nvidia_smi(smi, _float_option(options, "timeout", 10)))
                methods.append("nvidia-smi")
            except (OSError, ValueError, subprocess.SubprocessError) as exc:
                log.warning("local-compute nvidia-smi unavailable: %s", exc)
        try:
            facts.update(read_meminfo(options.get("meminfo_path") or "/proc/meminfo"))
            methods.append("meminfo")
        except OSError as exc:
            log.warning("local-compute meminfo unavailable: %s", exc)
        try:
            facts["cpu_load"] = os.getloadavg()[0]
            facts["cpu_count"] = os.cpu_count()
            methods.append("loadavg")
        except OSError:
            pass
        return facts, "+".join(methods) or "none"

    def collect(self, options: dict) -> ProbeResult:
        started = time.monotonic()
        try:
            raw, method = self._measure(options)
        except (OSError, ValueError) as exc:
            return ProbeResult(
                [failure_observation(options, self.name, "misconfigured", str(exc))],
                "error",
                "misconfigured",
                str(exc),
                elapsed_ms(started),
            )
        facts = {key: _local_number(raw.get(key)) for key in LOCAL_COMPUTE_FACT_KEYS}
        for key in ("gpu_count", "cpu_count"):
            if raw.get(key) is not None:
                facts[key] = raw[key]
        for key in ("min_free_vram_bytes", "min_free_mem_bytes"):
            floor = _local_number(options.get(key, raw.get(key)))
            if floor is not None:
                facts[key] = floor
        facts["reset_at"] = None
        if all(facts[key] is None for key in ("free_vram_bytes", "free_mem_bytes")):
            log.warning("local-compute probe measured no VRAM or memory headroom on node %s", options.get("node"))
        observation = base_observation(
            options,
            {"type": "local_compute", "unit": "bytes", "window": None, "facts": facts},
            "probe",
            self.name,
        )
        return ProbeResult([observation], "ok", None, method, elapsed_ms(started))


class AuthError(ValueError):
    pass


def is_timeout(exc: BaseException) -> bool:
    if isinstance(exc, (TimeoutError, socket.timeout)):
        return True
    reason = getattr(exc, "reason", None)
    return isinstance(reason, (TimeoutError, socket.timeout)) or "timed out" in str(reason).lower()


def elapsed_ms(started: float) -> int:
    return int((time.monotonic() - started) * 1000)


# The probe registry is generated from metewright/agents.json (gh-65): a manifest
# entry naming a missing class fails loudly here at import time.
PROBES = {name: globals()[class_name] for name, class_name in PROBE_CLASSES.items()}


def health_observation(options: dict, probe: Probe, result: ProbeResult) -> dict:
    return base_observation(
        options,
        {
            "type": "collector_health",
            "unit": None,
            "window": None,
            "facts": {
                "probe": probe.name,
                "probe_version": probe.version,
                "status": result.status,
                "error_class": result.error_class,
                "cost_class": probe.cost_class,
                "support_class": support_summary(probe.name)["decision_class"],
                "support_verified_at": support_summary(probe.name)["verified_at"],
                "duration_ms": result.duration_ms,
                "detail": result.detail[:300],
            },
        },
        "probe",
        probe.name,
    )
