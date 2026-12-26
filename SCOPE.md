# Project Scope (`SCOPE.md`)

`dispatchd` is a **headless multi-agent background task control plane** for AI
assistants (such as OpenClaw and Hermes Agent) and chat bots (Slack, Feishu,
Telegram, Discord).

This document defines what belongs in `dispatchd` and what is intentionally out
of scope so the core kernel stays small, reliable, and maintainable.

## In Scope

1. **Core Scheduling Kernel**
   - Persistent 12-state task lifecycle backed by single-file SQLite WAL storage.
   - Dual-pool concurrency control (`interactive` and `background`) with
     same-session exclusion.
   - Prerequisite DAG validation, cycle detection, and automatic context handoff.
   - Mid-run steering, queued steer flushing, cooperative cancellation, and
     graceful restart recovery (exit code 75 with one-shot restart markers).
   - Provider quota-exhaustion detection and automatic reset-time resumption.

2. **Standard Executor Adapters**
   - Zero-configuration standard ACP (Agent Client Protocol) runner supporting
     any stdio JSON-RPC ACP agent (`gemini --acp`, `opencode acp`,
     `claude-agent-acp`, `codex-acp`, or custom commands).
   - Native adapters for Claude Code SDK, Codex `app-server`, and generic
     HTTP+SSE agent servers.
   - Optional configuration templates for environment-specific guardrails or
     proxies (`ACP_PROXY_URL`) without hardcoding them in the kernel.

3. **Compact Dual-Sided Protocol Surface**
   - Upstream supervisor MCP surface compacted to 9 high-frequency primitives
     plus 1 on-demand discovery/dispatch tool (`dispatch_tool`), with every
     resident tool parameter schema kept under 512 bytes.
   - Downstream executor MCP surface locked to 4 protocol and safety-boundary
     tools (`submit_report`, `ask_user`, `credential_use`, `push_qr_login`),
     with low-frequency reporting routed through a pure-stdlib CLI
     (`dispatchd-cli`) authenticated by a `0600` per-task runtime token.
   - Standard HTTP REST + SSE API with Bearer authentication.

4. **Deterministic Approval Gate & Plugin Inversion**
   - Five runtime-checkable Python `Protocol` interfaces (`ExecutorAdapter`,
     `ApprovalPolicy`, `NotifySink`, `CredentialProvider`, `StateStore`).
   - Lightweight config-driven deterministic command/write approval shortlist
     with optimistic locking (`gate_version`) and audit logging.
   - Signed HTTP Webhook (`X-Dispatchd-Signature`) and chat webhook sinks.

5. **Cross-Platform Daemon Operations**
   - Portable macOS `launchd` and Linux `systemd` user-service templates,
     standard `XDG_DATA_HOME` / `DISPATCHD_DATA_DIR` paths, and clean
     `pyproject.toml` packaging.

## Out of Scope (PRs Will Be Declined)

To prevent scope creep and keep maintenance sustainable, the following are
explicitly **not** part of `dispatchd`:

- **Desktop GUIs, TUI dashboards, terminal multiplexers, or web Kanban boards**:
  `dispatchd` is strictly headless. Human interfaces belong in upstream
  assistants, chat bots, or separate client repositories consuming the HTTP+SSE
  API.
- **Git worktree automation and PR/CI review bots**: Full developer ADE suites
  already specialize in automated PR loops. `dispatchd` manages task lifecycles
  and leaves repository branching workflows to executors or host wrappers.
- **Personal assistant features**: Voice pipelines, calendar sync, personal
  memory stores, meeting transcription, family accounts, or private relay
  routing must live in downstream host applications that depend on `dispatchd`
  as a library.
- **LLM-in-the-loop approval guessing or OS-specific sandbox wrappers**:
  Core approvals stay deterministic, auditable, and portable. Host applications
  can plug in custom `ApprovalPolicy` implementations if needed.
- **Hardcoded personal paths, private domains, or vendor-specific proxies**:
  All configuration must be neutral, environment-driven, and pass CI privacy
  and secret scanning with zero findings.

## Roadmap Boundaries

- **v0.1**: Headless kernel, standard ACP / Claude / Codex / HTTP adapters,
  9+1 supervisor MCP, 4-tool executor MCP + `dispatchd-cli`, deterministic
  approval shortlist, HMAC webhooks, and cross-platform daemon templates.
- **v0.2 (planned optional extra)**: `dispatchd[vault]` for local Fernet `0600`
  blind credential execution and exact-byte secret scrubbing.
- **v0.3 (deferred)**: Optional workflow DAG orchestration and recurring
  schedule plugins, contingent on community demand.
