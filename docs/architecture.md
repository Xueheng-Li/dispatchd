# dispatchd Architecture

`dispatchd` is a lightweight background multi-agent task scheduler for AI
assistants and chat bots. It runs without a GUI and is designed as both a
standalone daemon (`dispatchd serve`) and an embeddable Python library
(`CoreTaskService` + `create_core_router`).

## 1. High-Level Topology

```
  Upstream Assistants & Bots
  (OpenClaw / Hermes / Feishu / Slack / CLI)
        │
        │  MCP Streamable HTTP (/mcp/supervisor/, 9+1 tools, <512 B/tool)
        │  HTTP REST + SSE (/v1/tasks, /v1/events, Bearer auth)
        ▼
  ┌──────────────────────────────────────────────────────────────────┐
  │                    dispatchd Background Scheduler                │
  │                                                                  │
  │  CoreTaskService (12-state FSM, dual pools, DAG, steer queue)    │
  │   ├── StateStore          (CoreSqliteStateStore, SQLite WAL)     │
  │   ├── ApprovalPolicy      (DefaultApprovalPolicy, shell tokens)  │
  │   ├── NotifySink          (EventBus + SSE + HMAC Webhooks)       │
  │   ├── CredentialProvider  (Null default; v0.2 blind vault extra) │
  │   └── SelfRestart / QuotaWait (exit 75 hot restart, auto-resume) │
  └──────────────────────────┬───────────────────────────────────────┘
                             │
     ┌───────────────────────┼───────────────────────┐
     │ ExecutorAdapter       │ Executor MCP (4 tools)│ Loopback CLI
     │ (ACP / CC / Codex /   │ /mcp/executor/        │ /v1/cli/exec
     │  HTTP+SSE)            │                       │ (0600 token)
     ▼                       ▼                       ▼
  Background Agents (Gemini CLI, OpenCode, Claude Code, Codex, HTTP)
```

## 2. Twelve-State Task Lifecycle

Every task is persisted atomically in SQLite WAL (`dispatchd.db`, single source
of truth) and transitions through 12 states:

- **Waiting / Scheduling**: `waiting_deps` (blocked on prerequisite tasks, does
  not consume concurrency slots), `queued` (eligible for dispatch), `paused`,
  `pausing`.
- **Active Execution**: `running`, `waiting_approval` (paused on an escalated
  command/write gate with monotonic `gate_version`), `waiting_answer` (paused on
  `ask_user` with timeout fallback to `default`), `cancelling`.
- **Terminal**: `completed`, `failed`, `interrupted`, `cancelled`.

### Dual-Pool Concurrency & Prerequisite DAG

- `TaskQueue` manages two independent slot limits: `max_active` (interactive
  user-initiated tasks) and `max_scheduled` (background/scheduled tasks), while
  enforcing same-session exclusion so two tasks never mutate the same external
  session concurrently.
- `dependencies.py` validates `depends_on` references on creation (rejecting
  unknown references and dependency cycles). When all prerequisites reach
  `completed`, the waiting task receives structured handoff summaries from its
  parents and automatically enters `queued`.

## 3. Five Inverted Plugin Protocols

All host-specific behaviors live behind five `@runtime_checkable` interfaces in
`src/dispatchd/protocols.py`:

1. **`ExecutorAdapter`**: Unifies bidirectional agent lifecycle (`connect`,
   `send`, `steer`, `interrupt`, `raw_events`, `set_model`,
   `set_permission_mode`, `close`). Built-in adapters:
   - `AcpRunner`: Standard stdio JSON-RPC 2.0 ACP client with built-in presets
     (`gemini`, `opencode`, `codebuddy`, `claude-agent-acp`, `codex-acp`),
     YAML custom profiles, opt-in guardrails (`AcpGuardrailConfig`), and opt-in
     proxy (`ACP_PROXY_URL`).
   - `ClaudeCodeAdapter`: Official `claude-agent-sdk` wrapper (optional extra
     `dispatchd[claude]`).
   - `CodexAppServerAdapter`: Codex JSON-RPC `app-server` subprocess driver.
   - `HttpAgentAdapter`: Generic REST + SSE remote agent runner.
