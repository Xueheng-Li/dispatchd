# Changelog

All notable changes to `dispatchd` are documented in this file.

## [0.1.0] - 2026-12-27

### Added
- Headless 12-state task scheduling kernel (`CoreTaskService`, `TaskQueue`,
  `dependencies.py`, `CoreSqliteStateStore` with SQLite WAL, `EventBus`,
  `SelfRestart` exit-75 planned hot restart + `ShutdownWatchdog` wired in
  `dispatchd serve`, plus reusable `LivenessWatchdog` and `quota_wait` parser
  primitives).
- Five `@runtime_checkable` inverted plugin protocols (`ExecutorAdapter`,
  `ApprovalPolicy`, `NotifySink`, `CredentialProvider`, `StateStore`).
- Zero-configuration standard ACP adapter (`AcpRunner`) with built-in presets
  (`gemini`, `opencode`, `codebuddy`, `claude-agent-acp`, `codex-acp`), YAML
  custom profiles (`acp.profiles`), optional guardrails, and opt-in
  `ACP_PROXY_URL`.
- Native adapters for Claude Code SDK, Codex `app-server`, and generic HTTP+SSE
  remote agents.
- Compact dual-sided protocol surface: 9+1 supervisor MCP (`/mcp/supervisor/`,
  every resident schema `< 512 B`), 4-tool executor MCP (`/mcp/executor/`),
  loopback-only pure-stdlib `dispatchd-cli`, and 23-route HTTP REST + SSE API.
- Deterministic shell-tokenized approval gate (`DefaultApprovalPolicy`) across
  POSIX shells (`sh`/`bash`/`zsh`) and native Windows shells
  (`cmd /c`, `powershell`, `pwsh`) with `gate_version` optimistic locking and
  audit trail.
- Timestamped HMAC-SHA256 signed webhook sink (`WebhookNotifySink`), plus
  `SlackWebhookSink` and `FeishuWebhookSink`.
- Cross-platform daemon support (macOS, Linux, and native Windows 11 without
  WSL): `dispatchd service-template` CLI generator (`launchd`, `systemd`,
  `windows`), macOS `launchd` plist + `run-dispatchd.sh` wrapper, Linux
  `systemd --user` unit, Windows PowerShell Task Scheduler runner + XML
  template (`templates/windows/`), Windows Job Object / `taskkill /T /F`
  process-tree cleanup, and `templates/env.example`.
- Bilingual documentation (`README.md`, `README.zh-CN.md`), architecture and
  deployment guides (`docs/architecture.md`, `docs/deployment.md`), and
  explicit project boundaries (`SCOPE.md`).
- Three five-minute integration examples (`examples/openclaw-mcp/`,
  `examples/hermes-mcp/`, `examples/chat-webhook-cards/`) plus a side-by-side
  single-session ACP vs `dispatchd` control plane demo
  (`examples/acp-control-plane-demo/`).
- Automated eight-category privacy scanner (`scripts/privacy_scan.py`) and
  `gitleaks` configuration (`.gitleaks.toml`).
