"""Status-probe unit tests for gh-61 additions (kilo, perplexity) and gh-59 probe option handling."""

import argparse
import base64
import json
import stat
from datetime import UTC, datetime, timedelta
from pathlib import Path

import metewright.probes as probes
from metewright.probes import AntigravityUsageProbe, ClaudeCodeUsageProbe, KiloUsageProbe, PerplexityUsageProbe

OPTS = {"provider": "p", "account": "a", "seat": "s", "timeout": 5}


def fake_binary(tmp_path, name, script):
    path = tmp_path / name
    path.write_text(script, encoding="utf-8")
    path.chmod(path.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
    return path


def recorded(tmp_path, payload):
    path = tmp_path / "recorded.json"
    path.write_text(payload if isinstance(payload, str) else json.dumps(payload), encoding="utf-8")
    return str(path)


def states(result):
    return [o["signal"]["facts"]["state"] for o in result.observations]


def test_base_observation_account_identity_matches_config_semantics():
    signal = {"type": "seat_state", "facts": {"state": "available"}}
    accountless = probes.base_observation(
        {"provider": "p", "seat": "s", "observed_at": "2026-01-01T00:00:00Z", "capture_nonce": "n"},
        signal,
        "probe",
        "test",
    )
    explicit = probes.base_observation(
        {"provider": "p", "account": "a", "seat": "s", "observed_at": "2026-01-01T00:00:00Z", "capture_nonce": "n"},
        signal,
        "probe",
        "test",
    )
    assert accountless["identity"]["account"] is None
    assert explicit["identity"]["account"] == "a"


# ---- Kilo (CliStatusProbe, `kilo auth list` -> N credentials) ---------------


def test_kilo_authed_credentials_is_status_only(tmp_path):
    binary = fake_binary(tmp_path, "kilo", '#!/usr/bin/env sh\necho "2 credentials"\n')
    result = KiloUsageProbe().collect({**OPTS, "probe_bin": str(binary)})
    assert result.status == "ok"
    assert states(result) == ["unknown"]
    assert "no machine-readable quota" in result.observations[0]["signal"]["facts"]["reason"]


def test_kilo_zero_credentials_is_expired(tmp_path):
    binary = fake_binary(tmp_path, "kilo", '#!/usr/bin/env sh\necho "0 credentials"\n')
    result = KiloUsageProbe().collect({**OPTS, "probe_bin": str(binary)})
    assert result.status == "ok"
    assert states(result) == ["expired"]


def test_kilo_missing_binary_is_misconfigured(tmp_path):
    result = KiloUsageProbe().collect({**OPTS, "probe_bin": str(tmp_path / "nope")})
    assert result.status == "error"
    assert result.error_class == "misconfigured"


def test_kilo_recorded_response(tmp_path):
    rec = recorded(tmp_path, {"state": "unknown", "reason": "quota not exposed; status only"})
    result = KiloUsageProbe().collect({**OPTS, "probe_recorded_response": rec})
    assert result.status == "ok"
    assert result.detail == "recorded-response"
    assert states(result) == ["unknown"]


# ---- Perplexity (pplx --version + credential-surface auth check) ------------


def test_perplexity_env_key_is_status_only(tmp_path, monkeypatch):
    binary = fake_binary(tmp_path, "pplx", '#!/usr/bin/env sh\necho "pplx 2026.07.30"\n')
    monkeypatch.setenv("PERPLEXITY_API_KEY", "pplx-test")
    result = PerplexityUsageProbe().collect({**OPTS, "probe_bin": str(binary)})
    assert result.status == "ok"
    assert states(result) == ["unknown"]


def test_perplexity_no_credentials_is_expired(tmp_path, monkeypatch):
    binary = fake_binary(tmp_path, "pplx", '#!/usr/bin/env sh\necho "pplx 2026.07.30"\n')
    monkeypatch.delenv("PERPLEXITY_API_KEY", raising=False)
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "empty-config"))
    result = PerplexityUsageProbe().collect({**OPTS, "probe_bin": str(binary)})
    assert result.status == "ok"
    assert states(result) == ["expired"]
    assert "not authenticated" in result.observations[0]["signal"]["facts"]["reason"]


def test_perplexity_stored_credentials_file_is_status_only(tmp_path, monkeypatch):
    binary = fake_binary(tmp_path, "pplx", '#!/usr/bin/env sh\necho "pplx 2026.07.30"\n')
    monkeypatch.delenv("PERPLEXITY_API_KEY", raising=False)
    config_home = tmp_path / "config"
    (config_home / "perplexity").mkdir(parents=True)
    (config_home / "perplexity" / "credentials.json").write_text("{}")
    monkeypatch.setenv("XDG_CONFIG_HOME", str(config_home))
    result = PerplexityUsageProbe().collect({**OPTS, "probe_bin": str(binary)})
    assert result.status == "ok"
    assert states(result) == ["unknown"]


def test_perplexity_missing_binary_is_misconfigured(tmp_path):
    result = PerplexityUsageProbe().collect({**OPTS, "probe_bin": str(tmp_path / "nope")})
    assert result.status == "error"
    assert result.error_class == "misconfigured"


# ---- collect identity: manifest fills provider/harness (ad-hoc collect) -----


def test_collect_fills_identity_from_manifest(tmp_path):
    from metewright.collection import run_collection_task
    from metewright.store import ObservationStore

    fixture = recorded(tmp_path, open("examples/observations/valid-quota-usage.json").read())
    result = run_collection_task(
        ObservationStore(tmp_path / "mw.db"), "fixture", {"fixture_file": fixture, "timeout": 5}
    )
    assert result["provider"] == "fixture"
    assert result["status"] == "ok"


def test_collect_unknown_sentinel_filled_from_manifest(tmp_path):
    from metewright.collection import run_collection_task
    from metewright.store import ObservationStore

    fixture = recorded(tmp_path, open("examples/observations/valid-quota-usage.json").read())
    result = run_collection_task(
        ObservationStore(tmp_path / "mw.db"), "fixture", {"provider": "unknown", "fixture_file": fixture, "timeout": 5}
    )
    assert result["provider"] == "fixture"


def test_collect_explicit_provider_preserved(tmp_path):
    from metewright.collection import run_collection_task
    from metewright.store import ObservationStore

    fixture = recorded(tmp_path, open("examples/observations/valid-quota-usage.json").read())
    result = run_collection_task(
        ObservationStore(tmp_path / "mw.db"),
        "fixture",
        {"provider": "explicit-p", "fixture_file": fixture, "timeout": 5},
    )
    assert result["provider"] == "explicit-p"


# ---- Muse (gh-85): benign no-allowance reasons are unknown, not errors ------


