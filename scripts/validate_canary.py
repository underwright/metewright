#!/usr/bin/env python3
"""Canary validator (gh-70): functional calls prove a seat actually works.

Positive: a fake harness returning `OK` -> seat_state available with
provenance functional.
Negative: a fake harness emitting `{"error":{"code":"AUTHENTICATION"}}` at
exit 0 -> classified auth_expired, not ok (the pplx footgun); a billing agent
without `canary: true` is refused before any call is made.
"""

import json
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))


def report(name, ok, detail=""):
    print(f"{'PASS' if ok else 'FAIL'} {name}{': ' + detail if detail else ''}")
    return ok


def cli():
    exe = Path(sys.executable).with_name("metewright")
    return [str(exe)] if exe.is_file() else [shutil.which("metewright") or "metewright"]


def run_canary(db, cfg):
    return subprocess.run(
        [*cli(), "canary", "--db", str(db), "--config", str(cfg)],
        text=True,
        capture_output=True,
        timeout=90,
        check=False,
    )


def journal_rows(db):
    proc = subprocess.run([*cli(), "journal", "--db", str(db)], text=True, capture_output=True, timeout=30, check=False)
    return [j["observation"] for j in json.loads(proc.stdout)]


def write_config(path, seats):
    path.write_text(json.dumps({"schema_version": "metewright.config.v1", "seats": seats}))


def seat(probe, options):
    return {
        "provider": "test",
        "account": "a",
        "seat": "s",
        "probes": [{"name": probe, "options": options}],
    }


def main() -> int:
    failures = 0
    with tempfile.TemporaryDirectory() as tmpdir:
        tmp = Path(tmpdir)
        ok_bin = tmp / "fake-ok"
        ok_bin.write_text("#!/usr/bin/env sh\necho OK\n")
        auth_bin = tmp / "fake-auth"
        auth_bin.write_text('#!/usr/bin/env sh\necho \'{"error":{"code":"AUTHENTICATION","message":"bad key"}}\'\n')
        ok_bin.chmod(0o755)
        auth_bin.chmod(0o755)

        # Case 1 (positive): healthy canary -> functional seat_state available.
        cfg = tmp / "ok.json"
        write_config(cfg, [seat("kilo-usage-probe", {"probe_bin": str(ok_bin)})])
        proc = run_canary(tmp / "ok.db", cfg)
        rows = journal_rows(tmp / "ok.db")
        functional_states = [
            o["signal"]["facts"]["state"]
            for o in rows
            if o["signal"]["type"] == "seat_state" and o["provenance"]["kind"] == "functional"
        ]
        failures += not report(
            "healthy canary -> functional seat_state available",
            proc.returncode == 0 and functional_states == ["available"],
            f"rc={proc.returncode} states={functional_states}",
        )

        # Case 2 (negative): error-envelope JSON at exit 0 -> auth_expired.
        cfg = tmp / "auth.json"
        write_config(cfg, [seat("kilo-usage-probe", {"probe_bin": str(auth_bin)})])
        proc = run_canary(tmp / "auth.db", cfg)
        result = json.loads(proc.stdout)[0]
        failures += not report(
            "exit-0 error envelope classified auth_expired, not ok",
            proc.returncode == 2 and result["status"] == "error" and result["error_class"] == "auth_expired",
            f"rc={proc.returncode} class={result.get('error_class')}",
        )

        # Case 3 (negative): billing agent without opt-in is refused before
        # any call — the fake binary must never execute.
        marker = tmp / "called"
        spy = tmp / "spy"
        spy.write_text(f'#!/usr/bin/env sh\ntouch "{marker}"\necho OK\n')
        spy.chmod(0o755)
        cfg = tmp / "billing.json"
        write_config(cfg, [seat("perplexity-usage-probe", {"probe_bin": str(spy)})])
        proc = run_canary(tmp / "billing.db", cfg)
        result = json.loads(proc.stdout)[0]
        failures += not report(
            "billing canary refused without canary: true (no call made)",
            result["status"] == "skipped" and "billing" in result["detail"] and not marker.exists(),
            f"status={result['status']}",
        )

        # Case 4 (positive): billing opt-in permits the call.
        cfg = tmp / "billing-optin.json"
        write_config(cfg, [seat("perplexity-usage-probe", {"probe_bin": str(spy), "canary": True})])
        proc = run_canary(tmp / "billing2.db", cfg)
        result = json.loads(proc.stdout)[0]
        failures += not report(
            "billing canary with canary:true executes",
            result["status"] == "ok" and marker.exists(),
            f"status={result['status']}",
        )

        # Case 5 (negative): qoder's micro-prompt burns plan credits, so its
        # canary is billing-classed and must refuse without `canary`: true.
        marker_q = tmp / "called-qoder"
        spy_q = tmp / "spy-qoder"
        spy_q.write_text(f'#!/usr/bin/env sh\ntouch "{marker_q}"\necho OK\n')
        spy_q.chmod(0o755)
        cfg = tmp / "qoder.json"
        write_config(cfg, [seat("qoder-usage-probe", {"probe_bin": str(spy_q)})])
        proc = run_canary(tmp / "qoder.db", cfg)
        result = json.loads(proc.stdout)[0]
        failures += not report(
            "qoder canary refused without canary: true (no credit burned)",
            result["status"] == "skipped" and "billing" in result["detail"] and not marker_q.exists(),
            f"status={result['status']}",
        )

        # Case 6 (positive): qoder opt-in permits the call.
        cfg = tmp / "qoder-optin.json"
        write_config(cfg, [seat("qoder-usage-probe", {"probe_bin": str(spy_q), "canary": True})])
        proc = run_canary(tmp / "qoder2.db", cfg)
        result = json.loads(proc.stdout)[0]
        failures += not report(
            "qoder canary with canary:true executes",
            result["status"] == "ok" and marker_q.exists(),
            f"status={result['status']}",
        )

        # Case 7: daily cap enforcement — pre-set cap of 1, second call skips.
        cfg = tmp / "cap.json"
        write_config(
            cfg,
            [seat("kilo-usage-probe", {"probe_bin": str(ok_bin), "canary_max_calls_per_day": 1})],
        )
        run_canary(tmp / "cap.db", cfg)
        proc = run_canary(tmp / "cap.db", cfg)
        result = json.loads(proc.stdout)[0]
        failures += not report(
            "second canary within 24h hits the daily budget cap",
            result["status"] == "skipped" and "budget" in result["detail"],
            f"status={result['status']} detail={result.get('detail')}",
        )

    print(f"\n{'ALL PASS' if not failures else f'{failures} FAILURE(S)'}")
    return 0 if not failures else 1


if __name__ == "__main__":
    sys.exit(main())
