#!/usr/bin/env python3
import json
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]

PROBES = [
    ("cursor-usage-probe", "cursor", "default", "primary", "cursor-agent", "cursor-agent-status"),
    ("qoder-usage-probe", "qoder", "default", "primary", "qodercli", "qodercli-status"),
    ("command-code-usage-probe", "command-code", "default", "primary", "command-code", "cmdc-status"),
    ("kimi-usage-probe", "kimi", "default", "primary", "kimi-cli", "kimi-version"),
    ("kilo-usage-probe", "kilo", "default", "primary", "kilo", "kilo-auth-list"),
    ("perplexity-usage-probe", "perplexity", "default", "primary", "pplx", "pplx-version"),
    ("grok-usage-probe", "grok", "default", "primary", "grok-cli", "grok-version"),
    ("cline-usage-probe", "cline", "default", "primary", "cline-cli", "cline-version"),
    ("opencode-usage-probe", "opencode", "default", "primary", "opencode", "opencode-version"),
]


def report(name, ok, detail=""):
    print(f"{'PASS' if ok else 'FAIL'} {name}{': ' + detail if detail else ''}")
    return ok


def cli():
    exe = Path(sys.executable).with_name("metewright")
    return [str(exe)] if exe.is_file() else [shutil.which("metewright") or "metewright"]


def run(*args, timeout=20, env=None):
    return subprocess.run([*cli(), *args], text=True, capture_output=True, timeout=timeout, env=env, check=False)


def journal(db):
    result = run("journal", "--db", str(db))
    return json.loads(result.stdout) if result.returncode == 0 else []


def signal_entries(db, signal_type):
    return [entry["observation"] for entry in journal(db) if entry["observation"]["signal"]["type"] == signal_type]


def collect(db, probe, provider, account, seat, harness, *extra):
    return run(
        "collect",
        "--db",
        str(db),
        "--probe",
        probe,
        "--provider",
        provider,
        "--account",
        account,
        "--seat",
        seat,
        "--node",
        "validation-node",
        "--harness",
        harness,
        *extra,
    )


def main():
    failures = 0
    with tempfile.TemporaryDirectory() as tmp:
        tmp = Path(tmp)
        for probe, provider, account, seat, harness, _ in PROBES:
            rec = ROOT / "examples" / "probes" / provider / "recorded-status.json"
            if not rec.exists():
                # command-code uses command-code name
                rec = ROOT / "examples" / "probes" / probe.replace("-usage-probe", "") / "recorded-status.json"
            db = tmp / f"{probe}.db"
            result = collect(db, probe, provider, account, seat, harness, "--probe-recorded-response", str(rec))
            states = signal_entries(db, "seat_state")
            ok = (
                result.returncode == 0
                and len(states) == 1
                and states[0]["signal"]["facts"]["state"]
                in {"available", "constrained", "exhausted", "expired", "disabled", "unknown"}
                and states[0]["provenance"] == {"kind": "probe", "source": probe}
            )
            failures += not report(
                f"positive: {probe} recorded status maps to explicit seat_state",
                ok,
                result.stderr or result.stdout[:200],
            )

            # missing binary
            db2 = tmp / f"{probe}-missing.db"
            missing = collect(db2, probe, provider, account, seat, harness, "--probe-bin", str(tmp / "nope"))
            failures += not report(
                f"negative: {probe} missing binary is misconfigured",
                missing.returncode != 0
                and any(
                    e["observation"]["signal"]["type"] == "failure_observation"
                    and e["observation"]["signal"]["facts"]["class"] == "misconfigured"
                    for e in journal(db2)
                ),
                missing.stderr + missing.stdout,
            )

            # malformed recorded
            bad = tmp / f"{probe}-bad.json"
            bad.write_text("{nope", encoding="utf-8")
            db3 = tmp / f"{probe}-bad.db"
            malformed = collect(db3, probe, provider, account, seat, harness, "--probe-recorded-response", str(bad))
            failures += not report(
                f"negative: {probe} malformed recorded response is provider_error",
                malformed.returncode != 0
                and any(
                    e["observation"]["signal"]["type"] == "failure_observation"
                    and e["observation"]["signal"]["facts"]["class"] == "provider_error"
                    for e in journal(db3)
                ),
                malformed.stderr + malformed.stdout,
            )

        # awesomic is a hosted/self-hosted workspace — no binary; verify both
        # recorded and hosted-only detection still emit a status-only seat_state.
        rec = ROOT / "examples" / "probes" / "awesomic" / "recorded-status.json"
        db = tmp / "awesomic.db"
        result = collect(
            db,
            "awesomic-usage-probe",
            "awesomic",
            "default",
            "primary",
            "awesomic",
            "--probe-recorded-response",
            str(rec),
        )
        states = signal_entries(db, "seat_state")
        failures += not report(
            "positive: awesomic recorded status maps to explicit seat_state",
            result.returncode == 0
            and len(states) == 1
            and states[0]["signal"]["facts"]["state"]
            in {"available", "constrained", "exhausted", "expired", "disabled", "unknown"},
            result.stderr or result.stdout[:200],
        )
        db2 = tmp / "awesomic-live.db"
        result = collect(
            db2,
            "awesomic-usage-probe",
            "awesomic",
            "default",
            "primary",
            "awesomic",
            "--awesomic-dir",
            str(tmp / "no-awesomic"),
        )
        states = signal_entries(db2, "seat_state")
        failures += not report(
            "positive: awesomic hosted-only detection emits status-only seat_state",
            result.returncode == 0
            and len(states) == 1
            and states[0]["signal"]["facts"]["state"] == "unknown"
            and "hosted" in states[0]["signal"]["facts"]["reason"].lower(),
            result.stderr + result.stdout,
        )
        bad = tmp / "awesomic-bad.json"
        bad.write_text("{nope", encoding="utf-8")
        db3 = tmp / "awesomic-bad.db"
        malformed = collect(
            db3,
            "awesomic-usage-probe",
            "awesomic",
            "default",
            "primary",
            "awesomic",
            "--probe-recorded-response",
            str(bad),
        )
        failures += not report(
            "negative: awesomic malformed recorded response is provider_error",
            malformed.returncode != 0
            and any(
                e["observation"]["signal"]["type"] == "failure_observation"
                and e["observation"]["signal"]["facts"]["class"] == "provider_error"
                for e in journal(db3)
            ),
            malformed.stderr + malformed.stdout,
        )

        # one live fake binary smoke (cursor)
        fake = tmp / "cursor-agent"
        fake.write_text("#!/usr/bin/env sh\necho '{\"isAuthenticated\":true}'\n", encoding="utf-8")
        fake.chmod(0o755)
        db = tmp / "cursor-live.db"
        result = collect(
            db, "cursor-usage-probe", "cursor", "default", "primary", "cursor-agent", "--probe-bin", str(fake)
        )
        states = signal_entries(db, "seat_state")
        failures += not report(
            "positive: cursor fake binary status command maps to unknown-with-no-quota reason",
            result.returncode == 0
            and len(states) == 1
            and states[0]["signal"]["facts"]["state"] == "unknown"
            and "quota" in states[0]["signal"]["facts"]["reason"].lower(),
            result.stderr + result.stdout,
        )

    if failures:
        print(f"FAIL: {failures} status probe validation case(s) failed")
        return 1
    print("PASS: all status probe validation cases passed")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