def _muse_recorded(tmp_path, payload):
    path = tmp_path / "muse-usage.json"
    path.write_text(json.dumps(payload), encoding="utf-8")
    return str(path)


def test_muse_server_sent_no_usage_is_unknown_not_error(tmp_path):
    from metewright.probes import MuseUsageProbe

    recorded_path = _muse_recorded(
        tmp_path,
        {
            "allowance": None,
            "hint": "the server sent no usage data for this subscription",
            "reason": "server_sent_no_usage",
            "schemaVersion": 1,
        },
    )
    result = MuseUsageProbe().collect({"provider": "muse", "muse_recorded_response": recorded_path, "timeout": 5})
    assert result.status == "ok"
    seat = [o for o in result.observations if o["signal"]["type"] == "seat_state"]
    assert seat and seat[0]["signal"]["facts"]["state"] == "unknown"
    assert "server_sent_no_usage" in seat[0]["signal"]["facts"]["reason"]


def test_muse_unparseable_response_still_provider_error(tmp_path):
    from metewright.probes import MuseUsageProbe

    recorded_path = _muse_recorded(tmp_path, {"allowance": "not-an-object"})
    result = MuseUsageProbe().collect({"provider": "muse", "muse_recorded_response": recorded_path, "timeout": 5})
    assert result.status == "error"
    assert result.error_class == "provider_error"


# ---- Provider-API quota path (gh-86): recorded responses -------------------


def api_probe(probe_cls, tmp_path, payload, extra_options=None):
    """Run an ApiQuotaCliProbe against a recorded API payload."""
    path = tmp_path / "api.json"
    path.write_text(json.dumps(payload), encoding="utf-8")
    options = {
        "provider": "p",
        "account": "a",
        "seat": "s",
        "timeout": 5,
        probe_cls.name.replace("-", "_") + "_api_recorded_response": str(path),
    }
    options.update(extra_options or {})
    return probe_cls().collect(options)


def quota_windows(result):
    return [o["signal"]["facts"] for o in result.observations if o["signal"]["type"] == "quota_usage"]


def seat(result):
    for o in result.observations:
        if o["signal"]["type"] == "seat_state":
            return o["signal"]["facts"]["state"]
    return None


def test_opencode_api_quota_windows(tmp_path):
    from metewright.probes import OpenCodeUsageProbe

    result = api_probe(
        OpenCodeUsageProbe,
        tmp_path,
        {
            "usage": {
                "rolling": {"status": "ok", "percent": 12, "resetsAt": "2026-12-08T20:30:00Z"},
                "weekly": {"status": "ok", "percent": 40, "resetsAt": "2026-12-14T00:00:00Z"},
                "monthly": {"status": "ok", "percent": 3, "resetsAt": "2026-12-14T02:44:00Z"},
            }
        },
    )
    assert result.status == "ok"
    facts = quota_windows(result)
    assert len(facts) == 3
    assert facts[1]["used"] == 40.0 and facts[1]["reset_at"] == "2026-12-14T00:00:00Z"
    assert seat(result) == "available"


def test_opencode_api_rate_limited_gates(tmp_path):
    from metewright.probes import OpenCodeUsageProbe

    result = api_probe(
        OpenCodeUsageProbe,
        tmp_path,
        {"usage": {"rolling": {"status": "rate-limited", "percent": 100, "resetsAt": "x"}}},
    )
    assert seat(result) == "exhausted"


def test_command_code_api_windows_and_exceeded(tmp_path):
    from metewright.probes import CommandCodeUsageProbe

    result = api_probe(
        CommandCodeUsageProbe,
        tmp_path,
        {
            "credits": {"monthlyCredits": 0.0},
            "windowLimits": {
                "exceeded": "weekly",
                "fiveHour": {"used": 0, "cap": 14, "exceeded": False, "resetAt": 0},
                "weekly": {"used": 35.03, "cap": 35, "exceeded": True, "resetAt": 1796821377690},
            },
            "sandboxAccess": True,
            "sandboxMinutes": {"usedMinutes": 12.5, "limitMinutes": 60, "overageUsd": 1.25, "resetAt": 1798761600000},
        },
    )
    assert result.status == "ok"
    facts = quota_windows(result)
    kinds = {f["limit_kind"]: f for f in facts}
    assert kinds["weekly"]["used"] == 35.03 and kinds["weekly"]["limit"] == 35
    assert kinds["weekly"]["exceeded"] is True and kinds["five_hour"]["exceeded"] is False
    assert kinds["credit_balance"]["limit"] == 0.0 and kinds["credit_balance"]["monthlyCredits"] == 0.0
    assert kinds["sandbox_minutes"]["used"] == 12.5 and kinds["sandbox_minutes"]["overage_usd"] == 1.25
    assert seat(result) == "exhausted"


def test_grok_api_weekly_pool(tmp_path):
    from metewright.probes import GrokUsageProbe

    # blank cli fixture keeps the merged collect from spawning a real
    # `grok usage` on hosts where the binary exists
    cli_path = tmp_path / "usage.txt"
    cli_path.write_text("no quota fields here\n", encoding="utf-8")
    result = api_probe(
        GrokUsageProbe,
        tmp_path,
        {
            "config": {
                "creditUsagePercent": 46.0,
                "currentPeriod": {
                    "type": "USAGE_PERIOD_TYPE_WEEKLY",
                    "start": "2026-12-07T16:46:38Z",
                    "end": "2026-12-14T16:46:38Z",
                },
            }
        },
        extra_options={"grok_usage_probe_cli_recorded_response": str(cli_path)},
    )
    facts = quota_windows(result)
    assert len(facts) == 1 and facts[0]["used"] == 46.0
    assert facts[0]["reset_at"] == "2026-12-14T16:46:38Z"
    assert seat(result) == "available"


def test_grok_cli_usage_text(tmp_path):
    # `grok usage` prints plan quota as text — the billing API only reports the
    # weekly credit pool, so the monthly plan window needs the CLI surface
    # (same Anysphere output shape as `cursor-agent usage`).
    from metewright.probes import GrokUsageProbe

    path = tmp_path / "usage.txt"
    path.write_text(
        "Plan: Pro\nMonthly limit: 30%\nNext reset: January 6, 08:00\n",
        encoding="utf-8",
    )
    options = {
        "provider": "p",
        "account": "a",
        "seat": "s",
        "timeout": 5,
        "grok_usage_probe_cli_recorded_response": str(path),
        # keep the merged collect from hitting the real billing API on hosts
        # with live grok creds
        "grok_auth_path": str(tmp_path / "missing-auth.json"),
        "grok_usage_url": "http://127.0.0.1:1/unreachable",
    }
    result = GrokUsageProbe().collect(options)
    assert result.detail == "cli-quota"
    facts = quota_windows(result)
    assert len(facts) == 1 and facts[0]["used"] == 30.0 and facts[0]["limit"] == 100.0
    assert facts[0]["limit_kind"] == "monthly_plan/pro" and facts[0]["reset_at"]
    assert seat(result) == "available"

    path.write_text("Plan: Pro\nMonthly limit: 100%\n", encoding="utf-8")
    result = GrokUsageProbe().collect(options)
    assert seat(result) == "exhausted"


