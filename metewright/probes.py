import hashlib
import json
import socket
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path

from metewright.reset_times import extract_reset_at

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

    def discover(self, options: dict) -> dict:
        return {"available": True, "detail": "no discovery requirements"}

    def collect(self, options: dict) -> ProbeResult:
        raise NotImplementedError


def base_observation(options: dict, signal: dict, provenance_kind: str, source: str) -> dict:
    observed_at = options.get("observed_at") or utc_now()
    key_material = json.dumps(
        {
            "source": source,
            "provider": options["provider"],
            "account": options["account"],
            "seat": options["seat"],
            "observed_at": observed_at,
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
            "provider": options["provider"],
            "account": options["account"],
            "seat": options["seat"],
            "observer": {"node": options.get("node"), "harness": options.get("harness")},
        },
        "provenance": {"kind": provenance_kind, "source": source},
        "observed_at": observed_at,
        "stale_after": iso_after(int(options.get("stale_seconds", 900))),
        "signal": signal,
    }


def failure_observation(options: dict, source: str, failure_class: str, detail: str) -> dict:
    extracted_reset = extract_reset_at(detail)
    facts = {"class": failure_class, "reset_at": None, "redacted_excerpt": detail[:300]}
    if extracted_reset is not None:
        facts["reset_at"] = extracted_reset["reset_at"]
        facts["reset_at_extraction"] = {
            "confidence": extracted_reset["confidence"],
            "provenance": extracted_reset["provenance"],
        }
    return base_observation(
        options,
        {
            "type": "failure_observation",
            "unit": None,
            "window": None,
            "facts": facts,
        },
        "probe",
        source,
    )


class FixtureProbe(Probe):
    name = "fixture"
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
    version = "0.1.0"

    def discover(self, options: dict) -> dict:
        if options.get("claude_recorded_response"):
            available = Path(options["claude_recorded_response"]).is_file()
            return {"available": available, "detail": "recorded response fixture"}
        config_dir = Path(options.get("claude_config_dir", "~/.claude")).expanduser()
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
        config_dir = Path(options.get("claude_config_dir", "~/.claude")).expanduser()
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
        usage_url = options.get("claude_usage_url", CLAUDE_USAGE_URL)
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
        with urllib.request.urlopen(request, timeout=float(options.get("timeout", 10))) as response:
            return json.loads(response.read().decode("utf-8"))

    def _map_payload(self, payload: dict, options: dict) -> list[dict]:
        windows = []
        for item in payload.get("limits", []) if isinstance(payload.get("limits"), list) else []:
            kind = item.get("kind")
            percent = item.get("percent", item.get("utilization"))
            reset_at = item.get("resets_at") or item.get("reset_at")
            duration = {
                "session": "PT5H",
                "five_hour": "PT5H",
                "weekly_all": "P7D",
                "seven_day": "P7D",
                "weekly_scoped": "P7D",
            }.get(kind)
            if duration and isinstance(percent, (int, float)):
                scope = item.get("scope") or {}
                model = scope.get("model") or {}
                windows.append((kind, percent, reset_at, duration, model.get("display_name")))
        for key, kind, duration in [("five_hour", "session", "PT5H"), ("seven_day", "weekly_all", "P7D")]:
            item = payload.get(key)
            if isinstance(item, dict):
                percent = item.get("utilization", item.get("percent"))
                reset_at = item.get("resets_at") or item.get("reset_at")
                if isinstance(percent, (int, float)):
                    windows.append((kind, percent, reset_at, duration, None))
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
        for kind, percent, reset_at, duration, model in deduped:
            facts = {"used": float(percent), "limit": 100.0, "reset_at": reset_at, "limit_kind": kind}
            if model:
                facts["model"] = model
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
        return observations


class AuthError(ValueError):
    pass


def is_timeout(exc: BaseException) -> bool:
    if isinstance(exc, (TimeoutError, socket.timeout)):
        return True
    reason = getattr(exc, "reason", None)
    return isinstance(reason, (TimeoutError, socket.timeout)) or "timed out" in str(reason).lower()


def elapsed_ms(started: float) -> int:
    return int((time.monotonic() - started) * 1000)


PROBES = {"fixture": FixtureProbe, "claude-code-usage-probe": ClaudeCodeUsageProbe}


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
                "duration_ms": result.duration_ms,
                "detail": result.detail[:300],
            },
        },
        "probe",
        probe.name,
    )
