#!/usr/bin/env node
/*
 * metewright npm launcher shim.
 *
 * The real metewright CLI is Python (pipx/git install). This package reserves
 * the `metewright` name on npm and delegates:
 *   1. $METEWRIGHT explicit binary path
 *   2. `metewright` on PATH (skipping this shim itself to avoid recursion)
 *   3. ~/.local/bin/metewright (pipx default)
 * If nothing is installed and `pipx` is available, it installs from the git
 * tag matching this package version, then delegates. `--shim-no-install`
 * disables the auto-install.
 */
"use strict";

const { spawnSync } = require("child_process");
const fs = require("fs");
const os = require("os");
const path = require("path");

const PKG = require("../package.json");
const PKG_DIR = path.resolve(__dirname, "..");
const INSTALL_SPEC = `git+https://github.com/underwright/metewright.git@v${PKG.version}`;
const NAMES = process.platform === "win32" ? ["metewright.exe", "metewright.cmd", "metewright"] : ["metewright"];

const passthrough = [];
let autoInstall = true;
for (const arg of process.argv.slice(2)) {
  if (arg === "--shim-no-install") autoInstall = false;
  else passthrough.push(arg);
}

function isSelf(candidate) {
  try {
    return fs.realpathSync(candidate).startsWith(PKG_DIR + path.sep);
  } catch {
    return false;
  }
}

function* candidates() {
  if (process.env.METEWRIGHT) yield process.env.METEWRIGHT;
  for (const dir of (process.env.PATH || "").split(path.delimiter)) {
    if (!dir) continue;
    for (const name of NAMES) yield path.join(dir, name);
  }
  yield path.join(os.homedir(), ".local", "bin", "metewright");
}

function resolve() {
  for (const candidate of candidates()) {
    try {
      fs.accessSync(candidate, fs.constants.X_OK);
      if (!isSelf(candidate)) return candidate;
    } catch {
      /* not executable here */
    }
  }
  return null;
}

function delegate(bin) {
  const result = spawnSync(bin, passthrough, {
    stdio: "inherit",
    shell: process.platform === "win32",
    env: process.env,
  });
  if (result.error) {
    console.error(`metewright: failed to launch ${bin}: ${result.error.message}`);
    process.exit(1);
  }
  if (result.signal) process.kill(process.pid, result.signal);
  process.exit(result.status ?? 1);
}

function findOnPath(name) {
  for (const dir of (process.env.PATH || "").split(path.delimiter)) {
    if (!dir) continue;
    const p = path.join(dir, name);
    try {
      fs.accessSync(p, fs.constants.X_OK);
      return p;
    } catch {
      /* keep looking */
    }
  }
  return null;
}

function install() {
  const pipx = findOnPath("pipx");
  if (!pipx) {
    console.error(`metewright: CLI not installed and pipx not found on PATH.`);
    console.error(`Install Python's pipx first (https://pipx.pypa.io), then run:`);
    console.error(`  pipx install '${INSTALL_SPEC}'`);
    process.exit(1);
  }
  console.error(`metewright: not installed — installing via pipx (${INSTALL_SPEC})`);
  const result = spawnSync(pipx, ["install", INSTALL_SPEC], { stdio: "inherit", env: process.env });
  if (result.status !== 0) {
    console.error(`metewright: pipx install failed (${result.status}). Retry manually:`);
    console.error(`  pipx install '${INSTALL_SPEC}'`);
    process.exit(result.status ?? 1);
  }
}

const bin = resolve();
if (bin) delegate(bin);
if (!autoInstall) {
  console.error(`metewright: CLI not installed (auto-install disabled). Install with:`);
  console.error(`  pipx install '${INSTALL_SPEC}'`);
  process.exit(1);
}
install();
const installed = resolve();
if (!installed) {
  console.error("metewright: install completed but binary not found; check pipx output above.");
  process.exit(1);
}
delegate(installed);
