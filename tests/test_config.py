from __future__ import annotations

import json

import pytest

from metewright.cli import reload_config_or_keep
from metewright.config import load_config, normalize_probe_config


def _write(tmp_path, cfg):
    path = tmp_path / "config.json"
    path.write_text(json.dumps(cfg), encoding="utf-8")
    return str(path)


def test_load_config_none_and_missing_default(tmp_path, monkeypatch):
    assert load_config(None)["seats"] == []
    missing = tmp_path / "nope.json"
    with pytest.raises(ValueError):
        load_config(str(missing))


def test_load_config_valid_and_normalizes_probe(tmp_path):
    cfg = {
        "schema_version": "metewright.config.v1",
        "seats": [
            {
                "provider": "codex",
                "account": "work",
                "seat": "primary",
                "probes": [{"name": "codex-appserver-probe", "options": {"bin": "codex", "home": "/tmp/codex"}}],
            }
        ],
        "capability_matrix": {"codex": {"gpt": {"context_tokens": 128000, "model_tier": "heavy"}}},
    }
    loaded = load_config(_write(tmp_path, cfg))
    assert loaded["seats"][0]["provider"] == "codex"
    opts = normalize_probe_config(loaded["seats"][0]["probes"][0])
    assert opts["codex_bin"] == "codex"
    assert opts["codex_home"] == "/tmp/codex"


def test_load_config_rejects_secretish_and_bad_shape(tmp_path):
    bad = {
        "schema_version": "metewright.config.v1",
        "seats": [{"provider": "p", "seat": "s", "api_key": "nope"}],
    }
    with pytest.raises(ValueError, match="secret-like"):
        load_config(_write(tmp_path, bad))

    with pytest.raises(ValueError):
        load_config(_write(tmp_path, {"schema_version": "metewright.config.v1", "seats": [{"provider": "p"}]}))

    with pytest.raises(ValueError):
        load_config(_write(tmp_path, {"schema_version": "wrong", "seats": []}))


def test_load_config_rejects_bad_probe(tmp_path):
    bad = {
        "schema_version": "metewright.config.v1",
        "seats": [{"provider": "p", "seat": "s", "probes": [{"name": "nope"}]}],
    }
    with pytest.raises(ValueError, match="must be one of"):
        load_config(_write(tmp_path, bad))


def test_load_config_rejects_bad_service_and_retention(tmp_path):
    base = {"schema_version": "metewright.config.v1", "seats": []}
    with pytest.raises(ValueError):
        load_config(_write(tmp_path, {**base, "service": "nope"}))
    with pytest.raises(ValueError):
        load_config(_write(tmp_path, {**base, "service": {"host": ""}}))
    with pytest.raises(ValueError):
        load_config(_write(tmp_path, {**base, "service": {"port": 70000}}))
    with pytest.raises(ValueError):
        load_config(_write(tmp_path, {**base, "service": {"allow_remote": "yes"}}))
    with pytest.raises(ValueError):
        load_config(_write(tmp_path, {**base, "service": {"allow_remote": True, "tls_terminating_proxy": False}}))
    with pytest.raises(ValueError):
        load_config(
            _write(tmp_path, {**base, "service": {"allow_remote": True, "tls_terminating_proxy": True, "auth": {}}})
        )
    with pytest.raises(ValueError):
        load_config(_write(tmp_path, {**base, "retention": "nope"}))
    with pytest.raises(ValueError):
        load_config(_write(tmp_path, {**base, "retention": {"max_observation_age_days": 0}}))


def test_load_config_rejects_bad_probe_options_and_capabilities(tmp_path):
    base = {"schema_version": "metewright.config.v1"}
    bad_opt = {
        **base,
        "seats": [
            {"provider": "p", "seat": "s", "probes": [{"name": "codex-appserver-probe", "options": {"nope": "x"}}]}
        ],
    }
    with pytest.raises(ValueError):
        load_config(_write(tmp_path, bad_opt))

    bad_cap = {**base, "seats": [], "capability_matrix": {"p": {"m": {"model_tier": "giant"}}}}
    with pytest.raises(ValueError):
        load_config(_write(tmp_path, bad_cap))

    ok = {
        **base,
        "seats": [{"provider": "p", "seat": "s", "model_family": "m"}],
        "capability_matrix": {"p": {"m": {"model_tier": "light", "context_tokens": 1, "features": ["a"]}}},
    }
    loaded = load_config(_write(tmp_path, ok))
    assert loaded["seats"][0]["capabilities"]["model_tier"] == "light"


