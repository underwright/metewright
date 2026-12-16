"""Web-editable operator config: GET/PUT /v1/config and GET /v1/probes.

The dashboard edits probe bindings through the API rather than asking
operators to hand-edit ~/.metewright/config.json. Reads return the raw on-disk
document (never the capability_matrix-merged runtime copy); writes validate
against metewright.config.v1, refuse secret-like keys, and persist atomically
with a .bak backup. Startup-consumed sections (store/ship/service/retention)
are reported as restart_required_for.
"""

from __future__ import annotations

import json
import threading
import urllib.error
import urllib.request
from http.server import HTTPServer

from metewright.server import make_handler
from metewright.store import SqliteStore

BASE_CONFIG = {
    "schema_version": "metewright.config.v1",
    "seats": [
        {
            "provider": "claude",
            "account": "work",
            "seat": "primary",
            "probes": [{"name": "claude-code-usage-probe", "options": {"timeout": 20}}],
        }
    ],
}


def _serve(tmp_path, config_path, config=None):
    ready = threading.Event()
    holder = {}
    live_config = config if config is not None else dict(BASE_CONFIG)

    def run():
        store = SqliteStore(tmp_path / "srv.db")
        server = HTTPServer(("127.0.0.1", 0), make_handler(store, live_config, config_path=str(config_path)))
        holder["server"] = server
        holder["port"] = server.server_address[1]
        ready.set()
        server.serve_forever()
        store.close()

    thread = threading.Thread(target=run, daemon=True)
    thread.start()
    ready.wait(timeout=5)
    holder["config"] = live_config
    return holder


def _stop(holder):
    holder["server"].shutdown()
    holder["server"].server_close()


def _request(port, method, path, body=None, token=None):
    data = json.dumps(body).encode() if body is not None else None
    headers = {"Content-Type": "application/json"}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    req = urllib.request.Request(f"http://127.0.0.1:{port}{path}", data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=5) as resp:
            return resp.status, json.loads(resp.read().decode())
    except urllib.error.HTTPError as exc:
        return exc.code, json.loads(exc.read().decode())


def _write_config(path, doc):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(doc, indent=2) + "\n", encoding="utf-8")


def test_get_config_returns_raw_file_document(tmp_path):
    config_path = tmp_path / "config.json"
    doc = {
        **BASE_CONFIG,
        "capability_matrix": {"claude": {"opus": {"model_tier": "heavy"}}},
        "seats": [{**BASE_CONFIG["seats"][0], "model_family": "opus"}],
    }
    _write_config(config_path, doc)
    holder = _serve(tmp_path, config_path)
    try:
        status, payload = _request(holder["port"], "GET", "/v1/config")
        assert status == 200
        assert payload["schema_version"] == "metewright.config-document.v1"
        assert payload["path"] == str(config_path)
        assert payload["exists"] is True
        assert payload["writable"] is True
        # raw document — capability_matrix still separate, seat caps not merged
        assert payload["config"]["capability_matrix"]["claude"]["opus"]["model_tier"] == "heavy"
        assert "capabilities" not in payload["config"]["seats"][0]
        assert payload["error"] is None
    finally:
        _stop(holder)


def test_get_config_missing_file_returns_skeleton(tmp_path):
    config_path = tmp_path / "missing" / "config.json"
    holder = _serve(tmp_path, config_path)
    try:
        status, payload = _request(holder["port"], "GET", "/v1/config")
        assert status == 200
        assert payload["exists"] is False
        assert payload["config"] == {"schema_version": "metewright.config.v1", "seats": []}
        assert payload["error"] is None
    finally:
        _stop(holder)


def test_get_config_refuses_file_with_secretish_keys(tmp_path):
    config_path = tmp_path / "config.json"
    _write_config(config_path, {**BASE_CONFIG, "api_key": "sk-leak"})
    holder = _serve(tmp_path, config_path)
    try:
        status, payload = _request(holder["port"], "GET", "/v1/config")
        assert status == 200
        assert payload["config"] is None
        assert "secret" in payload["error"]
    finally:
        _stop(holder)


def test_get_config_reports_unparseable_file(tmp_path):
    config_path = tmp_path / "config.json"
    config_path.write_text("{not json", encoding="utf-8")
    holder = _serve(tmp_path, config_path)
    try:
        status, payload = _request(holder["port"], "GET", "/v1/config")
        assert status == 200
        assert payload["config"] is None
        assert payload["error"]
    finally:
        _stop(holder)


