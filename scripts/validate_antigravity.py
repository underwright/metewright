#!/usr/bin/env python3
import json
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
FIXTURE = ROOT / "examples" / "probes" / "antigravity" / "recorded-usage-response.json"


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


def collect(db, *extra, env=None):
    return run(
        "collect",
        "--db",
        str(db),
        "--probe",
        "antigravity-usage-probe",
        "--provider",
        "antigravity",
        "--account",
        "default",
        "--seat",
        "primary",
        "--node",
        "validation-node",
        "--harness",
        "agy",
        *extra,
        env=env,
    )


def main():
    failures = 0
    with tempfile.TemporaryDirectory() as tmp:
        tmp = Path(tmp)

        db = tmp / "recorded.db"
        result = collect(db, "--agy-recorded-response", str(FIXTURE))
        quota = signal_entries(db, "quota_usage")
        by_key = {(q["signal"]["facts"]["group"], q["signal"]["facts"]["limit_kind"]): q for q in quota}
        ok = (
            result.returncode == 0
            and len(quota) == 4  # disabled 5h bucket journaled as disabled, not skipped
            and ("Gemini Models", "gemini-weekly") in by_key
            and ("Gemini Models", "gemini-5h") in by_key
            and ("Claude and GPT models", "3p-weekly") in by_key
            and ("Claude and GPT models", "3p-5h") in by_key
            and by_key[("Gemini Models", "gemini-weekly")]["signal"]["facts"]["used"] == 100.0
            and by_key[("Claude and GPT models", "3p-weekly")]["signal"]["facts"]["used"] == 75.0
            and by_key[("Claude and GPT models", "3p-5h")]["signal"]["facts"]["used"] == 20.0
            and by_key[("Gemini Models", "gemini-5h")]["signal"]["facts"]["disabled"] is True
            and by_key[("Gemini Models", "gemini-5h")]["signal"]["facts"]["used"] is None
            and by_key[("Gemini Models", "gemini-5h")]["signal"]["facts"]["limit"] is None
            and by_key[("Gemini Models", "gemini-5h")]["signal"]["window"] == {"kind": "rolling", "duration": "PT5H"}
            and by_key[("Claude and GPT models", "3p-5h")]["signal"]["window"]
            == {"kind": "rolling", "duration": "PT5H"}
            and by_key[("Gemini Models", "gemini-weekly")]["signal"]["window"] == {"kind": "weekly", "duration": "P7D"}
            and by_key[("Gemini Models", "gemini-weekly")]["signal"]["facts"]["reset_at"] == "2026-12-08T10:24:29Z"
            and all(q["provenance"] == {"kind": "probe", "source": "antigravity-usage-probe"} for q in quota)
        )
        failures += not report(
            "positive: recorded agy usage maps quota buckets to observations, disabled bucket journaled as disabled",
            ok,
            result.stderr or result.stdout[:300],
        )

        # negative: a disabled bucket derives `unknown`, never fabricated availability/exhaustion
        from metewright.derive import observation_state

        disabled_obs = by_key.get(("Gemini Models", "gemini-5h"))
        failures += not report(
            "negative: disabled bucket observation derives unknown, not a phantom state",
            disabled_obs is not None and observation_state(disabled_obs)[0] == "unknown",
            f"state={observation_state(disabled_obs)[0] if disabled_obs else 'missing'}",
        )

        # fake binary
        fake = tmp / "agy"
        fake.write_text(
            f"""#!/usr/bin/env python3
import json, sys
from pathlib import Path
if '--help' in sys.argv:
    print('usage: agy usage --json')
    raise SystemExit(0)
print(Path({str(FIXTURE)!r}).read_text())
""",
            encoding="utf-8",
        )
        fake.chmod(0o755)
        db2 = tmp / "live.db"
        result2 = collect(db2, "--agy-bin", str(fake))
        quota2 = signal_entries(db2, "quota_usage")
        failures += not report(
            "positive: fake agy binary exercises live command path",
            result2.returncode == 0 and len(quota2) == 4,
            result2.stderr or result2.stdout[:300],
        )

        # missing binary
        db3 = tmp / "missing.db"
        result3 = collect(db3, "--agy-bin", str(tmp / "nope"))
        failures += not report(
            "negative: missing agy binary is misconfigured",
            result3.returncode != 0
            and any(
                e["observation"]["signal"]["type"] == "failure_observation"
                and e["observation"]["signal"]["facts"]["class"] == "misconfigured"
                for e in journal(db3)
            ),
            result3.stderr + result3.stdout,
        )

        # malformed
        bad = tmp / "bad.json"
        bad.write_text("{not json", encoding="utf-8")
        db4 = tmp / "bad.db"
        result4 = collect(db4, "--agy-recorded-response", str(bad))
        failures += not report(
            "negative: malformed recorded response is provider_error",
            result4.returncode != 0
            and any(
                e["observation"]["signal"]["type"] == "failure_observation"
                and e["observation"]["signal"]["facts"]["class"] == "provider_error"
                for e in journal(db4)
            ),
            result4.stderr + result4.stdout,
        )

        # no groups
        empty = tmp / "empty.json"
        empty.write_text(json.dumps({"command": {"data": {"groups": []}}}), encoding="utf-8")
        db5 = tmp / "empty.db"
        result5 = collect(db5, "--agy-recorded-response", str(empty))
        failures += not report(
            "negative: response without quota groups is provider_error",
            result5.returncode != 0
            and any(
                e["observation"]["signal"]["type"] == "failure_observation"
                and e["observation"]["signal"]["facts"]["class"] == "provider_error"
                for e in journal(db5)
            ),
            result5.stderr + result5.stdout,
        )

    if failures:
        print(f"FAIL: {failures} antigravity validation case(s) failed")
        return 1
    print("PASS: all antigravity validation cases passed")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