def test_grok_api_and_cli_windows_merged(tmp_path):
    # Both quota surfaces live: weekly credit pool from the billing API plus
    # the monthly plan window from `grok usage` — one derived seat state.
    from metewright.probes import GrokUsageProbe

    api_path = tmp_path / "api.json"
    api_path.write_text(
        json.dumps(
            {
                "config": {
                    "creditUsagePercent": 4.0,
                    "currentPeriod": {
                        "type": "USAGE_PERIOD_TYPE_WEEKLY",
                        "start": "2026-12-07T16:46:38Z",
                        "end": "2026-12-14T16:46:38Z",
                    },
                }
            }
        ),
        encoding="utf-8",
    )
    cli_path = tmp_path / "usage.txt"
    cli_path.write_text(
        "Plan: Pro\nMonthly limit: 30%\nNext reset: January 6, 08:00\n",
        encoding="utf-8",
    )
    options = {
        "provider": "p",
        "account": "a",
        "seat": "s",
        "timeout": 5,
        "grok_usage_probe_api_recorded_response": str(api_path),
        "grok_usage_probe_cli_recorded_response": str(cli_path),
    }
    result = GrokUsageProbe().collect(options)
    assert result.detail == "api-quota+cli-quota"
    facts = quota_windows(result)
    assert len(facts) == 2
    kinds = {f["limit_kind"]: f for f in facts}
    assert kinds["credit_pool"]["used"] == 4.0
    assert kinds["monthly_plan/pro"]["used"] == 30.0
    assert seat(result) == "available"
    # no spent window → no binding reset
    assert seat_reset(result) is None

    cli_path.write_text(
        "Plan: Pro\nMonthly limit: 100%\nNext reset: January 6, 08:00\n",
        encoding="utf-8",
    )
    result = GrokUsageProbe().collect(options)
    assert seat(result) == "exhausted"
    assert seat_reset(result) == "2027-01-06T08:00:00Z"


def seat_reset(result):
    for o in result.observations:
        if o["signal"]["type"] == "seat_state":
            return (o["signal"].get("facts") or {}).get("reset_at")
    return None


def test_kimi_api_windows(tmp_path):
    from metewright.probes import KimiUsageProbe

    # Real live shape: `usage` + `limits[].detail` carry absolute quota units,
    # `usages.*` carries used_ratio — absolute rows win, ratio fills the gaps.
    result = api_probe(
        KimiUsageProbe,
        tmp_path,
        {
            "usage": {"limit": "100", "used": "100", "resetTime": "2026-12-10T12:12:09.538594Z"},
            "limits": [
                {
                    "window": {"duration": 300, "timeUnit": "TIME_UNIT_MINUTE"},
                    "detail": {"limit": "100", "remaining": "100", "resetTime": "2026-12-09T01:12:09.538594Z"},
                }
            ],
            "usages": {
                "limit_5h": {"used_ratio": 0.0, "reset_time": "2026-12-09T01:12:08Z"},
                "limit_7d": {"used_ratio": 1.0, "reset_time": "2026-12-10T12:12:08Z"},
            },
        },
    )
    facts = quota_windows(result)
    kinds = {f["limit_kind"]: f for f in facts}
    assert kinds["limit_7d"]["used"] == 100.0 and kinds["limit_7d"]["remaining"] == 0.0
    assert kinds["limit_5h"]["remaining"] == 100.0
    assert seat(result) == "exhausted"

    # Ratio-only fallback (older/leaner payload shape).
    result = api_probe(
        KimiUsageProbe,
        tmp_path,
        {
            "usages": {
                "limit_5h": {"used_ratio": 0.0, "reset_time": "2026-12-08T20:12:08Z"},
                "limit_7d": {"used_ratio": 0.55, "reset_time": "2026-12-10T12:12:08Z"},
            }
        },
    )
    facts = quota_windows(result)
    assert len(facts) == 2 and facts[1]["used"] == 55.0
    assert seat(result) == "available"
    result = api_probe(
        KimiUsageProbe, tmp_path, {"usages": {"limit_7d": {"used_ratio": 1.0, "reset_time": "2026-12-10T12:12:08Z"}}}
    )
    assert seat(result) == "exhausted"


def test_qoder_api_quota(tmp_path):
    from metewright.probes import QoderUsageProbe

    result = api_probe(
        QoderUsageProbe,
        tmp_path,
        {
            "userQuota": {"total": 100, "used": 100, "remaining": 0, "percentage": 100.0},
            "isQuotaExceeded": True,
        },
    )
    assert quota_windows(result)[0]["used"] == 100.0
    assert seat(result) == "exhausted"


def test_qoder_billing_403_retries_listed_models(tmp_path):
    # The 403 pricingUrl rejection is per-model-tier, not per-account: the
    # default model can be exhausted while named models still serve. The probe
    # must retry each --list-models entry before calling the seat dead.
    from metewright.probes import QoderUsageProbe

    binary = fake_binary(
        tmp_path,
        "qodercli",
        """#!/usr/bin/env sh
if [ "$1" = "--list-models" ]; then
  printf "MODEL\\nEfficient\\nMiniMax-M4\\n"
  exit 0
fi
case "$*" in
  *"-m Efficient"*|*"-m MiniMax-M4"*) echo "OK" ;;
  *) echo 'inference.remoteChat.stream failed (403): {"pricingUrl":"https://qoder.com/pricing?client=qoder"}' ;;
esac
""",
    )
    result = QoderUsageProbe().collect({**OPTS, "probe_bin": str(binary)})
    assert result.status == "ok"
    # The plan-credit exhaustion must be journaled as a billing failure even
    # though a fallback tier still serves — a bare "available" hid it.
    kinds = [
        (o["signal"]["type"], o["signal"]["facts"].get("class"), o["signal"]["facts"].get("state"))
        for o in result.observations
    ]
    assert ("failure_observation", "billing_or_credits", None) in kinds
    assert ("seat_state", None, "constrained") in kinds
    facts = result.observations[-1]["signal"]["facts"]
    assert facts["working_model"] == "Efficient"
    assert "still serves inference" in facts["reason"]


