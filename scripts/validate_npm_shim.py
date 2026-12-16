#!/usr/bin/env python3
"""Validate the npm launcher shim at packaging/npm/bin/metewright.js.

Requirements: node on PATH (the shim's own runtime) and a POSIX-ish shell for
the fake executables (the shim under test is Node; the fakes are shell stubs).

Cases
- positive: shim delegates to a `metewright` found on PATH, forwarding args
  and exit code
- positive: $METEWRIGHT env override wins over PATH
- positive: with no metewright installed but `pipx` on PATH, the shim
  auto-installs via pipx and then delegates
- negative: a PATH entry resolving back into the shim package is skipped
  (no self-recursion)
- negative: no metewright anywhere and no pipx -> non-zero exit + install
  instructions naming the git spec

Each case prints PASS/FAIL; the script exits non-zero on any failure.
"""

import json
import os
import shutil
import stat
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SHIM = ROOT / "packaging" / "npm" / "bin" / "metewright.js"
PKG = json.loads((ROOT / "packaging" / "npm" / "package.json").read_text(encoding="utf-8"))
NODE = shutil.which("node")


def report(name, ok, detail=""):
    print(f"{'PASS' if ok else 'FAIL'} {name}{': ' + detail if detail else ''}")
    return ok


def make_exe(path, text):
    path.write_text(text)
    path.chmod(path.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)


def run_shim(args, env, timeout=30):
    return subprocess.run(
        [NODE, str(SHIM), *args], text=True, capture_output=True, timeout=timeout, env=env, check=False
    )


def base_env(home):
    env = {"PATH": str(Path(NODE).parent), "HOME": str(home), "USERPROFILE": str(home)}
    env.pop("METEWRIGHT", None)
    return env


def main():
    failures = 0
    if not NODE:
        print("FAIL: node is required to test the npm shim (not found on PATH)")
        return 1
    if not SHIM.is_file():
        print(f"FAIL: shim missing at {SHIM}")
        return 1

    with tempfile.TemporaryDirectory() as tmp:
        tmp = Path(tmp)
        node_dir = str(Path(NODE).parent)

        # --- positive: delegates to metewright on PATH -----------------------
        bindir = tmp / "pathbin"
        home = tmp / "home1"
        for d in (bindir, home):
            d.mkdir(parents=True)
        make_exe(bindir / "metewright", '#!/bin/sh\necho "MW-DELEGATE $@"\nexit 0\n')
        env = base_env(home)
        env["PATH"] = os.pathsep.join([str(bindir), node_dir])
        r = run_shim(["status", "--json"], env)
        failures += not report(
            "positive: shim delegates to PATH metewright and forwards args",
            r.returncode == 0 and "MW-DELEGATE status --json" in r.stdout,
            f"rc={r.returncode} out={r.stdout.strip()!r}",
        )

        # --- positive: $METEWRIGHT wins over PATH ----------------------------
        env_bin = tmp / "envmete"
        env_bin.mkdir()
        make_exe(env_bin / "metewright-env", '#!/bin/sh\necho "MW-ENV-DELEGATE"\nexit 0\n')
        env2 = dict(env)
        env2["METEWRIGHT"] = str(env_bin / "metewright-env")
        r = run_shim([], env2)
        failures += not report(
            "positive: $METEWRIGHT env override takes precedence over PATH",
            r.returncode == 0 and "MW-ENV-DELEGATE" in r.stdout,
            f"rc={r.returncode} out={r.stdout.strip()!r}",
        )

        # --- positive: pipx auto-install then delegates ----------------------
        bindir2 = tmp / "pathbin2"
        home2 = tmp / "home2"
        for d in (bindir2, home2):
            d.mkdir(parents=True)
        pipx_js = (
            "const fs=require('fs'),os=require('os'),path=require('path');"
            "const p=path.join(os.homedir(),'.local','bin');"
            "fs.mkdirSync(p,{recursive:true});"
            "const f=path.join(p,'metewright');"
            "fs.writeFileSync(f,'#!/bin/sh\\necho MW-PIP-DELEGATE\\n');"
            "fs.chmodSync(f,0o755);"
        )
        make_exe(bindir2 / "pipx", f'#!/bin/sh\nnode -e "{pipx_js}"\nexit 0\n')
        env3 = base_env(home2)
        env3["PATH"] = os.pathsep.join([str(bindir2), node_dir])
        r = run_shim(["serve"], env3)
        failures += not report(
            "positive: auto-installs via pipx then delegates to the new binary",
            r.returncode == 0 and "MW-PIP-DELEGATE" in r.stdout,
            f"rc={r.returncode} out={r.stdout.strip()!r} err={r.stderr.strip()[:120]!r}",
        )

        # --- negative: PATH entry that is the shim itself is skipped ---------
        bindir3 = tmp / "pathbin3"
        bindir3.mkdir()
        (bindir3 / "metewright").symlink_to(SHIM)
        realdir = tmp / "pathbin3b"
        realdir.mkdir()
        make_exe(realdir / "metewright", '#!/bin/sh\necho "MW-REAL-DELEGATE"\nexit 0\n')
        env4 = base_env(tmp / "home3")
        (tmp / "home3").mkdir()
        env4["PATH"] = os.pathsep.join([str(bindir3), str(realdir), node_dir])
        try:
            r = run_shim(["status"], env4, timeout=15)
            ok = r.returncode == 0 and "MW-REAL-DELEGATE" in r.stdout
            detail = f"rc={r.returncode} out={r.stdout.strip()!r}"
        except subprocess.TimeoutExpired:
            ok, detail = False, "timed out — shim recursed into itself"
        failures += not report(
            "negative: PATH hit resolving into the shim package is skipped (no self-recursion)",
            ok,
            detail,
        )

        # --- negative: nothing installed, no pipx -> instructions + nonzero --
        env5 = base_env(tmp / "home4")
        (tmp / "home4").mkdir()
        env5["PATH"] = node_dir
        r = run_shim(["serve"], env5)
        failures += not report(
            "negative: missing metewright + missing pipx exits non-zero with install instructions",
            r.returncode != 0 and "pipx install" in (r.stdout + r.stderr) and PKG["version"] in (r.stdout + r.stderr),
            f"rc={r.returncode} err={r.stderr.strip()[:120]!r}",
        )

        # --- negative: --shim-no-install skips the pipx path ------------------
        r = run_shim(["--shim-no-install", "serve"], env5)
        failures += not report(
            "negative: --shim-no-install disables auto-install and exits non-zero",
            r.returncode != 0 and "auto-install disabled" in (r.stdout + r.stderr),
            f"rc={r.returncode} err={r.stderr.strip()[:120]!r}",
        )

    if failures:
        print(f"FAIL: {failures} npm shim validation case(s) failed")
        return 1
    print("PASS: all npm shim validation cases passed")
    return 0


if __name__ == "__main__":
    sys.exit(main())
