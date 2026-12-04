#!/usr/bin/env python3
import json
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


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


def write_json(path, payload):
    path.write_text(json.dumps(payload), encoding="utf-8")


def main():
    failures = 0
    with tempfile.TemporaryDirectory() as tmp:
        tmp = Path(tmp)
        db = tmp / "mw.db"
        config = tmp / "config.json"
        write_json(
            config,
            {
                "schema_version": "metewright.config.v1",
                "seats": [
                    {
                        "provider": "claude",
                        "account": "work",
                        "seat": "primary",
                        "node": "n1",
                        "harness": "claude-code",
                        "probes": [
                            {
                                "name": "claude-code-usage-probe",
                                "options": {
                                    "recorded_response": str(
                                        ROOT / "examples/probes/claude/recorded-usage-response.json"
                                    )
                                },
                            }
                        ],
                    },
                    {
                        "provider": "codex",
                        "account": "work",
                        "seat": "primary",
                        "node": "n1",
                        "harness": "codex-cli",
                        "probes": [
                            {
                                "name": "codex-appserver-probe",
                                "options": {
                                    "recorded_response": str(
                                        ROOT / "examples/probes/codex/recorded-usage-response.json"
                                    )
                                },
                            }
                        ],
                    },
                    {
                        "provider": "github-copilot",
                        "account": "work",
                        "seat": "primary",
                        "node": "n1",
                        "harness": "copilot-cli",
                        "probes": [
                            {
                                "name": "copilot-internal-user-probe",
                                "options": {
                                    "recorded_response": str(
                                        ROOT / "examples/probes/copilot/recorded-usage-response.json"
                                    )
                                },
                            }
                        ],
                    },
                    {
                        "provider": "muse",
                        "account": "work",
                        "seat": "primary",
                        "node": "n1",
                        "harness": "muse-code",
                        "probes": [
                            {
                                "name": "muse-usage-probe",
                                "options": {
                                    "recorded_response": str(ROOT / "examples/probes/muse/recorded-usage-response.json")
                                },
                            }
                        ],
                    },
                ],
            },
        )

        collected = run("collect", "--db", str(db), "--config", str(config), "--from-config")
        failures += not report(
            "positive: collect --from-config collects all configured subscription probes",
            collected.returncode == 0,
            collected.stderr or collected.stdout[:200],
        )
        if collected.returncode == 0:
            items = json.loads(collected.stdout)
            names = {item["probe"] for item in items}
            expected = {
                "claude-code-usage-probe",
                "codex-appserver-probe",
                "copilot-internal-user-probe",
                "muse-usage-probe",
            }
            failures += not report(
                "positive: config-driven collection reports each configured probe",
                names == expected and all(item["status"] == "ok" for item in items),
                str(names),
            )

        status = run("status", "--db", str(db), "--config", str(config))
        failures += not report(
            "positive: status shows collected seats after config-driven collection",
            status.returncode == 0,
            status.stderr,
        )
        if status.returncode == 0:
            doc = json.loads(status.stdout)
            providers = {item["identity"]["provider"] for item in doc["seats"]}
            failures += not report(
                "positive: status contains all monitored providers",
                providers == {"claude", "codex", "github-copilot", "muse"},
                str(providers),
            )
            # ensure provenance/reset are present on at least one seat
            sample = next(item for item in doc["seats"] if item["identity"]["provider"] == "claude")
            failures += not report(
                "positive: monitored seat includes derived state and reset metadata",
                sample["state"] in {"available", "constrained", "exhausted", "expired", "disabled", "unknown"}
                and "reset_at" in sample
                and "provenance" in sample,
                json.dumps({"state": sample.get("state"), "reset_at": sample.get("reset_at")}),
            )

        # monitor command
        mon_db = tmp / "mon.db"
        monitored = run("monitor", "--db", str(mon_db), "--config", str(config))
        failures += not report(
            "positive: monitor command collects and prints status", monitored.returncode == 0, monitored.stderr
        )
        if monitored.returncode == 0:
            doc = json.loads(monitored.stdout)
            failures += not report(
                "positive: monitor output includes collections and fleet status",
                "collections" in doc and "status" in doc and len(doc["collections"]) == 4,
                str(list(doc.keys())),
            )

        # partial failure does not block others
        bad_config = tmp / "bad-config.json"
        write_json(
            bad_config,
            {
                "schema_version": "metewright.config.v1",
                "seats": [
                    {
                        "provider": "claude",
                        "account": "work",
                        "seat": "primary",
                        "probes": [
                            {
                                "name": "claude-code-usage-probe",
                                "options": {
                                    "recorded_response": str(
                                        ROOT / "examples/probes/claude/recorded-usage-response.json"
                                    )
                                },
                            }
                        ],
                    },
                    {
                        "provider": "codex",
                        "account": "work",
                        "seat": "primary",
                        "probes": [
                            {
                                "name": "codex-appserver-probe",
                                "options": {"recorded_response": str(tmp / "missing.json")},
                            }
                        ],
                    },
                ],
            },
        )
        partial_db = tmp / "partial.db"
        partial = run("collect", "--db", str(partial_db), "--config", str(bad_config), "--from-config")
        if partial.returncode != 0:
            items = json.loads(partial.stdout) if partial.stdout.strip().startswith("[") else []
            ok_names = {item["probe"] for item in items if item.get("status") == "ok"}
            bad = [item for item in items if item.get("probe") == "codex-appserver-probe"]
            failures += not report(
                "positive: one failing configured probe does not block other probes",
                "claude-code-usage-probe" in ok_names and bad and bad[0]["status"] == "error",
                partial.stdout[:400],
            )
            failures += not report(
                "positive: failed probe still records sanitized failure evidence",
                any(
                    e["observation"]["signal"]["type"] == "failure_observation"
                    and e["observation"]["identity"]["provider"] == "codex"
                    for e in journal(partial_db)
                ),
            )
        else:
            failures += not report(
                "positive: one failing configured probe does not block other probes",
                False,
                "expected non-zero exit when a probe fails",
            )

        # negative: unknown probe
        unknown = tmp / "unknown.json"
        write_json(
            unknown,
            {
                "schema_version": "metewright.config.v1",
                "seats": [{"provider": "x", "seat": "s", "probes": [{"name": "nope"}]}],
            },
        )
        bad = run("collect", "--db", str(tmp / "x.db"), "--config", str(unknown), "--from-config")
        failures += not report(
            "negative: unknown configured probe is rejected",
            bad.returncode != 0 and "nope" not in bad.stdout and ("probe" in (bad.stderr + bad.stdout).lower()),
            bad.stderr + bad.stdout,
        )

        # negative: secret-like option
        secret = tmp / "secret.json"
        write_json(
            secret,
            {
                "schema_version": "metewright.config.v1",
                "seats": [
                    {
                        "provider": "x",
                        "seat": "s",
                        "probes": [{"name": "copilot-internal-user-probe", "options": {"api_key": "bad"}}],
                    }
                ],
            },
        )
        bad2 = run("collect", "--db", str(tmp / "y.db"), "--config", str(secret), "--from-config")
        failures += not report(
            "negative: secret-like or unsupported probe option is rejected",
            bad2.returncode != 0
            and (
                "secret" in (bad2.stderr + bad2.stdout).lower()
                or "not supported" in (bad2.stderr + bad2.stdout).lower()
            ),
            bad2.stderr + bad2.stdout,
        )

        # negative: no configured probes
        empty = tmp / "empty.json"
        write_json(empty, {"schema_version": "metewright.config.v1", "seats": [{"provider": "x", "seat": "s"}]})
        bad3 = run("collect", "--db", str(tmp / "z.db"), "--config", str(empty), "--from-config")
        failures += not report(
            "negative: missing configured probes fails with actionable error",
            bad3.returncode != 0 and "no configured probes" in (bad3.stderr + bad3.stdout).lower(),
            bad3.stderr + bad3.stdout,
        )

        # negative: missing probe arg without from-config
        missing = run("collect", "--db", str(tmp / "m.db"), "--config", str(config))
        failures += not report(
            "negative: collect without --probe or --from-config fails clearly",
            missing.returncode != 0 and "from-config" in (missing.stderr + missing.stdout).lower(),
            missing.stderr + missing.stdout,
        )

    if failures:
        print(f"FAIL: {failures} monitor validation case(s) failed")
        return 1
    print("PASS: all monitor validation cases passed")
    return 0


if __name__ == "__main__":
    sys.exit(main())