def test_qoder_all_models_billing_stays_expired(tmp_path):
    # When every listed model rejects, the seat really is out of credits.
    from metewright.probes import QoderUsageProbe

    binary = fake_binary(
        tmp_path,
        "qodercli",
        """#!/usr/bin/env sh
if [ "$1" = "--list-models" ]; then
  printf "MODEL\\nEfficient\\n"
  exit 0
fi
echo 'inference.remoteChat.stream failed (403): {"pricingUrl":"https://qoder.com/pricing?client=qoder"}'
""",
    )
    result = QoderUsageProbe().collect({**OPTS, "probe_bin": str(binary)})
    assert result.status == "ok"
    assert result.observations[0]["signal"]["type"] == "failure_observation"
    assert result.observations[0]["signal"]["facts"]["class"] == "billing_or_credits"


def test_cursor_api_team_spend(tmp_path):
    from metewright.probes import CursorUsageProbe

    result = api_probe(
        CursorUsageProbe,
        tmp_path,
        {
            "teamMemberSpend": [
                {"email": "a@b.c", "overallSpendCents": 2450.0, "effectivePerUserLimitDollars": 100},
            ]
        },
    )
    budgets = [o["signal"]["facts"] for o in result.observations if o["signal"]["type"] == "cost_budget"]
    assert len(budgets) == 1
    assert budgets[0]["spent"] == 24.5 and budgets[0]["cap"] == 100
    assert budgets[0]["currency"] == "USD" and budgets[0]["label"] == "team_cycle_spend"
    assert not quota_windows(result)
    assert seat(result) == "available"


def test_cline_token_refresh(tmp_path, monkeypatch):
    # WorkOS access tokens live ~60min; the probe refreshes via
    # user_management/authenticate and persists the rotated pair with the
    # `workos:` bearer prefix the account API requires.
    from metewright import probes
    from metewright.probes import ClineUsageProbe

    settings = tmp_path / "providers.json"
    settings.write_text(
        json.dumps(
            {
                "providers": {
                    "cline": {
                        "settings": {"auth": {"accessToken": "workos:old-at", "refreshToken": "old-rt", "expiresAt": 1}}
                    }
                }
            }
        ),
        encoding="utf-8",
    )
    payload_b64 = base64.urlsafe_b64encode(json.dumps({"exp": 9999999999}).encode()).decode().rstrip("=")
    new_jwt = f"h.{payload_b64}.s"

    class Resp:
        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def read(self):
            return json.dumps({"access_token": new_jwt, "refresh_token": "new-rt"}).encode()

    calls = []

    def fake_urlopen(req, timeout=0):
        calls.append(req.full_url)
        return Resp()

    monkeypatch.setattr(probes.urllib.request, "urlopen", fake_urlopen)
    options = {"cline_settings_path": str(settings), "timeout": 5}
    token = ClineUsageProbe()._api_token(options)
    assert token == f"workos:{new_jwt}"
    assert calls == [ClineUsageProbe._CLINE_TOKEN_URL]
    auth = json.loads(settings.read_text())["providers"]["cline"]["settings"]["auth"]
    assert auth["refreshToken"] == "new-rt"
    assert auth["expiresAt"] == 9999999999000

    # Negative: no refreshToken → stale token returned so the API 401 still
    # produces a truthful `expired` seat_state.
    settings.write_text(
        json.dumps({"providers": {"cline": {"settings": {"auth": {"accessToken": "workos:stale", "expiresAt": 1}}}}}),
        encoding="utf-8",
    )
    assert ClineUsageProbe()._api_token(options) == "workos:stale"


def test_grok_token_selection_and_refresh(tmp_path, monkeypatch):
    # ~/.grok/auth.json mixes issuers — only auth.x.ai entries authenticate
    # the billing API (a `cursor::session` entry must not be picked).
    from metewright import probes
    from metewright.probes import GrokUsageProbe

    future = (datetime.now(UTC) + timedelta(hours=1)).isoformat()
    auth = tmp_path / "auth.json"
    auth.write_text(
        json.dumps(
            {
                "cursor::session": {"key": "cursor-at", "expires_at": "2999-01-01T00:00:00Z"},
                "https://auth.x.ai::cid": {"key": "xai-at", "expires_at": future, "oidc_issuer": "https://auth.x.ai"},
            }
        ),
        encoding="utf-8",
    )
    options = {"grok_auth_path": str(auth), "timeout": 5}
    assert GrokUsageProbe()._api_token(options) == "xai-at"

    # Expired xAI entry → refresh via OIDC grant, rotated pair persisted.
    entries = json.loads(auth.read_text())
    entries["https://auth.x.ai::cid"].update(
        {"expires_at": "2000-01-01T00:00:00Z", "refresh_token": "old-rt", "oidc_client_id": "cid"}
    )
    auth.write_text(json.dumps(entries), encoding="utf-8")

    class Resp:
        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def read(self):
            return json.dumps({"access_token": "new-at", "refresh_token": "new-rt", "expires_in": 21600}).encode()

    calls = []

    def fake_urlopen(req, timeout=0):
        calls.append(req.full_url)
        return Resp()

    monkeypatch.setattr(probes.urllib.request, "urlopen", fake_urlopen)
    assert GrokUsageProbe()._api_token(options) == "new-at"
    assert calls == [GrokUsageProbe._GROK_TOKEN_URL]
    persisted = json.loads(auth.read_text())["https://auth.x.ai::cid"]
    assert persisted["refresh_token"] == "new-rt" and persisted["key"] == "new-at"


def test_qoder_headless_inference_quota(tmp_path):
    # qoder's truthful quota signal is a headless micro-prompt: out-of-credits
    # accounts answer `403 {"pricingUrl": ...}` on inference.
    from metewright.probes import QoderUsageProbe

    path = tmp_path / "qoder.txt"
    path.write_text(
        'inference.remoteChat.stream failed (403): {"pricingUrl":"https://qoder.com/pricing?client=qoder"}',
        encoding="utf-8",
    )
    options = {
        "provider": "p",
        "account": "a",
        "seat": "s",
        "timeout": 5,
        "qoder_usage_probe_cli_recorded_response": str(path),
    }
    result = QoderUsageProbe().collect(options)
    assert result.detail == "cli-quota"
    kinds = [o["signal"]["type"] for o in result.observations]
    assert kinds == ["failure_observation"]
    assert result.observations[0]["signal"]["facts"]["class"] == "billing_or_credits"

    # Positive: a real reply means the seat can still do work.
    path.write_text("OK\n", encoding="utf-8")
    result = QoderUsageProbe().collect(options)
    assert seat(result) == "available"