2. **`ApprovalPolicy`**: Evaluates commands (`decide_command`), file writes
   (`decide_write`), and pending escalation callbacks (`on_pending`).
   `DefaultApprovalPolicy` parses compound POSIX and Windows (`powershell`,
   `pwsh`, `cmd /c`) commands, strips wrappers (`env`, `nice`, `timeout`, shell
   keywords, command substitutions), enforces a hard-deny shortlist
   (`sudo`/`su`/`runas`/`gsudo`, `git push --force`, `curl|sh`, `irm|iex`,
   `format`, root/system deletes), allows safe read-only commands and in-workdir
   writes (hardened against Windows `\\?\` / device paths / ADS), and escalates
   ambiguous actions to human confirmation with optimistic locking (`gate_version`).
3. **`NotifySink`**: Receives lifecycle events (`emit_event`), terminal
   outcomes (`notify_terminal`), escalated approval gates (`notify_gate`), and
   executor questions (`notify_question`). `WebhookNotifySink` signs payloads
   using `HMAC-SHA256(secret, "{timestamp}.{body}")`, attaches
   `X-Dispatchd-Timestamp` and `X-Dispatchd-Signature`, retries transient
   failures, and blocks HTTP redirects to mitigate SSRF.
4. **`CredentialProvider`**: Abstracts blind server-side credential execution
   (`use`, `get_meta`, `request_input`) and exact-byte secret scrubbing
   (`scrub_text`). Disabled by default (`NullCredentialProvider`) in v0.1; the
   encrypted Fernet `0600` vault plugin is scheduled for v0.2 (`dispatchd[vault]`).
5. **`StateStore`**: Persists tasks, counters, preferences, audit records, and
   events with nested savepoint transactions (`transaction`, `after_commit`,
   `on_rollback`). `CoreSqliteStateStore` is the default WAL implementation.

## 4. Compact Dual-Sided Protocol Surface

### Supervisor Side (`/mcp/supervisor/`)

Large MCP servers bloat assistant context windows and trigger schema truncation.
`CompactSupervisorMCP` keeps the resident surface fixed at **9 primitives + 1
discovery tool**, with every `inputSchema` compacted below `512 B`:

- **9 Resident Primitives**: `dispatch_task`, `list_tasks`, `task_status`,
  `steer_task`, `pause_task`, `resume_task`, `cancel_task`, `answer_approval`,
  `answer_question`.
- **1 Discovery Tool**: `dispatch_tool(action="list"|"help"|"call", ...)`
  exposes low-frequency controls (`retry_task`, `followup_task`,
  `set_task_model`, `set_permission_mode`, `release_dependencies`, `hide_task`,
  `list_executors`, `get_prefs`, `set_prefs`, `get_report`, `read_file`).

### Executor Side (`/mcp/executor/` + `dispatchd-cli`)

- **4 Resident Safety-Boundary MCP Tools**: `submit_report`, `ask_user`,
  `credential_use`, `push_qr_login` (all `< 512 B`).
- **Zero-Dependency Runtime CLI (`dispatchd-cli`)**: Handles `progress update`,
  `file report`, `ask wait`, `report get`, `task status`, and `cred get` over
  loopback-only HTTP (`POST /v1/cli/exec`) using a per-task `0600`
  `cli_auth.json` token that is revoked automatically when the task finishes.
  Cross-task `task_id` forgery, non-loopback peers, HTTP redirects, and
  internal control file reads (`cli_auth.json`, `dispatchd.db*`, etc.) are
  strictly rejected.

## 5. Planned Hot Restart & Quota Primitives

- **Planned Hot Restart (`selfrestart.py`)**: Touching `<data_dir>/restart-request`
  writes a one-shot `dispatchd-restart-pending` marker, arms `ShutdownWatchdog`
  (22 s hard bound alongside Uvicorn's 20 s graceful shutdown), closes open SSE
  streams, and exits with status code `75`. Process managers (`launchd` with
  `SuccessfulExit=false`, `systemd` with `Restart=on-failure`, or the Windows
  PowerShell supervisor under Task Scheduler) relaunch the daemon immediately. On standalone startup, the marker is consumed atomically
  and `CoreTaskService` re-dispatches previously active tasks from SQLite state
  while marking interrupted interactive gates explicitly (full session-ID
  reattachment is left to host adapters that persist external session handles).
- **Liveness & Quota Primitives (`selfrestart.py`, `quota_wait.py`)**: The
  package also exports `LivenessWatchdog` and provider quota-exhaustion reset
  parsers (`quota_wait.py`) as tested building blocks for host applications and
  custom scheduler policies.

## 6. Host Reverse-Dependency Pattern

Production assistants can embed `dispatchd` without forking the core:

1. Declare `dispatchd>=0.1.0` in the host's `pyproject.toml`.
2. Subclass `CoreTaskService` or instantiate it directly with custom plugin
   implementations (`ApprovalPolicy`, `NotifySink`, `CredentialProvider`,
   `ExecutorAdapter` factories).
3. Mount `create_core_router(service, hooks=CoreRouterHooks(...))` onto the
   host's FastAPI application alongside any host-specific routes.
