# Hermes Agent MCP Integration (5-Minute Quickstart)

Connect NousResearch Hermes Agent to `dispatchd`'s **9+1 compact supervisor
MCP** (`/mcp/supervisor/`) so your foreground Hermes butler can delegate long
background coding, research, and audit tasks to standard ACP, Claude Code,
Codex, or HTTP agents without blocking foreground chat.

## Step 1: Start `dispatchd`

**macOS / Linux:**

```bash
pip install dispatchd
export DISPATCHD_SERVER_KEY="$(python3 -c 'import secrets; print(secrets.token_urlsafe(32))')"
dispatchd serve --host 127.0.0.1 --port 8420
```

**Windows (PowerShell):**

```powershell
pip install dispatchd
$env:DISPATCHD_SERVER_KEY = python -c "import secrets; print(secrets.token_urlsafe(32))"
dispatchd serve --host 127.0.0.1 --port 8420
```

## Step 2: Store the Key in `~/.hermes/.env` (`0600` on POSIX / user-private on Windows)

Keep credentials out of `config.yaml` by referencing `${DISPATCHD_SERVER_KEY}`
from `~/.hermes/.env` (or `%USERPROFILE%\.hermes\.env` on Windows; see
[hermes.env.example](hermes.env.example)). Create the file under restrictive
permissions before appending:

```bash
mkdir -p ~/.hermes
(umask 077; touch ~/.hermes/.env && chmod 600 ~/.hermes/.env)
printf 'DISPATCHD_SERVER_KEY=%s\n' "$DISPATCHD_SERVER_KEY" >> ~/.hermes/.env
```

## Step 3: Mount `/mcp/supervisor/` in `~/.hermes/config.yaml`

Merge [hermes.config.example.yaml](hermes.config.example.yaml) into
`~/.hermes/config.yaml`:

```yaml
mcp_servers:
  dispatchd:
    url: "http://127.0.0.1:8420/mcp/supervisor/"
    headers:
      Authorization: "Bearer ${DISPATCHD_SERVER_KEY}"
    enabled: true
    timeout: 120
    connect_timeout: 30
```

Reload or test from Hermes:

```bash
hermes mcp test dispatchd
# Or inside an active Hermes chat:
# /reload mcp
```

## Step 4 (Optional): Add Foreground Delegation Instructions

Copy [butler_prompt_snippet.md](butler_prompt_snippet.md) into your Hermes
profile `SOUL.md` so the foreground assistant knows when to dispatch tasks to
`dispatchd`, how to chain `depends_on` prerequisites, and how to relay approval
gates to the operator.

## Step 5: Verify Locally (Offline Self-Test)

Run the end-to-end self-test script, which loads `hermes.config.example.yaml`,
expands `${DISPATCHD_SERVER_KEY}`, starts an ephemeral local `dispatchd` with
an offline ACP agent, and tests the full Hermes butler workflow (DAG
`depends_on` handoff, mid-run `steer_task`, and MCP `answer_approval`):

```bash
python examples/hermes-mcp/verify_hermes_mcp.py --self-test
```