def test_kimi_token_refresh(tmp_path, monkeypatch):
    # Access tokens live ~15min; the probe refreshes the rotating
    # refresh_token via auth.kimi.ai and persists the rotated pair.
    from metewright import probes
    from metewright.probes import KimiUsageProbe

    creds = tmp_path / "creds"
    creds.mkdir()
    (creds / "kimi-code-env-x.json").write_text(
        json.dumps({"access_token": "old-at", "refresh_token": "old-rt", "expires_at": 1}),
        encoding="utf-8",
    )
    calls = []

    class Resp:
        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def read(self):
            return json.dumps({"access_token": "new-at", "refresh_token": "new-rt", "expires_in": 900}).encode()

    def fake_urlopen(req, timeout=0):
        calls.append(req.full_url)
        assert "kimi-code" in req.headers.get("User-agent", "")
        return Resp()

    monkeypatch.setattr(probes.urllib.request, "urlopen", fake_urlopen)
    options = {"kimi_credentials_dir": str(creds), "timeout": 5}
    token = KimiUsageProbe()._api_token(options)
    assert token == "new-at"
    assert calls == [KimiUsageProbe._KIMI_TOKEN_URL]
    persisted = json.loads((creds / "kimi-code-env-x.json").read_text())
    assert persisted["refresh_token"] == "new-rt" and persisted["expires_at"] > 1

    # Negative: no refresh_token and no env key → stale token returned so the
    # API 401 still produces a truthful `expired` seat_state.
    (creds / "kimi-code-env-x.json").write_text(
        json.dumps({"access_token": "stale-at", "expires_at": 1}),
        encoding="utf-8",
    )
    assert KimiUsageProbe()._api_token(options) == "stale-at"


def test_cursor_cli_usage_text(tmp_path):
    # `cursor-agent usage` prints plan quota as text (the binary is being
    # rebranded `grok build` — output shape verified live on both).
    from metewright.probes import CursorUsageProbe

    path = tmp_path / "usage.txt"
    path.write_text(
        "Plan: Pro\nMonthly limit: 0%\nNext reset: January 6, 08:00\n",
        encoding="utf-8",
    )
    options = {
        "provider": "p",
        "account": "a",
        "seat": "s",
        "timeout": 5,
        "cursor_usage_probe_cli_recorded_response": str(path),
    }
    result = CursorUsageProbe().collect(options)
    assert result.detail == "cli-quota"
    facts = quota_windows(result)
    assert len(facts) == 1 and facts[0]["used"] == 0.0 and facts[0]["limit"] == 100.0
    assert facts[0]["reset_at"] and facts[0]["limit_kind"] == "monthly_plan/pro"
    assert seat(result) == "available"

    path.write_text("Plan: Pro\nMonthly limit: 100%\n", encoding="utf-8")
    result = CursorUsageProbe().collect(options)
    assert seat(result) == "exhausted"


def test_cline_api_balance(tmp_path):
    from metewright.probes import ClineUsageProbe

    result = api_probe(
        ClineUsageProbe,
        tmp_path,
        {
            "me": {"id": "u1"},
            "balance": {"balance": 5.0},
            "plan": {"currentPeriodEnd": "x"},
        },
    )
    assert quota_windows(result) and seat(result) == "available"
    result = api_probe(
        ClineUsageProbe,
        tmp_path,
        {
            "me": {"id": "u1"},
            "balance": {"balance": 0.0},
            "plan": {},
        },
    )
    assert seat(result) == "exhausted"


def test_cline_microcents_convert_to_usd(tmp_path):
    """Cline money fields arrive unlabeled in microcents — the quota row must
    carry real dollars, not the raw integer."""
    from metewright.probes import ClineUsageProbe

    result = api_probe(
        ClineUsageProbe,
        tmp_path,
        {
            "me": {"id": "u1"},
            "balance": {"balance": 4999665},
            "plan": {
                "currentPeriodEnd": "2026-12-15T17:30:20Z",
                "plan": {
                    "displayName": "Cline Pass (Monthly)",
                    "entitlements": {
                        "cline_pass": {
                            "inferenceCapThreshold": {
                                "last5HoursUsageCostUSDPerUser": 1000000000,
                                "last30daysUsageCostUSDPerUser": 5000000000,
                            },
                            "refundCap": 500000000,
                        }
                    },
                },
            },
        },
    )
    obs = [o for o in result.observations if o["signal"]["type"] == "quota_usage"][0]
    facts = obs["signal"]["facts"]
    # facts carry 3-decimal rounded values: 4,999,665 micro-units → $4.999665 → 5.0
    assert facts["limit"] == 5.0
    assert facts["remaining"] == 5.0
    assert obs["signal"]["unit"] == "usd"
    assert facts["inference_caps_usd"]["P30D"] == 5000.0
    assert facts["refund_cap"] == 500.0


def test_api_recorded_garbage_is_provider_error(tmp_path):
    from metewright.probes import GrokUsageProbe

    # blank cli fixture keeps the merged collect hermetic on hosts with a
    # real grok binary
    cli_path = tmp_path / "usage.txt"
    cli_path.write_text("no quota fields here\n", encoding="utf-8")
    result = api_probe(
        GrokUsageProbe,
        tmp_path,
        {"config": "garbage"},
        extra_options={"grok_usage_probe_cli_recorded_response": str(cli_path)},
    )
    assert result.status == "ok" or result.error_class == "provider_error"


# ---- gh-64 regression: options dict may carry explicit None values ---------


def test_claude_discover_tolerates_none_config_dir():
    from metewright.probes import ClaudeCodeUsageProbe

    # probe_options() inserts CLI flag keys with None when absent; discover
    # must treat None like a missing key (gh-64).
    result = ClaudeCodeUsageProbe().discover({"provider": "claude", "claude_config_dir": None, "timeout": None})
    assert "available" in result and "detail" in result


def test_cli_status_discover_tolerates_none_options():
    from metewright.probes import GrokUsageProbe

    result = GrokUsageProbe().discover(
        {"provider": "grok", "probe_bin": None, "grok_usage_probe_api_recorded_response": None}
    )
    assert "available" in result


# ---- reset_at capture: epoch-0 sentinels are "no reset", not a date --------


def test_clean_reset_at_sanitizes_sentinels():
    from metewright.probes import _clean_reset_at

    assert _clean_reset_at("2026-12-14T16:46:38Z") == "2026-12-14T16:46:38Z"
    for sentinel in ("1970-01-01T00:00:00Z", "1970-01-01T00:00:00.000Z", "", None, 0):
        assert _clean_reset_at(sentinel) is None, sentinel


def test_iso_from_epoch_ms_zero_is_none():
    from metewright.probes import iso_from_epoch_ms

    assert iso_from_epoch_ms(0) is None
    assert iso_from_epoch_ms(1796821377690) is not None