def test_put_config_validates_persists_and_applies_live(tmp_path):
    config_path = tmp_path / "config.json"
    _write_config(config_path, BASE_CONFIG)
    holder = _serve(tmp_path, config_path)
    try:
        new_doc = {
            "schema_version": "metewright.config.v1",
            "capability_matrix": {"codex": {"gpt": {"model_tier": "medium"}}},
            "seats": [
                BASE_CONFIG["seats"][0],
                {
                    "provider": "codex",
                    "seat": "default",
                    "model_family": "gpt",
                    "probes": [{"name": "codex-appserver-probe"}],
                },
            ],
        }
        status, payload = _request(holder["port"], "PUT", "/v1/config", new_doc)
        assert status == 200, payload
        assert payload["status"] == "applied"
        assert payload["seats"] == 2
        # on-disk file keeps the operator's raw document
        on_disk = json.loads(config_path.read_text())
        assert on_disk["seats"][1]["provider"] == "codex"
        assert "capabilities" not in on_disk["seats"][1]
        # prior file backed up
        assert json.loads((config_path.parent / "config.json.bak").read_text())["seats"] == BASE_CONFIG["seats"]
        # in-memory config updated + matrix merged
        live = holder["config"]
        assert len(live["seats"]) == 2
        assert live["seats"][1]["capabilities"]["model_tier"] == "medium"
        # a follow-up GET serves the new raw document
        status, fresh = _request(holder["port"], "GET", "/v1/config")
        assert status == 200
        assert len(fresh["config"]["seats"]) == 2
    finally:
        _stop(holder)


def test_put_config_rejects_invalid_schema_and_leaves_file(tmp_path):
    config_path = tmp_path / "config.json"
    _write_config(config_path, BASE_CONFIG)
    holder = _serve(tmp_path, config_path)
    try:
        status, payload = _request(holder["port"], "PUT", "/v1/config", {"schema_version": "bogus", "seats": []})
        assert status == 422
        assert payload["error"] == "invalid_config"
        assert json.loads(config_path.read_text())["schema_version"] == "metewright.config.v1"
    finally:
        _stop(holder)


def test_put_config_rejects_secretish_keys(tmp_path):
    config_path = tmp_path / "config.json"
    _write_config(config_path, BASE_CONFIG)
    holder = _serve(tmp_path, config_path)
    try:
        bad = dict(BASE_CONFIG, ship={"endpoint": "https://sink", "token": "abc"})
        status, payload = _request(holder["port"], "PUT", "/v1/config", bad)
        assert status == 422
        assert "secret" in payload["details"][0] or "token" in payload["details"][0]
        assert json.loads(config_path.read_text()) == BASE_CONFIG
    finally:
        _stop(holder)


def test_put_config_rejects_unknown_probe_name(tmp_path):
    config_path = tmp_path / "config.json"
    _write_config(config_path, BASE_CONFIG)
    holder = _serve(tmp_path, config_path)
    try:
        bad = dict(BASE_CONFIG)
        bad["seats"] = [{"provider": "x", "seat": "s", "probes": [{"name": "not-a-probe"}]}]
        status, payload = _request(holder["port"], "PUT", "/v1/config", bad)
        assert status == 422
        assert payload["error"] == "invalid_config"
        assert "probes[0].name" in payload["details"][0]
    finally:
        _stop(holder)


def test_put_config_rejects_malformed_json(tmp_path):
    config_path = tmp_path / "config.json"
    _write_config(config_path, BASE_CONFIG)
    holder = _serve(tmp_path, config_path)
    try:
        req = urllib.request.Request(
            f"http://127.0.0.1:{holder['port']}/v1/config",
            data=b"{oops",
            headers={"Content-Type": "application/json"},
            method="PUT",
        )
        try:
            urllib.request.urlopen(req, timeout=5)
            raise AssertionError("expected HTTPError")
        except urllib.error.HTTPError as exc:
            assert exc.code == 400
    finally:
        _stop(holder)


def test_get_probes_lists_manifest_with_option_keys(tmp_path):
    config_path = tmp_path / "config.json"
    _write_config(config_path, BASE_CONFIG)
    holder = _serve(tmp_path, config_path)
    try:
        status, payload = _request(holder["port"], "GET", "/v1/probes")
        assert status == 200
        assert payload["schema_version"] == "metewright.probes.v1"
        names = {p["name"] for p in payload["probes"]}
        assert "claude-code-usage-probe" in names
        claude = next(p for p in payload["probes"] if p["name"] == "claude-code-usage-probe")
        assert claude["provider"] == "claude"
        assert "timeout" in claude["option_keys"]
    finally:
        _stop(holder)


def test_config_endpoints_enforce_read_and_write_tokens(tmp_path, monkeypatch):
    monkeypatch.setenv("MW_TEST_READ_TOK", "read-secret")
    monkeypatch.setenv("MW_TEST_WRITE_TOK", "write-secret")
    config_path = tmp_path / "config.json"
    auth_config = {
        **BASE_CONFIG,
        "service": {"auth": {"read_env": "MW_TEST_READ_TOK", "write_env": "MW_TEST_WRITE_TOK"}},
    }
    _write_config(config_path, auth_config)
    holder = _serve(tmp_path, config_path, config=auth_config)
    try:
        status, _ = _request(holder["port"], "GET", "/v1/config")
        assert status == 401
        status, _ = _request(holder["port"], "GET", "/v1/config", token="read-secret")
        assert status == 200
        status, _ = _request(holder["port"], "PUT", "/v1/config", BASE_CONFIG)
        assert status == 401
        status, _ = _request(holder["port"], "PUT", "/v1/config", BASE_CONFIG, token="read-secret")
        assert status == 403
        status, _ = _request(holder["port"], "PUT", "/v1/config", BASE_CONFIG, token="write-secret")
        assert status == 200
    finally:
        _stop(holder)
