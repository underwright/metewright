"""Status-probe unit tests for gh-61 additions (kilo, perplexity, awesomic)."""
import json
import stat

from metewright.probes import AwesomicUsageProbe, KiloUsageProbe, PerplexityUsageProbe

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


# ---- Awesomic (hosted/self-host workspace, no binary) -----------------------

def test_awesomic_self_host_checkout_detected(tmp_path):
    checkout = tmp_path / "awesomic"
    checkout.mkdir()
    (checkout / "awesomic").write_text("#!/usr/bin/env sh\n")
    result = AwesomicUsageProbe().collect({**OPTS, "awesomic_dir": str(checkout)})
    assert result.status == "ok"
    assert result.detail == "workspace-detect"
    assert states(result) == ["unknown"]
    assert "self-host" in result.observations[0]["signal"]["facts"]["reason"]


def test_awesomic_hosted_only_is_status_only(tmp_path):
    result = AwesomicUsageProbe().collect({**OPTS, "awesomic_dir": str(tmp_path / "absent")})
    assert result.status == "ok"
    assert states(result) == ["unknown"]
    assert "hosted" in result.observations[0]["signal"]["facts"]["reason"]


def test_awesomic_recorded_response(tmp_path):
    rec = recorded(tmp_path, {"state": "unknown", "reason": "quota not exposed; status only"})
    result = AwesomicUsageProbe().collect({**OPTS, "probe_recorded_response": rec})
    assert result.status == "ok"
    assert result.detail == "recorded-response"
    assert states(result) == ["unknown"]


def test_awesomic_malformed_recorded_is_provider_error(tmp_path):
    rec = recorded(tmp_path, "{nope")
    result = AwesomicUsageProbe().collect({**OPTS, "probe_recorded_response": rec})
    assert result.status == "error"
    assert result.error_class == "provider_error"