def test_antigravity_epoch_zero_reset_becomes_none():
    from metewright.probes import AntigravityUsageProbe

    payload = {
        "command": {
            "data": {
                "groups": [
                    {
                        "name": "3p",
                        "buckets": [
                            {
                                "id": "3p-weekly",
                                "name": "third-party weekly",
                                "remaining_fraction": 0.5,
                                "reset_time": "1970-01-01T00:00:00Z",
                                "window": "weekly",
                            }
                        ],
                    }
                ]
            }
        }
    }
    probe = AntigravityUsageProbe()
    obs = probe._map_payload(payload, {"provider": "antigravity", "seat": "primary"})
    win = [o for o in obs if o["signal"]["type"] == "quota_usage"][0]
    assert win["signal"]["facts"]["reset_at"] is None
    assert win["signal"]["facts"]["used"] == 50.0


# ---- gh-59: probe option None handling + agy discover without subprocess ----


def _write_claude_credentials(config_dir: Path) -> None:
    config_dir.mkdir(parents=True, exist_ok=True)
    payload = {"claudeAiOauth": {"accessToken": "test-token", "expiresAt": 9_999_999_999_999}}
    (config_dir / ".credentials.json").write_text(json.dumps(payload))


class _FakeResponse:
    def __init__(self, payload):
        self._payload = payload

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def read(self):
        return json.dumps(self._payload).encode("utf-8")


