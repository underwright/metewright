#!/usr/bin/env python3
import json
import os
import socket
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def report(name, ok, detail=""):
    print(f"{'PASS' if ok else 'FAIL'} {name}{': ' + detail if detail else ''}")
    return ok


def run(cmd, timeout=30, cwd=None, env=None):
    return subprocess.run(cmd, text=True, capture_output=True, timeout=timeout, cwd=cwd, env=env, check=False)


def request_json(url):
    try:
        with urllib.request.urlopen(url, timeout=2) as response:
            return response.status, json.loads(response.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        return exc.code, json.loads(exc.read().decode("utf-8"))


def free_port():
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def main():
    failures = 0
    quickstart_path = ROOT / "docs" / "operator-quickstart.md"
    quickstart = quickstart_path.read_text(encoding="utf-8") if quickstart_path.is_file() else ""
    docs_ok = all(
        phrase in quickstart
        for phrase in [
            "pipx install 'git+https://github.com/underwright/metewright.git@v0.1.0'",
            "pipx upgrade metewright",
            "metewright init",
            "metewright serve",
            "metewright attest",
            "no credentials",
            "security-privacy-baseline.md",
            "python scripts/validate_packaging.py",
        ]
    )
    failures += not report(
        "positive: operator quickstart documents install, upgrade, configure, serve, and query", docs_ok
    )

    with tempfile.TemporaryDirectory() as tmp:
        tmp_path = Path(tmp)
        wheelhouse = tmp_path / "wheelhouse"
        wheelhouse.mkdir()
        build = run(
            [sys.executable, "-m", "pip", "wheel", str(ROOT), "-w", str(wheelhouse)],
            timeout=180,
            cwd=ROOT,
        )
        wheels = list(wheelhouse.glob("metewright-0.1.0-*.whl"))
        build_ok = build.returncode == 0 and len(wheels) == 1
        failures += not report("positive: package builds a versioned wheel", build_ok, build.stderr[-1200:])

        if build_ok:
            with zipfile.ZipFile(wheels[0]) as wheel:
                names = set(wheel.namelist())
            contents_ok = (
                any(name.endswith("metewright/schemas/observation.schema.json") for name in names)
                and any(name.endswith("metewright/schemas/model-catalog-import.schema.json") for name in names)
                and any(name.endswith("metewright/schemas/model-catalog-override.schema.json") for name in names)
                and any(name.endswith("metewright/cli.py") for name in names)
                and any(name.endswith("metewright/dashboard.html") for name in names)
            )
        else:
            contents_ok = False
        failures += not report(
            "positive: wheel includes CLI, observation/model-catalog schemas, and dashboard package data", contents_ok
        )

        venv = tmp_path / "venv"
        create_venv = run([sys.executable, "-m", "venv", str(venv)], timeout=60)
        python_bin = venv / "bin" / "python"
        metewright_bin = venv / "bin" / "metewright"
        install = (
            run(
                [
                    str(python_bin),
                    "-m",
                    "pip",
                    "install",
                    "--no-index",
                    "--find-links",
                    str(wheelhouse),
                    "metewright==0.1.0",
                ],
                timeout=180,
            )
            if create_venv.returncode == 0
            else create_venv
        )
        install_ok = install.returncode == 0 and metewright_bin.is_file()
        failures += not report(
            "positive: clean environment installs package and console script without network access",
            install_ok,
            f"returncode={install.returncode}\n" + install.stderr[-1000:] + install.stdout[-1000:],
        )
        if not install_ok:
            print("FAIL: packaging validation cannot continue without installed CLI")
            print("FAIL: 3 packaging validation case(s) failed")
            return 1

        home = tmp_path / "home"
        home.mkdir()
        env = dict(os.environ, HOME=str(home))
        db = tmp_path / "operator.db"
        config = tmp_path / "config.json"

        def cli(*args, timeout=15):
            return run([str(metewright_bin), *args], timeout=timeout, env=env)

        version = cli("--version")
        failures += not report(
            "positive: installed CLI reports its package version",
            version.returncode == 0 and version.stdout.strip() == "metewright 0.1.0",
            version.stderr + version.stdout,
        )

        init = cli("init", "--config", str(config))
        init_ok = init.returncode == 0 and config.is_file() and '"claude-code-usage-probe"' in config.read_text()
        failures += not report(
            "positive: init writes credential-free starter config", init_ok, init.stderr + init.stdout
        )
        init_again = cli("init", "--config", str(config))
        failures += not report(
            "negative: init refuses to overwrite existing config without explicit force",
            init_again.returncode != 0 and "--force" in init_again.stderr,
            init_again.stderr,
        )

        empty = cli("status", "--db", str(db), "--config", str(config))
        empty_ok = empty.returncode == 0
        if empty_ok:
            body = json.loads(empty.stdout)
            empty_ok = (
                body["fleet"]["configured_seat_count"] == 1
                and body["fleet"]["observation_count"] == 0
                and body["seats"][0]["state"] == "unknown"
                and body["seats"][0]["observation_count"] == 0
            )
        failures += not report(
            "positive: quickstart status shows configured seat with empty evidence as unknown",
            empty_ok,
            empty.stderr + empty.stdout,
        )

        attest = cli(
            "attest",
            "--db",
            str(db),
            "--config",
            str(config),
            "--provider",
            "claude",
            "--account",
            "work",
            "--seat",
            "primary",
            "--state",
            "available",
            "--reason",
            "operator smoke test",
        )
        availability = cli(
            "availability", "--db", str(db), "--config", str(config), "--provider", "claude", "--seat", "primary"
        )
        manual_ok = attest.returncode == 0 and availability.returncode == 0
        if manual_ok:
            body = json.loads(availability.stdout)
            manual_ok = (
                body["snapshot"]["state"]["value"] == "available"
                and body["snapshot"]["state"]["provenance"]["kind"] == "manual"
                and body["freshness"]["fresh"] is True
            )
        failures += not report(
            "positive: manual observation flows into fresh availability in the clean installation",
            manual_ok,
            attest.stderr + availability.stderr + availability.stdout,
        )

        port = free_port()
        server = subprocess.Popen(
            [
                str(metewright_bin),
                "serve",
                "--db",
                str(db),
                "--config",
                str(config),
                "--host",
                "127.0.0.1",
                "--port",
                str(port),
            ],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            env=env,
        )
        try:
            base = f"http://127.0.0.1:{port}"
            started = False
            for _ in range(50):
                if server.poll() is not None:
                    break
                try:
                    code, _body = request_json(base + "/v1/status")
                    started = code == 200
                    break
                except (OSError, json.JSONDecodeError):
                    time.sleep(0.1)
            query = urllib.parse.urlencode({"provider": "claude", "seat": "primary"})
            code, body = request_json(base + "/v1/availability?" + query) if started else (0, {})
            serve_ok = (
                started
                and code == 200
                and body.get("snapshot", {}).get("state", {}).get("value") == "available"
                and body.get("freshness", {}).get("fresh") is True
            )
        finally:
            server.terminate()
            try:
                server.communicate(timeout=5)
            except subprocess.TimeoutExpired:
                server.kill()
                server.communicate(timeout=5)
        failures += not report("positive: clean installation runs serve and answers HTTP availability", serve_ok)

        invalid = cli(
            "status",
            "--db",
            str(tmp_path / "invalid.db"),
            "--config",
            str(ROOT / "examples" / "config" / "invalid-secret-key.json"),
        )
        failures += not report(
            "negative: invalid secret-bearing config fails fast with actionable error",
            invalid.returncode != 0 and "secret-like keys are forbidden" in invalid.stderr,
            invalid.stderr,
        )

    if failures:
        print(f"FAIL: {failures} packaging validation case(s) failed")
        return 1
    print("PASS: all packaging validation cases passed")
    return 0


if __name__ == "__main__":
    sys.exit(main())
