from __future__ import annotations

from metewright.security import (
    auth_config,
    bearer_token,
    configured_token,
    is_loopback_host,
    is_secret_key,
    read_authorized,
    redact_text,
    redact_value,
    request_credential,
    sanitize_observation,
    service_config,
    service_security_error,
    token_matches,
    write_authorization,
)


def test_secret_key_detection_and_redaction():
    assert is_secret_key("Authorization")
    assert is_secret_key("x-api-key")
    assert not is_secret_key("provider")

    redacted = redact_text("Authorization: Bearer secret sk-1234567890ABCDEFGHIJ")
    assert "sk-1234567890ABCDEFGHIJ" not in redacted
    assert "[REDACTED]" in redacted

    nested = {"api_key": "secret", "safe": "ok", "nested": {"password": "p"}}
    out = redact_value(nested)
    assert out["api_key"] == "[REDACTED]"
    assert out["safe"] == "ok"
    assert out["nested"]["password"] == "[REDACTED]"


def test_sanitize_observation_redacts_secret_keys():
    obs = {
        "observation_id": "o1",
        "identity": {"provider": "p", "account": "a", "seat": "s"},
        "signal": {"type": "note", "value": "safe text"},
        "token": "topsecret",
    }
    sanitized = sanitize_observation(obs)
    assert sanitized["token"] == "[REDACTED]"
    assert sanitized["identity"]["provider"] == "p"
    assert sanitized["signal"]["value"] == "safe text"


def test_service_config_defaults_and_validation():
    assert service_config({}) == {}
    cfg = service_config({"service": {"host": "127.0.0.1", "port": 8787}})
    assert cfg["host"] == "127.0.0.1"
    assert auth_config({"service": {"auth": {"mode": "token"}}}) == {"mode": "token"}
    assert auth_config({}) == {}


def test_auth_and_loopback_security(monkeypatch):
    assert is_loopback_host("127.0.0.1")
    assert is_loopback_host("localhost")
    assert not is_loopback_host("0.0.0.0")
    assert not is_loopback_host("not-an-ip")

    # non-loopback bind blocked by default
    cfg = {"service": {"host": "0.0.0.0", "port": 8787}}
    err = service_security_error(cfg, "0.0.0.0")
    assert err is not None

    # remote requires allow_remote + tls_terminating_proxy + write_env
    monkeypatch.setenv("MW_WRITE", "w")
    monkeypatch.setenv("MW_READ", "r")
    cfg_remote = {
        "service": {"host": "0.0.0.0", "allow_remote": True, "auth": {"mode": "token", "write_env": "MW_WRITE"}}
    }
    err2 = service_security_error(cfg_remote, "0.0.0.0")
    assert "tls_terminating_proxy" in (err2 or "")
    cfg_ok = {
        "service": {
            "host": "0.0.0.0",
            "allow_remote": True,
            "tls_terminating_proxy": True,
            "auth": {"mode": "token", "write_env": "MW_WRITE", "read_env": "MW_READ"},
        }
    }
    assert service_security_error(cfg_ok, "0.0.0.0") is None
    assert configured_token(cfg_ok, "write") == "w"

    assert write_authorization(cfg_ok, "Bearer w") == "allowed"
    assert write_authorization(cfg_ok, "Bearer r") == "forbidden"
    assert write_authorization(cfg_ok, "Bearer nope") == "unauthenticated"

    assert read_authorized(cfg_ok, "Bearer w") is True
    assert read_authorized(cfg_ok, "Bearer r") is True
    assert read_authorized(cfg_ok, "Bearer nope") is False

    # no token configured => open read
    assert read_authorized({"service": {"auth": {}}}, None) is True

    # write-only auth => reads stay open, writes still gated
    cfg_write_only = {"service": {"auth": {"write_env": "MW_WRITE"}}}
    assert read_authorized(cfg_write_only, None) is True
    assert read_authorized(cfg_write_only, "Bearer nope") is True
    assert write_authorization(cfg_write_only, "Bearer w") == "allowed"
    assert write_authorization(cfg_write_only, None) == "unauthenticated"

    # credential sources: Authorization header wins, then ?token=, then cookie
    assert request_credential("Bearer h", "q", "metewright_token=c") == "Bearer h"
    assert request_credential(None, "q", "metewright_token=c") == "Bearer q"
    assert request_credential(None, None, "metewright_token=c") == "Bearer c"
    assert request_credential(None, None, "other=x; metewright_token=c") == "Bearer c"
    assert request_credential(None, None, "other=x") is None
    assert request_credential(None, None, None) is None

    # query/cookie credentials authorize the same paths as the header
    assert read_authorized(cfg_ok, request_credential(None, "r")) is True
    assert write_authorization(cfg_ok, request_credential(None, None, "metewright_token=w")) == "allowed"
    assert write_authorization(cfg_ok, request_credential(None, "r")) == "forbidden"

    assert bearer_token("Bearer abc") == "abc"
    assert bearer_token("basic x") is None
    assert bearer_token(None) is None
    assert token_matches("a", "a") is True
    assert token_matches("a", "b") is False
    assert token_matches(None, "a") is False