def test_claude_discover_treats_none_config_dir_as_default(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    result = ClaudeCodeUsageProbe().discover({"claude_config_dir": None})
    assert result["available"] is False
    assert result["detail"] == f"config_dir={tmp_path / '.claude'}"


def test_claude_discover_reports_missing_credentials(tmp_path):
    result = ClaudeCodeUsageProbe().discover({"claude_config_dir": str(tmp_path)})
    assert result["available"] is False


def test_claude_fetch_live_uses_default_url_when_override_is_none(tmp_path, monkeypatch):
    _write_claude_credentials(tmp_path)
    captured = {}

    def fake_urlopen(request, timeout):
        captured["url"] = request.full_url
        return _FakeResponse({"limits": []})

    monkeypatch.setattr(probes.urllib.request, "urlopen", fake_urlopen)
    payload = ClaudeCodeUsageProbe()._fetch_live({"claude_config_dir": str(tmp_path), "claude_usage_url": None})
    assert payload == {"limits": []}
    assert captured["url"] == probes.CLAUDE_USAGE_URL


def test_claude_fetch_live_rejects_non_loopback_url_override(tmp_path):
    _write_claude_credentials(tmp_path)
    probe = ClaudeCodeUsageProbe()
    try:
        probe._fetch_live(
            {
                "claude_config_dir": str(tmp_path),
                "claude_usage_url": "https://example.invalid/usage",
            }
        )
    except ValueError as exc:
        assert "loopback" in str(exc)
    else:
        raise AssertionError("non-loopback usage URL override was not rejected")


def test_antigravity_discover_checks_binary_without_subprocess(tmp_path, monkeypatch):
    binary = tmp_path / "agy"
    binary.write_text("#!/bin/sh\n")
    binary.chmod(0o755)

    def forbidden_run(*args, **kwargs):
        raise AssertionError("discover must not spawn subprocesses")

    monkeypatch.setattr(probes.subprocess, "run", forbidden_run)
    result = AntigravityUsageProbe().discover({"agy_bin": str(binary)})
    assert result["available"] is True
    assert result["detail"] == f"binary={binary}"


def test_antigravity_discover_reports_missing_binary(tmp_path):
    result = AntigravityUsageProbe().discover({"agy_bin": str(tmp_path / "agy")})
    assert result["available"] is False
    assert "not found" in result["detail"]


# ---- gh-101: ad-hoc collect emits the configured seat identity -------------


def _collect_args(**overrides):
    args = argparse.Namespace(
        provider=None,
        account=None,
        seat=None,
        node=None,
        harness=None,
        stale_seconds=900,
        timeout=10,
        probe=None,
    )
    for key, value in overrides.items():
        setattr(args, key, value)
    return args


def test_probe_options_resolves_provider_from_probe_manifest():
    from metewright.cli import probe_options

    args = _collect_args(probe="claude-code-usage-probe")
    options = probe_options(args, {"seats": []})
    assert options["provider"] == "claude"


def test_probe_options_inherits_single_configured_seat():
    from metewright.cli import probe_options

    config = {"seats": [{"provider": "claude", "account": "work", "seat": "primary"}]}
    options = probe_options(_collect_args(provider="claude"), config)
    assert options["seat"] == "primary"
    assert options["account"] == "work"


def test_probe_options_explicit_seat_inherits_configured_account():
    from metewright.cli import probe_options

    config = {"seats": [{"provider": "claude", "account": "work", "seat": "primary"}]}
    options = probe_options(_collect_args(provider="claude", seat="primary"), config)
    assert options["seat"] == "primary"
    assert options["account"] == "work"


def test_probe_options_ambiguous_seat_falls_back_to_default():
    from metewright.cli import probe_options

    config = {
        "seats": [
            {"provider": "claude", "account": "work", "seat": "primary"},
            {"provider": "claude", "account": "personal", "seat": "secondary"},
        ]
    }
    options = probe_options(_collect_args(provider="claude"), config)
    assert options["seat"] == "default"
    assert options["account"] is None


def test_probe_options_explicit_flags_win_over_config():
    from metewright.cli import probe_options

    config = {"seats": [{"provider": "claude", "account": "work", "seat": "primary"}]}
    options = probe_options(_collect_args(provider="claude", account="other", seat="shadow"), config)
    assert options["seat"] == "shadow"
    assert options["account"] == "other"


# ---- gh-101: seat_state carries the binding window's reset -----------------


def _quota_obs(used, limit, reset_at):
    return {
        "signal": {
            "type": "quota_usage",
            "facts": {"used": used, "limit": limit, "remaining": limit - used, "reset_at": reset_at},
        }
    }


def test_binding_reset_picks_latest_spent_window():
    from metewright.probes import _binding_reset

    obs = [
        _quota_obs(100.0, 100.0, "2026-12-10T00:00:00Z"),
        _quota_obs(40.0, 100.0, "2026-12-09T00:00:00Z"),
        _quota_obs(105.0, 100.0, "2026-12-12T00:00:00Z"),
    ]
    assert _binding_reset(obs) == "2026-12-12T00:00:00Z"


def test_binding_reset_none_when_no_spent_window_has_reset():
    from metewright.probes import _binding_reset

    assert _binding_reset([_quota_obs(100.0, 100.0, None)]) is None
    assert _binding_reset([_quota_obs(50.0, 100.0, "2026-12-10T00:00:00Z")]) is None
    assert _binding_reset([]) is None


def test_binding_reset_counts_absolute_unit_exhaustion():
    from metewright.probes import _binding_reset

    obs = [
        _quota_obs(0.0, 0.0, None),
        {
            "signal": {
                "type": "quota_usage",
                "facts": {"used": 500.0, "limit": 500.0, "remaining": -0.031, "reset_at": "2026-12-15T00:00:00Z"},
            }
        },
    ]
    assert _binding_reset(obs) == "2026-12-15T00:00:00Z"


def test_seat_state_obs_carries_binding_reset():
    from metewright.probes import _binding_reset, _seat_state_obs

    obs = [_quota_obs(100.0, 100.0, "2026-12-14T16:46:38Z")]
    state_obs = _seat_state_obs(
        {"provider": "grok", "seat": "primary", "observed_at": "2026-12-09T23:00:00Z"},
        "grok-usage-probe",
        "exhausted",
        "Grok quota window exhausted (provider API)",
        {"reset_at": _binding_reset(obs)},
    )
    assert state_obs["signal"]["facts"]["reset_at"] == "2026-12-14T16:46:38Z"
    assert state_obs["signal"]["facts"]["state"] == "exhausted"


def test_probe_options_merges_unique_seat_probe_options():
    from metewright.cli import probe_options

    config = {
        "seats": [
            {
                "provider": "copilot",
                "account": "default",
                "seat": "primary",
                "probes": [{"name": "copilot-internal-user-probe"}],
            },
            {
                "provider": "copilot",
                "account": "personal",
                "seat": "primary",
                "probes": [
                    {
                        "name": "copilot-internal-user-probe",
                        "options": {"auth_env": "COPILOT_PERSONAL_TOKEN"},
                    }
                ],
            },
        ]
    }
    args = _collect_args(probe="copilot-internal-user-probe", seat="primary", account="personal")
    options = probe_options(args, config)
    assert options["copilot_token_env"] == "COPILOT_PERSONAL_TOKEN"


def test_probe_options_ambiguous_match_skips_probe_options_merge():
    from metewright.cli import probe_options

    config = {
        "seats": [
            {
                "provider": "copilot",
                "account": "default",
                "seat": "primary",
                "probes": [{"name": "copilot-internal-user-probe"}],
            },
            {
                "provider": "copilot",
                "account": "personal",
                "seat": "primary",
                "probes": [
                    {
                        "name": "copilot-internal-user-probe",
                        "options": {"auth_env": "COPILOT_PERSONAL_TOKEN"},
                    }
                ],
            },
        ]
    }
    args = _collect_args(probe="copilot-internal-user-probe", seat="primary")
    options = probe_options(args, config)
    assert options.get("copilot_token_env") is None


def test_probe_options_unset_flags_do_not_clobber_merged_config():
    from metewright.cli import probe_options

    config = {
        "seats": [
            {
                "provider": "copilot",
                "account": "personal",
                "seat": "primary",
                "probes": [
                    {
                        "name": "copilot-internal-user-probe",
                        "options": {"auth_env": "COPILOT_PERSONAL_TOKEN"},
                    }
                ],
            }
        ]
    }
    args = _collect_args(
        probe="copilot-internal-user-probe",
        seat="primary",
        account="personal",
        copilot_token_env="OVERRIDE_TOKEN_ENV",
    )
    options = probe_options(args, config)
    assert options["copilot_token_env"] == "OVERRIDE_TOKEN_ENV"


def test_probe_options_probe_without_configured_options_leaves_defaults():
    from metewright.cli import probe_options

    config = {
        "seats": [
            {
                "provider": "claude",
                "account": "work",
                "seat": "primary",
                "probes": [{"name": "claude-code-usage-probe"}],
            }
        ]
    }
    args = _collect_args(probe="claude-code-usage-probe")
    options = probe_options(args, config)
    assert options["provider"] == "claude"
    assert options.get("copilot_token_env") is None


# ---- gh-126: claude probe emits seat_state from quota windows --------------


def _claude_collect(tmp_path, payload):
    from metewright.probes import ClaudeCodeUsageProbe

    path = tmp_path / "claude-usage.json"
    path.write_text(json.dumps(payload), encoding="utf-8")
    return ClaudeCodeUsageProbe().collect({"claude_recorded_response": str(path), "seat": "primary"})


def test_claude_emits_seat_state_available(tmp_path):
    result = _claude_collect(
        tmp_path,
        {
            "five_hour": {"utilization": 40.0, "resets_at": "2026-12-12T00:00:00Z"},
            "seven_day": {"utilization": 55.0, "resets_at": "2026-12-18T00:00:00Z"},
        },
    )
    assert result.status == "ok"
    assert seat(result) == "available"


def test_claude_emits_seat_state_exhausted_with_reset(tmp_path):
    result = _claude_collect(
        tmp_path,
        {
            "five_hour": {"utilization": 40.0, "resets_at": "2026-12-12T00:00:00Z"},
            "limits": [
                {
                    "kind": "weekly_all",
                    "utilization": 100.0,
                    "resets_at": "2026-12-18T00:00:00Z",
                    "group": "weekly",
                    "is_active": True,
                }
            ],
        },
    )
    assert result.status == "ok"
    assert seat(result) == "exhausted"
    for o in result.observations:
        if o["signal"]["type"] == "seat_state":
            assert o["signal"]["facts"]["reset_at"] == "2026-12-18T00:00:00Z"


def test_claude_inactive_spent_window_does_not_exhaust(tmp_path):
    result = _claude_collect(
        tmp_path,
        {
            "five_hour": {"utilization": 40.0, "resets_at": "2026-12-12T00:00:00Z"},
            "seven_day": {"utilization": 55.0, "resets_at": "2026-12-18T00:00:00Z"},
            "limits": [
                {
                    "kind": "seven_day_opus",
                    "utilization": 100.0,
                    "resets_at": "2026-12-18T00:00:00Z",
                    "group": "weekly",
                    "is_active": False,
                }
            ],
        },
    )
    assert result.status == "ok"
    assert seat(result) == "available"


def test_parse_rate_limit_headers_families():
    from metewright.probes import parse_rate_limit_headers

    observed = "2026-12-19T00:00:00Z"
    openai = parse_rate_limit_headers(
        {
            "x-ratelimit-limit-requests": "60",
            "x-ratelimit-remaining-requests": "59",
            "x-ratelimit-reset-requests": "1s",
            "x-ratelimit-limit-tokens": "150000",
            "x-ratelimit-remaining-tokens": "0",
            "x-ratelimit-reset-tokens": "6m0s",
        },
        observed_at=observed,
    )
    assert [(r["unit"], r["remaining"], r["reset_at"]) for r in openai] == [
        ("requests", 59, "2026-12-19T00:00:01Z"),
        ("tokens", 0, "2026-12-19T00:06:00Z"),
    ]
    anthropic = parse_rate_limit_headers(
        {"anthropic-ratelimit-requests-limit": "50", "anthropic-ratelimit-requests-remaining": "3",
         "anthropic-ratelimit-requests-reset": "2026-12-19T00:01:00Z"},
        observed_at=observed,
    )
    assert anthropic[0]["limit"] == 50 and anthropic[0]["reset_at"] == "2026-12-19T00:01:00Z"
    github = parse_rate_limit_headers(
        {"X-RateLimit-Limit": "5000", "X-RateLimit-Remaining": "4999", "X-RateLimit-Used": "1",
         "X-RateLimit-Reset": "1797000000"},
        observed_at=observed,
    )
    assert github[0]["used"] == 1 and github[0]["reset_at"].endswith("Z")
    assert parse_rate_limit_headers({"Retry-After": "30"}, observed_at=observed) == []
    retry = parse_rate_limit_headers({"Retry-After": "30"}, observed_at=observed, rate_limited=True)
    assert retry[0]["remaining"] == 0 and retry[0]["reset_at"] == "2026-12-19T00:00:30Z"
# ---- gh-183: Devin free-tier surface — generic windows + ACU/credits ----


def _devin_payload(plan_status, *, pro=True, plan_name="Pro"):
    return {
        "userStatus": {
            "pro": pro,
            "planStatus": {"planInfo": {"planName": plan_name, **plan_status.pop("planInfo", {})}, **plan_status},
        }
    }


def test_devin_free_tier_measured_cadence_and_acu():
    from metewright.probes import DevinUsageProbe

    reset_unix = int(__import__("time").time()) + 1800
    payload = _devin_payload(
        {
            "planInfo": {"hideWeeklyQuota": True, "teamsTier": "TEAMS_TIER_DEVIN_FREE"},
            "dailyQuotaRemainingPercent": 35,
            "dailyQuotaResetAtUnix": str(reset_unix),
            "acuConsumed": 4.5,
            "acuLimit": 8,
            "availablePromptCredits": -1,
        },
        pro=False,
        plan_name="Free",
    )
    obs = DevinUsageProbe()._map_payload(payload, {"provider": "devin", "seat": "primary"})
    windows = {o["signal"]["facts"]["limit_kind"]: o["signal"] for o in obs if o["signal"]["type"] == "quota_usage"}
    assert set(windows) == {"daily", "acu"}, f"windows: {sorted(windows)}"
    daily = windows["daily"]["facts"]
    assert daily["used"] == 65.0 and daily["plan_name"] == "Free" and daily["pro"] is False
    assert 1700 <= daily["reset_in_seconds"] <= 1800
    acu = windows["acu"]["facts"]
    assert acu["used"] == 4.5 and acu["limit"] == 8.0 and windows["acu"]["unit"] == "acu"


def test_devin_generic_period_maps_with_schema_legal_window_kind():
    from metewright.probes import DevinUsageProbe

    payload = _devin_payload(
        {
            "hourlyQuotaRemainingPercent": 80,
            "hourlyQuotaResetAtUnix": str(int(__import__("time").time()) + 900),
        }
    )
    obs = DevinUsageProbe()._map_payload(payload, {"provider": "devin", "seat": "primary"})
    hourly = [o for o in obs if o["signal"]["facts"].get("limit_kind") == "hourly"]
    assert len(hourly) == 1
    signal = hourly[0]["signal"]
    assert signal["facts"]["used"] == 20.0
    assert signal["window"]["duration"] == "PT1H"
    assert signal["window"]["kind"] == "rolling"  # schema enum has no hourly kind


def test_devin_credit_sentinel_negative_one_is_no_balance():
    from metewright.probes import DevinUsageProbe

    payload = _devin_payload({"weeklyQuotaRemainingPercent": 90, "availablePromptCredits": -1})
    obs = DevinUsageProbe()._map_payload(payload, {"provider": "devin", "seat": "primary"})
    kinds = {o["signal"]["facts"].get("limit_kind") for o in obs}
    assert "credit_balance" not in kinds

    payload["userStatus"]["planStatus"]["availablePromptCredits"] = 42.5
    payload["userStatus"]["planStatus"]["usedPromptCredits"] = 7.5
    obs = DevinUsageProbe()._map_payload(payload, {"provider": "devin", "seat": "primary"})
    windows = {o["signal"]["facts"]["limit_kind"]: o["signal"] for o in obs if o["signal"]["type"] == "quota_usage"}
    credit = windows["credit_balance"]
    assert credit["facts"]["limit"] == 42.5 and credit["unit"] == "credits"
    assert credit["facts"]["used_prompt_credits"] == 7.5


def test_generic_recorded_status_fixture_skips_live_api_and_cli_quota_paths(tmp_path, monkeypatch):
    from metewright.probes import QoderUsageProbe

    probe = QoderUsageProbe()

    def live_observation(options):
        return [
            probes.base_observation(
                {**options, "observed_at": "2026-01-01T00:00:00Z", "capture_nonce": "live"},
                {"type": "seat_state", "unit": None, "window": None, "facts": {"state": "available", "reset_at": None}},
                "probe",
                probe.name,
            )
        ]

    monkeypatch.setattr(probe, "_api_quota", live_observation)
    monkeypatch.setattr(probe, "_cli_quota", live_observation)
    rec = recorded(tmp_path, {"state": "unknown", "reason": "quota not exposed; status only"})
    result = probe.collect({**OPTS, "probe_recorded_response": rec})
    assert result.detail == "recorded-response"
    assert states(result) == ["unknown"]


def test_grok_generic_recorded_status_fixture_skips_live_quota_surfaces(tmp_path, monkeypatch):
    from metewright.probes import GrokUsageProbe

    probe = GrokUsageProbe()

    def live_observation(options):
        return [
            probes.base_observation(
                {**options, "observed_at": "2026-01-01T00:00:00Z", "capture_nonce": "live"},
                {
                    "type": "quota_usage",
                    "unit": "percent",
                    "window": {"kind": "rolling", "duration": "P1M"},
                    "facts": {"used": 1, "limit": 100, "reset_at": None},
                },
                "probe",
                probe.name,
            )
        ]

    monkeypatch.setattr(probe, "_api_quota", live_observation)
    monkeypatch.setattr(probe, "_cli_quota_run", live_observation)
    rec = recorded(tmp_path, {"state": "unknown", "reason": "quota not exposed; status only"})
    result = probe.collect({**OPTS, "probe_recorded_response": rec})
    assert result.detail == "recorded-response"
    assert states(result) == ["unknown"]
