from __future__ import annotations

import json
from pathlib import Path

import metewright.probes as probes
from metewright.probes import AntigravityUsageProbe, ClaudeCodeUsageProbe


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
