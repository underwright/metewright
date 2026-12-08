"""Status-probe unit tests for gh-61 additions (kilo, perplexity)."""

import json
import stat

from metewright.probes import KiloUsageProbe, PerplexityUsageProbe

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
    from metewright.cli import run_collection_task
    from metewright.store import ObservationStore

    fixture = recorded(tmp_path, open("examples/observations/valid-quota-usage.json").read())
    result = run_collection_task(
        ObservationStore(tmp_path / "mw.db"), "fixture",
        {"fixture_file": fixture, "timeout": 5})
    assert result["provider"] == "fixture"
    assert result["status"] == "ok"


def test_collect_unknown_sentinel_filled_from_manifest(tmp_path):
    from metewright.cli import run_collection_task
    from metewright.store import ObservationStore

    fixture = recorded(tmp_path, open("examples/observations/valid-quota-usage.json").read())
    result = run_collection_task(
        ObservationStore(tmp_path / "mw.db"), "fixture",
        {"provider": "unknown", "fixture_file": fixture, "timeout": 5})
    assert result["provider"] == "fixture"


def test_collect_explicit_provider_preserved(tmp_path):
    from metewright.cli import run_collection_task
    from metewright.store import ObservationStore

    fixture = recorded(tmp_path, open("examples/observations/valid-quota-usage.json").read())
    result = run_collection_task(
        ObservationStore(tmp_path / "mw.db"), "fixture",
        {"provider": "explicit-p", "fixture_file": fixture, "timeout": 5})
    assert result["provider"] == "explicit-p"


# ---- Muse (gh-85): benign no-allowance reasons are unknown, not errors ------


def _muse_recorded(tmp_path, payload):
    path = tmp_path / "muse-usage.json"
    path.write_text(json.dumps(payload), encoding="utf-8")
    return str(path)


def test_muse_server_sent_no_usage_is_unknown_not_error(tmp_path):
    from metewright.probes import MuseUsageProbe

    recorded_path = _muse_recorded(tmp_path, {
        "allowance": None,
        "hint": "the server sent no usage data for this subscription",
        "reason": "server_sent_no_usage",
        "schemaVersion": 1,
    })
    result = MuseUsageProbe().collect(
        {"provider": "muse", "muse_recorded_response": recorded_path, "timeout": 5})
    assert result.status == "ok"
    seat = [o for o in result.observations if o["signal"]["type"] == "seat_state"]
    assert seat and seat[0]["signal"]["facts"]["state"] == "unknown"
    assert "server_sent_no_usage" in seat[0]["signal"]["facts"]["reason"]


def test_muse_unparseable_response_still_provider_error(tmp_path):
    from metewright.probes import MuseUsageProbe

    recorded_path = _muse_recorded(tmp_path, {"allowance": "not-an-object"})
    result = MuseUsageProbe().collect(
        {"provider": "muse", "muse_recorded_response": recorded_path, "timeout": 5})
    assert result.status == "error"
    assert result.error_class == "provider_error"
