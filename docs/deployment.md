# Cross-Platform Deployment Guide (macOS, Linux & Windows)

`dispatchd` runs as a loopback-only background user daemon (no GUI required) on
macOS (`launchd`), Linux (`systemd --user`), and native Windows (Python `3.11+`,
PowerShell supervisor + Windows Task Scheduler — no WSL required). All three platform
templates handle **exit code `75`** planned hot restarts cleanly, and
`dispatchd serve` natively loads an environment file via `--env-file` /
`DISPATCHD_ENV_FILE` without requiring shell sourcing or a source checkout.

## 1. Install `dispatchd` and Initialize Config

```bash
pip install dispatchd
dispatchd init-config
```

This creates `~/.config/dispatchd/` (`0700`) with:

- `dispatchd.yaml` — daemon bind address, pool limits, default executor, and optional webhook sink
- `approval_policy.yaml` — deterministic command/write approval policy
- `env.example` — template for secrets

Create the active `0600` environment file only if it does not already exist
(never overwrite existing secrets during upgrades):

```bash
if [ ! -f ~/.config/dispatchd/env ]; then
  umask 077
  python3 -c 'import secrets; print("DISPATCHD_SERVER_KEY=" + secrets.token_urlsafe(32))' > ~/.config/dispatchd/env
fi
chmod 600 ~/.config/dispatchd/env
```

`dispatchd serve --env-file ~/.config/dispatchd/env` refuses symlinks and any
env file readable by group or others (`mode & 0o077 != 0`).

## 2. macOS (`launchd` User Agent)

### Recommended (Works Directly After `pip install dispatchd`)

1. Create the log and LaunchAgents directories and generate a host-ready plist:

```bash
mkdir -p ~/Library/Logs/dispatchd ~/Library/LaunchAgents
dispatchd service-template \
  --platform launchd \
  -o ~/Library/LaunchAgents/io.dispatchd.server.plist
```

The generated plist launches `dispatchd serve --config ... --env-file ...`
directly so secrets remain in `~/.config/dispatchd/env` (`0600`). If you cloned
the source repository and prefer the static template, you can alternatively copy
`templates/launchd/run-dispatchd.sh` and `templates/launchd/io.dispatchd.server.plist`.

2. Load and verify the LaunchAgent:

```bash
launchctl bootstrap "gui/$(id -u)" ~/Library/LaunchAgents/io.dispatchd.server.plist
launchctl kickstart -k "gui/$(id -u)/io.dispatchd.server"
curl -s http://127.0.0.1:8420/health
```

3. Trigger a planned hot restart (exits with code `75`, immediately relaunched
   by `KeepAlive.SuccessfulExit=false`):

```bash
touch ~/.local/share/dispatchd/tasks/restart-request
```

4. Unload cleanly when stopping:

```bash
launchctl bootout "gui/$(id -u)/io.dispatchd.server"
```

## 3. Linux (`systemd --user` Service)

1. Generate and install the user unit:

```bash
mkdir -p ~/.config/systemd/user
dispatchd service-template \
  --platform systemd \
  --binary "$(command -v dispatchd)" \
  -o ~/.config/systemd/user/dispatchd.service
```

2. Enable, start, and inspect logs:

```bash
systemctl --user daemon-reload
systemctl --user enable --now dispatchd.service
systemctl --user status dispatchd.service
journalctl --user -u dispatchd.service -f
```

3. Keep the daemon running after SSH logout on headless servers:

```bash
loginctl enable-linger "$USER"
```

4. Trigger a planned hot restart (`Restart=on-failure` relaunches exit code `75`):

```bash
touch ~/.local/share/dispatchd/tasks/restart-request
```

## 4. Windows (Native Python 3.11+ & Task Scheduler)

