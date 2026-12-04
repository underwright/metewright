import hashlib
import json
import os
import re
import shutil
import socket
import subprocess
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
        "stale_after": options.get("stale_after") or iso_after(int(options.get("stale_seconds", 900))),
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


MUSE_MINIMUM_USAGE_VERSION = (1, 4, 13)


def parse_semver(value: str) -> tuple[int, int, int] | None:
    match = re.search(r"(\d+)\.(\d+)\.(\d+)", value)
    if not match:
        return None
    return tuple(int(part) for part in match.groups())


def iso_from_epoch_ms(value) -> str | None:
    if not isinstance(value, (int, float)) or value < 0:
        return None
    return datetime.fromtimestamp(value / 1000, UTC).isoformat(timespec="milliseconds").replace("+00:00", "Z")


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

    def discover(self, options: dict) -> dict:
        if options.get("muse_recorded_response"):
            available = Path(options["muse_recorded_response"]).is_file()
            return {"available": available, "detail": "recorded response fixture"}
        binary = find_muse_binary(options)
        if not binary:
            return {"available": False, "detail": "muse CLI not found"}
        supported, detail = muse_usage_supported(binary, float(options.get("timeout", 10)))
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
        supported, detail = muse_usage_supported(binary, float(options.get("timeout", 10)))
        if not supported:
            raise MuseConfigurationError(detail)
        result = subprocess.run(
            [binary, "usage", "--json"],
            text=True,
            capture_output=True,
            timeout=float(options.get("timeout", 10)),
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
                    as_of_ms + int(options.get("stale_seconds", 900)) * 1000
                )
        if allowance is None:
            reason = payload.get("reason") or "unknown"
            detail = f"Muse allowance unavailable: {reason}"
            if reason in {"api_key", "no_allowance", "no_subscription"}:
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


class AuthError(ValueError):
    pass


def is_timeout(exc: BaseException) -> bool:
    if isinstance(exc, (TimeoutError, socket.timeout)):
        return True
    reason = getattr(exc, "reason", None)
    return isinstance(reason, (TimeoutError, socket.timeout)) or "timed out" in str(reason).lower()


def elapsed_ms(started: float) -> int:
    return int((time.monotonic() - started) * 1000)


PROBES = {
    "fixture": FixtureProbe,
    "claude-code-usage-probe": ClaudeCodeUsageProbe,
    "muse-usage-probe": MuseUsageProbe,
}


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
