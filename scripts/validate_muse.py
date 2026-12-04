#!/usr/bin/env python3
import json
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
FIXTURE = ROOT / "examples" / "probes" / "muse" / "recorded-usage-response.json"


def report(name, ok, detail=""):
    print(f"{'PASS' if ok else 'FAIL'} {name}{': ' + detail if detail else ''}")
    return ok


def cli():
    exe = Path(sys.executable).with_name("metewright")
    return [str(exe)] if exe.is_file() else [shutil.which("metewright") or "metewright"]


def run(*args, timeout=15):
    return subprocess.run([*cli(), *args], text=True, capture_output=True, timeout=timeout, check=False)


def journal(db):
    result = run("journal", "--db", str(db))
    return json.loads(result.stdout) if result.returncode == 0 else []


def signal_entries(db, signal_type):
    return [entry["observation"] for entry in journal(db) if entry["observation"]["signal"]["type"] == signal_type]


def write_json(path, payload):
    path.write_text(json.dumps(payload), encoding="utf-8")


def write_fake_muse(directory: Path, body: str, version="1.4.13"):
    binary = directory / "muse"
    binary.write_text(body, encoding="utf-8")
    binary.chmod(0o755)
    (directory / ".muse-version").write_text(version + "\n", encoding="utf-8")
    return binary


def collect(db, *extra):
    return run(
        "collect",
        "--db",
        str(db),
        "--probe",
        "muse-usage-probe",
        "--provider",
        "muse",
        "--account",
        "work",
        "--seat",
        "primary",
        "--node",
        "validation-node",
        "--harness",
        "muse-code",
        *extra,
    )


