#!/usr/bin/env python3
import json
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

from metewright.probes import ClaudeCodeUsageProbe

ROOT = Path(__file__).resolve().parents[1]
CANARY = "secret-canary-never-emit-123"


def report(name, ok, detail=""):
    print(f"{'PASS' if ok else 'FAIL'} {name}{': ' + detail if detail else ''}")
    return ok


def cli():
    exe = Path(sys.executable).with_name("metewright")
    return [str(exe)] if exe.is_file() else [shutil.which("metewright") or "metewright"]


def run(*args, timeout=15, env=None):
    return subprocess.run([*cli(), *args], text=True, capture_output=True, timeout=timeout, env=env, check=False)


def journal(db):
    result = run("journal", "--db", str(db))
    return json.loads(result.stdout) if result.returncode == 0 else []


class UsageHandler(BaseHTTPRequestHandler):
    payload = json.loads((ROOT / "examples" / "probes" / "claude" / "recorded-usage-response.json").read_text())
    authorization = None
    delay = 0.0

    def do_GET(self):
        type(self).authorization = self.headers.get("Authorization")
        if self.path.startswith("/slow"):
            time.sleep(self.delay)
        body = json.dumps(self.payload).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, format, *args):
        return


def main():
    failures = 0
    with tempfile.TemporaryDirectory() as tmp:
        tmp_path = Path(tmp)
        valid = ROOT / "examples" / "observations" / "valid-quota-usage.json"
        invalid = ROOT / "examples" / "observations" / "invalid-missing-provenance.json"

        probes = run(
            "probes",
            "--fixture-file",
            str(valid),
            "--claude-recorded-response",
            "examples/probes/claude/recorded-usage-response.json",
        )
        probes_ok = probes.returncode == 0 and {item["name"] for item in json.loads(probes.stdout)} == {
            "fixture",
            "antigravity-usage-probe",
            "awesomic-usage-probe",
            "claude-code-usage-probe",
            "cline-usage-probe",
            "codex-appserver-probe",
            "command-code-usage-probe",
            "copilot-internal-user-probe",
            "cursor-usage-probe",
            "grok-usage-probe",
            "kilo-usage-probe",
            "kimi-usage-probe",
            "muse-usage-probe",
            "opencode-usage-probe",
            "perplexity-usage-probe",
            "qoder-usage-probe",
        }
        failures += not report("positive: probe registry reports discovery metadata", probes_ok, probes.stderr)

        db = tmp_path / "fixture.db"
        fixture = run(
            "collect",
            "--db",
            str(db),
            "--probe",
            "fixture",
            "--fixture-file",
            str(valid),
            "--provider",
            "claude",
            "--account",
            "work",
            "--seat",
            "primary",
            "--node",
            "minipc",
            "--harness",
            "claude-code",
        )
        entries = journal(db)
        health = [
            entry["observation"] for entry in entries if entry["observation"]["signal"]["type"] == "collector_health"
        ]
        fixture_ok = (
            fixture.returncode == 0 and len(entries) == 2 and health and health[0]["signal"]["facts"]["probe_version"]
        )
        failures += not report(
            "positive: fixture probe emits valid observations plus health metadata", fixture_ok, fixture.stderr
        )

        bad_db = tmp_path / "bad-fixture.db"
        bad = run("collect", "--db", str(bad_db), "--probe", "fixture", "--fixture-file", str(invalid))
        bad_entries = journal(bad_db)
        bad_ok = (
            bad.returncode != 0
            and len(bad_entries) == 1
            and bad_entries[0]["observation"]["signal"]["type"] == "collector_health"
        )
        failures += not report(
            "negative: malformed fixture observation is rejected before persistence", bad_ok, bad.stderr
        )

        recorded_db = tmp_path / "recorded.db"
        recorded = run(
            "collect",
            "--db",
            str(recorded_db),
            "--probe",
            "claude-code-usage-probe",
            "--claude-recorded-response",
            "examples/probes/claude/recorded-usage-response.json",
            "--provider",
            "claude",
            "--account",
            "work",
            "--seat",
            "primary",
            "--node",
            "minipc",
            "--harness",
            "claude-code",
        )
        recorded_entries = journal(recorded_db)
        quota = [
            entry["observation"]
            for entry in recorded_entries
            if entry["observation"]["signal"]["type"] == "quota_usage"
        ]
        recorded_ok = (
            recorded.returncode == 0
            and len(quota) == 3
            and {item["signal"]["window"]["duration"] for item in quota} == {"PT5H", "P7D"}
        )
        failures += not report(
            "positive: faithfully recorded Claude response maps to quota observations", recorded_ok, recorded.stderr
        )

        server = HTTPServer(("127.0.0.1", 0), UsageHandler)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        port = server.server_address[1]
        config_dir = tmp_path / "claude-config"
        config_dir.mkdir()
        expires = int((time.time() + 3600) * 1000)
        (config_dir / ".credentials.json").write_text(
            json.dumps({"claudeAiOauth": {"accessToken": CANARY, "expiresAt": expires}}), encoding="utf-8"
        )
        live_db = tmp_path / "live.db"
        live = run(
            "collect",
            "--db",
            str(live_db),
            "--probe",
            "claude-code-usage-probe",
            "--claude-config-dir",
            str(config_dir),
            "--claude-usage-url",
            f"http://127.0.0.1:{port}/usage",
            "--provider",
            "claude",
            "--account",
            "work",
            "--seat",
            "primary",
            "--node",
            "minipc",
            "--harness",
            "claude-code",
        )
        live_text = json.dumps(journal(live_db))
        live_ok = live.returncode == 0 and UsageHandler.authorization == f"Bearer {CANARY}" and CANARY not in live_text
        failures += not report(
            "positive: live-shaped Claude probe uses local credential without emitting it", live_ok, live.stderr
        )

        UsageHandler.delay = 0.5
        timeout_db = tmp_path / "timeout.db"
        timed = run(
            "collect",
            "--db",
            str(timeout_db),
            "--probe",
            "claude-code-usage-probe",
            "--claude-config-dir",
            str(config_dir),
            "--claude-usage-url",
            f"http://127.0.0.1:{port}/slow",
            "--timeout",
            "0.1",
            "--provider",
            "claude",
            "--account",
            "work",
            "--seat",
            "primary",
        )
        timeout_entries = journal(timeout_db)
        timeout_types = [entry["observation"]["signal"]["type"] for entry in timeout_entries]
        timeout_ok = (
            timed.returncode != 0 and "failure_observation" in timeout_types and "quota_usage" not in timeout_types
        )
        failures += not report(
            "negative: probe timeout yields failure/unknown evidence, not availability", timeout_ok, timed.stderr
        )
        server.shutdown()
        server.server_close()

        try:
            ClaudeCodeUsageProbe()._fetch_live(
                {
                    "claude_config_dir": str(config_dir),
                    "claude_usage_url": "https://example.invalid/usage",
                    "timeout": 0.1,
                }
            )
            redirect_rejected = False
        except ValueError as exc:
            redirect_rejected = "loopback" in str(exc)
        failures += not report(
            "negative: credential-bearing endpoint override cannot redirect off loopback", redirect_rejected
        )

        attest_db = tmp_path / "attest.db"
        attest = run(
            "attest",
            "--db",
            str(attest_db),
            "--provider",
            "claude",
            "--account",
            "work",
            "--seat",
            "primary",
            "--state",
            "exhausted",
            "--reset-at",
            "2026-12-01T00:00:00Z",
        )
        attest_entries = journal(attest_db)
        attest_ok = attest.returncode == 0 and attest_entries[0]["observation"]["provenance"]["kind"] == "manual"
        failures += not report("positive: manual operator attestation is ingestible", attest_ok, attest.stderr)

        bad_attest = run(
            "attest",
            "--db",
            str(tmp_path / "bad-attest.db"),
            "--provider",
            "claude",
            "--seat",
            "primary",
            "--state",
            "half-open",
        )
        failures += not report("negative: invalid manual attestation state is rejected", bad_attest.returncode != 0)

        poll_db = tmp_path / "poll.db"
        poll = run(
            "collect",
            "--db",
            str(poll_db),
            "--probe",
            "fixture",
            "--fixture-file",
            str(valid),
            "--iterations",
            "2",
            "--interval-seconds",
            "0",
        )
        poll_ok = (
            poll.returncode == 0 and isinstance(json.loads(poll.stdout), list) and len(json.loads(poll.stdout)) == 2
        )
        failures += not report(
            "positive: collector polling lifecycle supports repeated iterations", poll_ok, poll.stderr
        )

    if failures:
        print(f"FAIL: {failures} collector validation case(s) failed")
        return 1
    print("PASS: all collector validation cases passed")
    return 0


if __name__ == "__main__":
    sys.exit(main())
