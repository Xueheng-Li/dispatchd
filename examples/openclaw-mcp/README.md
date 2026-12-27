# OpenClaw MCP Integration (5-Minute Quickstart)

Mount `dispatchd`'s compact **9+1 supervisor MCP** (`/mcp/supervisor/`) into
OpenClaw over Streamable HTTP so OpenClaw can schedule long-running background
tasks, track status, steer active runs, and resolve approval gates without
blocking the foreground chat.

Every resident tool schema stays below `512 B` so mounting `dispatchd` adds
minimal token overhead to OpenClaw's tool list.

## Step 1: Start `dispatchd`

Make sure the external agent CLI you plan to dispatch to (such as `gemini`,
`opencode`, `codebuddy`, `claude-agent-acp`, or `codex-acp`) is installed and
authenticated.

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

## Step 2: Register `dispatchd` in OpenClaw

### Option A: `openclaw.json` (JSON / JSON5 Primary Format)

Merge [openclaw.mcp.example.json](openclaw.mcp.example.json) into your
OpenClaw configuration file:

```json
{
  "mcp": {
    "servers": {
      "dispatchd": {
        "url": "http://127.0.0.1:8420/mcp/supervisor/",
        "transport": "streamable-http",
        "headers": {
          "Authorization": "Bearer ${DISPATCHD_SERVER_KEY}"
        }
      }
    }
  }
}
```

### Option B: YAML Conversion Reference

[openclaw.mcp.example.yaml](openclaw.mcp.example.yaml) provides an equivalent
YAML representation as a conversion reference for YAML-templated setups.

### Option C: OpenClaw CLI (Preserving Environment Placeholder)

```bash
openclaw mcp set dispatchd '{
  "url": "http://127.0.0.1:8420/mcp/supervisor/",
  "transport": "streamable-http",
  "headers": {
    "Authorization": "Bearer ${DISPATCHD_SERVER_KEY}"
  }
}'
openclaw mcp doctor dispatchd --probe
```

> Note: `dispatchd` accepts both `/mcp/supervisor/` and `/mcp/supervisor`
> without issuing a `307` redirect on `POST`, so `Authorization` headers are
> always preserved.

## Step 3: Verify Locally (Offline Self-Test)

Run the bundled verification script to spawn a local `dispatchd` instance,
parse `openclaw.mcp.example.json`, exercise the full MCP lifecycle handshake
(`initialize` → `notifications/initialized` → `tools/list` → `tools/call`), and
verify every resident tool schema stays under `512 B`:

```bash
python examples/openclaw-mcp/verify_openclaw_mcp.py --self-test
```

To run a read-only discovery probe against an already-running daemon (add
`--dispatch-smoke` only if you also want to enqueue a smoke task):

```bash
python examples/openclaw-mcp/verify_openclaw_mcp.py \
  --url http://127.0.0.1:8420/mcp/supervisor/
```

## Exposed 9+1 Supervisor Tools

- **9 Resident Primitives**: `dispatch_task`, `list_tasks`, `task_status`,
  `steer_task`, `pause_task`, `resume_task`, `cancel_task`, `answer_approval`,
  `answer_question`.
- **1 Discovery Tool**: `dispatch_tool(action="list"|"help"|"call", ...)` for
  low-frequency operations (`retry_task`, `followup_task`, `set_task_model`,
  `set_permission_mode`, `release_dependencies`, `hide_task`, `list_executors`,
  `get_prefs`, `set_prefs`, `get_report`, `read_file`).