def main():
    failures = 0
    with tempfile.TemporaryDirectory() as tmp:
        tmp_path = Path(tmp)

        fixture_db = tmp_path / "fixture.db"
        fixture = collect(fixture_db, "--muse-recorded-response", str(FIXTURE))
        quota = signal_entries(fixture_db, "quota_usage")
        fixture_ok = (
            fixture.returncode == 0
            and len(quota) == 2
            and {item["signal"]["window"]["duration"] for item in quota} == {"PT5H", "P7D"}
            and {item["signal"]["facts"]["limit_kind"] for item in quota} == {"five_hour", "weekly"}
            and all(item["signal"]["facts"]["subscription_tier"] == "Muse Code Everyday Usage" for item in quota)
            and all(item["signal"]["facts"]["reset_at"] for item in quota)
            and all(item["observed_at"] == "2026-11-06T07:01:12.512Z" for item in quota)
            and all(item["stale_after"] == "2026-11-06T07:16:12.512Z" for item in quota)
            and all(item["provenance"] == {"kind": "probe", "source": "muse-usage-probe"} for item in quota)
        )
        failures += not report(
            "positive: recorded Muse usage JSON maps to five-hour and weekly quota observations",
            fixture_ok,
            fixture.stderr,
        )

        no_allowance_payload = {
            "schemaVersion": 1,
            "allowance": None,
            "reason": "api_key",
            "hint": "Pay-as-you-go API keys do not expose subscription allowance",
        }
        no_allowance_file = tmp_path / "no-allowance.json"
        write_json(no_allowance_file, no_allowance_payload)
        no_allowance_db = tmp_path / "no-allowance.db"
        no_allowance = collect(no_allowance_db, "--muse-recorded-response", str(no_allowance_file))
        states = signal_entries(no_allowance_db, "seat_state")
        no_allowance_ok = (
            no_allowance.returncode == 0
            and len(states) == 1
            and states[0]["signal"]["facts"]["state"] == "unknown"
            and not signal_entries(no_allowance_db, "quota_usage")
        )
        failures += not report(
            "positive: pay-as-you-go/no-allowance Muse accounts remain explicitly unknown",
            no_allowance_ok,
            no_allowance.stderr,
        )

        unsupported_file = tmp_path / "unsupported.json"
        write_json(unsupported_file, {"schemaVersion": 2, "allowance": {}})
        unsupported_db = tmp_path / "unsupported.db"
        unsupported = collect(unsupported_db, "--muse-recorded-response", str(unsupported_file))
        unsupported_failures = signal_entries(unsupported_db, "failure_observation")
        unsupported_ok = (
            unsupported.returncode != 0
            and unsupported_failures
            and unsupported_failures[0]["signal"]["facts"]["class"] == "provider_error"
            and not signal_entries(unsupported_db, "quota_usage")
        )
        failures += not report(
            "negative: unsupported Muse usage schema is rejected without inventing quota",
            unsupported_ok,
            unsupported.stderr,
        )

        old_dir = tmp_path / "old-muse"
        old_dir.mkdir()
        old_log = tmp_path / "old-muse-args.log"
        old_binary = write_fake_muse(
            old_dir,
            "#!/bin/sh\nprintf '%s\\n' \"$*\" >> '" + str(old_log) + "'\necho 'muse shell'\n",
            version="1.4.12",
        )
        old_db = tmp_path / "old.db"
        old = collect(old_db, "--muse-bin", str(old_binary))
        old_log_text = old_log.read_text(encoding="utf-8") if old_log.exists() else ""
        old_ok = (
            old.returncode != 0
            and "usage --json" not in old_log_text
            and signal_entries(old_db, "failure_observation")
            and signal_entries(old_db, "failure_observation")[0]["signal"]["facts"]["class"] == "misconfigured"
        )
        failures += not report(
            "negative: pre-1.4.13 Muse CLI is never sent usage as a possible prompt",
            old_ok,
            old.stderr,
        )

        live_dir = tmp_path / "live-muse"
        live_dir.mkdir()
        live_payload = json.loads(FIXTURE.read_text(encoding="utf-8"))
        now_ms = int(time.time() * 1000)
        live_payload["allowance"]["asOfMs"] = now_ms
        live_payload["allowance"]["window"]["resetsAtMs"] = now_ms + 5 * 3600 * 1000
        live_payload["allowance"]["weekly"]["resetsAtMs"] = now_ms + 7 * 24 * 3600 * 1000
        payload_file = live_dir / "payload.json"
        write_json(payload_file, live_payload)
        env_log = tmp_path / "muse-env.log"
        live_binary = write_fake_muse(
            live_dir,
            '#!/bin/sh\nif [ "$1" = "usage" ]; then\n'
            "  env | grep '^MUSE_' > '" + str(env_log) + "'\n"
            "  cat '" + str(payload_file) + "'\n"
            "  exit 0\nfi\necho 'usage'\n",
        )
        live_db = tmp_path / "live.db"
        live = collect(live_db, "--muse-bin", str(live_binary))
        live_quota = signal_entries(live_db, "quota_usage")
        env_text = env_log.read_text(encoding="utf-8") if env_log.exists() else ""
        live_ok = (
            live.returncode == 0
            and len(live_quota) == 2
            and "MUSE_NO_AUTO_UPDATE=1" in env_text
            and "MUSE_LOGIN=0" in env_text
            and "MUSE_LAUNCHER_INSTALL=0" in env_text
        )
        failures += not report(
            "positive: live-shaped Muse CLI path reads usage without update/login side effects",
            live_ok,
            live.stderr,
        )

        denied_dir = tmp_path / "denied-muse"
        denied_dir.mkdir()
        denied_binary = write_fake_muse(
            denied_dir,
            "#!/bin/sh\necho 'private-provider-output-canary' >&2\nexit 1\n",
        )
        denied_db = tmp_path / "denied.db"
        denied = collect(denied_db, "--muse-bin", str(denied_binary))
        failures += not report(
            "negative: failed CLI raw output is not exported or persisted",
            denied.returncode != 0
            and "private-provider-output-canary" not in denied.stdout + denied.stderr + json.dumps(journal(denied_db)),
        )

        help_dir = tmp_path / "help-muse"
        help_dir.mkdir()
        help_log = tmp_path / "help-invocations"
        help_binary = write_fake_muse(
            help_dir,
            "#!/bin/sh\nprintf '%s\\n' \"$*\" >> '"
            + str(help_log)
            + "'\necho 'General usage information: muse [prompt]'\n",
            version="unknown",
        )
        help_db = tmp_path / "help.db"
        help_result = collect(help_db, "--muse-bin", str(help_binary))
        failures += not report(
            "negative: generic usage help text does not authorize an unsafe subcommand",
            help_result.returncode != 0 and "usage --json" not in help_log.read_text(),
        )

        timeout_dir = tmp_path / "timeout-muse"
        timeout_dir.mkdir()
        timeout_binary = write_fake_muse(
            timeout_dir,
            '#!/bin/sh\nif [ "$1" = "usage" ]; then sleep 2; exit 0; fi\necho \'usage\'\n',
        )
        timeout_db = tmp_path / "timeout.db"
        timeout = collect(timeout_db, "--muse-bin", str(timeout_binary), "--timeout", "0.1")
        timeout_failures = signal_entries(timeout_db, "failure_observation")
        timeout_ok = (
            timeout.returncode != 0
            and timeout_failures
            and timeout_failures[0]["signal"]["facts"]["class"] == "aborted_or_timeout"
            and not signal_entries(timeout_db, "quota_usage")
        )
        failures += not report(
            "negative: Muse CLI timeout produces unknown/failure evidence rather than availability",
            timeout_ok,
            timeout.stderr,
        )

    if failures:
        print(f"FAIL: {failures} Muse validation case(s) failed")
        return 1
    print("PASS: all Muse provider validation cases passed")
    return 0


if __name__ == "__main__":
    sys.exit(main())