`dispatchd` runs natively on Windows without WSL. Default directories stay under
`%LOCALAPPDATA%\dispatchd\` (non-roaming local storage outside OneDrive sync
folders):

- Config & env file: `%LOCALAPPDATA%\dispatchd\config\`
- SQLite WAL ledger & task artifacts: `%LOCALAPPDATA%\dispatchd\tasks\`
- Daemon logs: `%LOCALAPPDATA%\dispatchd\logs\`

### Step-by-Step Setup (PowerShell, No Admin Privileges Required)

1. Install `dispatchd` and initialize starter config files (supports built-in
   `gemini`, `opencode`, `codebuddy`, `claude-agent-acp`, and `codex-acp`
   presets, resolving `.exe`/`.cmd`/`.bat` shims via `PATHEXT`):

```powershell
pip install dispatchd
dispatchd init-config
```

2. Create the private `env` file (without overwriting an existing secret) and
   restrict its NTFS ACL to the current user:

```powershell
$envPath = Join-Path $env:LOCALAPPDATA "dispatchd\config\env"
if (-not (Test-Path -LiteralPath $envPath)) {
    $key = python -c "import secrets; print(secrets.token_urlsafe(32))"
    Set-Content -LiteralPath $envPath -Value "DISPATCHD_SERVER_KEY=$key" -Encoding UTF8
    icacls $envPath /inheritance:r /grant:r "${env:USERNAME}:(R,W)" | Out-Null
}
```

3. Generate and run the Windows Task Scheduler installer script (installs
   `%LOCALAPPDATA%\dispatchd\run-dispatchd.ps1` with exit-code `75` hot-restart
   relaunch and registers a user-level logon task):

```powershell
$installer = Join-Path $env:LOCALAPPDATA "dispatchd\install-dispatchd-task.ps1"
dispatchd service-template --platform windows -o $installer
powershell -NoProfile -ExecutionPolicy Bypass -File $installer
```

To run the supervisor in the current console instead of registering a Scheduled
Task:

```powershell
powershell -NoProfile -ExecutionPolicy Bypass -File $installer -RunForeground
```

4. Verify health and trigger a planned hot restart (exit code `75`, relaunched
   within 2 seconds by `run-dispatchd.ps1`):

```powershell
Invoke-RestMethod http://127.0.0.1:8420/health
New-Item -ItemType File -Force (Join-Path $env:LOCALAPPDATA "dispatchd\tasks\restart-request") | Out-Null
```

5. Uninstall the Scheduled Task when no longer needed:

```powershell
powershell -NoProfile -ExecutionPolicy Bypass -File $installer -Uninstall
```

Static reference files are also included under `templates/windows/run-dispatchd.ps1`
and `templates/windows/dispatchd-task.xml`.

## 5. Security & Operational Checklist

- **Bind loopback only (`127.0.0.1`)**: Never expose `dispatchd` directly on
  `0.0.0.0` without TLS termination and reverse-proxy access controls.
- **Protect secrets (`0600` / NTFS ACL)**: On macOS/Linux, keep
  `~/.config/dispatchd/env` and SQLite data directories readable only by the
  owning user (`UMask=0077`). On Windows, store secrets under
  `%LOCALAPPDATA%\dispatchd\config\env` with user-private NTFS permissions.
- **Keep SQLite out of cloud sync folders**: Store `DISPATCHD_DATA_DIR` on a
  local filesystem (default `~/.local/share/dispatchd/tasks` on POSIX or
  `%LOCALAPPDATA%\dispatchd\tasks` on Windows), never inside a live file-sync
  folder (such as iCloud Drive, OneDrive, or Synology Drive). Back up
  `dispatchd.db` periodically using SQLite online backup
  (`sqlite3 dispatchd.db ".backup ..."`).
- **Optional outbound proxy**: `dispatchd` never hardcodes a default proxy. Set
  `ACP_PROXY_URL` only when your ACP CLI needs an explicit proxy (`NO_PROXY`
  always preserves loopback `127.0.0.1`, `localhost`, `::1`); when unset,
  standard shell proxy variables (if any) are inherited normally.
