#!/usr/bin/env python3
"""Post-publish validator for the metewright PyPI release (gh-151).

manual-only for pre-merge CI: requires the PyPI release already to exist;
`release.yml` invokes this validator after trusted publishing instead.

Positive cases: the PyPI JSON API reports the released version matching
pyproject.toml, and `pip download metewright` resolves the release.
Negative case: an intentionally nonexistent pin still fails resolution —
proves the positive path is not vacuously passing.

Requirements: network access to pypi.org + pip. No fixtures.
Prints PASS/FAIL per check; exits non-zero on any failure.
"""

import json
import subprocess
import sys
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]

failures = 0


def report(name, ok, detail=""):
    global failures
    if not ok:
        failures += 1
    print(f"{'PASS' if ok else 'FAIL'} {name}{': ' + detail if detail else ''}")


def pyproject_version():
    for line in (ROOT / "pyproject.toml").read_text().splitlines():
        if line.strip().startswith("version"):
            return line.split("=", 1)[1].strip().strip('"').strip("'")
    return None


def run(cmd, timeout=120):
    return subprocess.run(cmd, text=True, capture_output=True, timeout=timeout, check=False)


def main():
    want = pyproject_version()
    report("pyproject version readable", bool(want), want or "")

    # Positive: PyPI JSON API reports the release
    try:
        with urllib.request.urlopen("https://pypi.org/pypi/metewright/json", timeout=15) as r:
            data = json.loads(r.read().decode())
        latest = data["info"]["version"]
        releases = list(data.get("releases", {}))
        report("metewright registered on PyPI", True, f"latest={latest} releases={releases}")
        report("PyPI version matches pyproject.toml", latest == want, f"pypi={latest} local={want}")
    except Exception as e:
        report("metewright registered on PyPI", False, str(e))
        return 1

    # Positive: pip resolves + downloads the release
    dl = run([sys.executable, "-m", "pip", "download", "--no-deps", "-d", "/tmp/mw-pypi-check", "metewright"])
    report(
        "pip download metewright resolves",
        dl.returncode == 0,
        (dl.stdout + dl.stderr).strip().splitlines()[-1] if (dl.stdout + dl.stderr).strip() else "",
    )

    # Negative: an impossible pin must fail
    bad = run([sys.executable, "-m", "pip", "download", "--no-deps", "-d", "/tmp/mw-pypi-check", "metewright==0.0.0"])
    report("nonexistent pin metewright==0.0.0 still fails", bad.returncode != 0)

    print("FAIL: %d check(s) failed" % failures if failures else "PASS: metewright PyPI release validated")
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())
