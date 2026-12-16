# metewright (npm launcher shim)

This package reserves the `metewright` name on npm and provides `npx metewright`
for Node-centric environments. The metewright CLI itself is **Python** — this
shim delegates to a real install rather than reimplementing it.

## Behavior

1. `$METEWRIGHT` env var → used as the binary path (explicit override).
2. `metewright` on `PATH` → exec'd with your args, stdio and exit code passed through.
3. `~/.local/bin/metewright` → the pipx default location.
4. Nothing found → auto-installs via `pipx install 'git+https://github.com/underwright/metewright.git@v<version>'`
   when `pipx` is on PATH; otherwise prints the install command and exits non-zero.

`--shim-no-install` disables the auto-install step. All other arguments pass
through to the real CLI untouched.

## Install the real CLI

```bash
pipx install 'git+https://github.com/underwright/metewright.git@v0.1.0'
metewright serve --host 127.0.0.1 --port 8780
```

Full documentation: https://github.com/underwright/metewright