def test_load_config_more_validation_branches(tmp_path):
    base = {"schema_version": "metewright.config.v1", "seats": []}
    # auth validation
    with pytest.raises(ValueError):
        load_config(_write(tmp_path, {**base, "service": {"auth": "nope"}}))
    with pytest.raises(ValueError):
        load_config(_write(tmp_path, {**base, "service": {"auth": {"write_env": "bad-lower"}}}))
    with pytest.raises(ValueError):
        load_config(_write(tmp_path, {**base, "service": {"auth": {"read_env": "READ_ONLY"}}}))
    # bad seats shapes
    with pytest.raises(ValueError):
        load_config(_write(tmp_path, {"schema_version": "metewright.config.v1", "seats": "nope"}))
    with pytest.raises(ValueError):
        load_config(_write(tmp_path, {"schema_version": "metewright.config.v1", "seats": ["nope"]}))
    with pytest.raises(ValueError):
        load_config(
            _write(
                tmp_path,
                {"schema_version": "metewright.config.v1", "seats": [{"provider": "p", "seat": "s", "account": ""}]},
            )
        )
    with pytest.raises(ValueError):
        load_config(
            _write(
                tmp_path,
                {
                    "schema_version": "metewright.config.v1",
                    "seats": [{"provider": "p", "seat": "s", "model_family": ""}],
                },
            )
        )
    # bad probes
    with pytest.raises(ValueError):
        load_config(
            _write(
                tmp_path,
                {"schema_version": "metewright.config.v1", "seats": [{"provider": "p", "seat": "s", "probes": []}]},
            )
        )
    with pytest.raises(ValueError):
        load_config(
            _write(
                tmp_path,
                {
                    "schema_version": "metewright.config.v1",
                    "seats": [{"provider": "p", "seat": "s", "probes": ["nope"]}],
                },
            )
        )
    with pytest.raises(ValueError):
        load_config(
            _write(
                tmp_path,
                {
                    "schema_version": "metewright.config.v1",
                    "seats": [{"provider": "p", "seat": "s", "probes": [{"name": "fixture", "config_ref": ""}]}],
                },
            )
        )
    with pytest.raises(ValueError):
        load_config(
            _write(
                tmp_path,
                {
                    "schema_version": "metewright.config.v1",
                    "seats": [
                        {
                            "provider": "p",
                            "seat": "s",
                            "probes": [{"name": "fixture", "options": {"stale_seconds": -1}}],
                        }
                    ],
                },
            )
        )
    with pytest.raises(ValueError):
        load_config(
            _write(
                tmp_path,
                {
                    "schema_version": "metewright.config.v1",
                    "seats": [
                        {"provider": "p", "seat": "s", "probes": [{"name": "fixture", "options": {"fixture_file": 1}}]}
                    ],
                },
            )
        )
    # capabilities
    with pytest.raises(ValueError):
        load_config(_write(tmp_path, {**base, "capability_matrix": "nope"}))
    with pytest.raises(ValueError):
        load_config(_write(tmp_path, {**base, "capability_matrix": {"": {}}}))
    with pytest.raises(ValueError):
        load_config(_write(tmp_path, {**base, "capability_matrix": {"p": {"m": {"context_tokens": 0}}}}))
    with pytest.raises(ValueError):
        load_config(_write(tmp_path, {**base, "capability_matrix": {"p": {"m": {"features": [1]}}}}))

    # secretish key nested in list
    bad = {
        "schema_version": "metewright.config.v1",
        "seats": [{"provider": "p", "seat": "s", "labels": [{"token": "x"}]}],
    }
    with pytest.raises(ValueError, match="secret-like"):
        load_config(_write(tmp_path, bad))


def test_normalize_probe_config_config_ref():
    probe = {"name": "fixture", "config_ref": "examples/observations/valid-quota-usage.json", "options": {}}
    opts = normalize_probe_config(probe)
    assert opts["config_ref"] == "examples/observations/valid-quota-usage.json"


def test_reload_config_or_keep_preserves_last_valid_and_recovers(tmp_path):
    path = tmp_path / "config.json"
    valid = {"schema_version": "metewright.config.v1", "seats": [{"provider": "fixture", "seat": "alpha"}]}
    path.write_text(json.dumps(valid), encoding="utf-8")
    current, error = reload_config_or_keep(str(path), {"seats": []}, None, "test")
    assert error is None
    assert current["seats"] == valid["seats"]

    path.write_text("{not json", encoding="utf-8")
    kept, error = reload_config_or_keep(str(path), current, None, "test")
    assert kept is current
    assert "cannot load config" in error

    valid["seats"].append({"provider": "fixture", "seat": "beta"})
    path.write_text(json.dumps(valid), encoding="utf-8")
    recovered, error = reload_config_or_keep(str(path), kept, error, "test")
    assert error is None
    assert [seat["seat"] for seat in recovered["seats"]] == ["alpha", "beta"]
