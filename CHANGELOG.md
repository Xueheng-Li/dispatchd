# Changelog

All notable changes to `dispatchd` are documented in this file.

## [0.2.1] - 2026-12-28

### Fixed
- **Cross-platform adapter compatibility & privacy scan alignment** (PR #1): Deferred Codex/Claude adapter default binary resolution for Linux and Windows compatibility, and aligned `privacy_scan.py` with `.gitignore` rules to avoid false positives.

### Changed
- **Plain-language README & Markdown tables**: Rewrote the opening of `README.md` and `README.en.md` in plain language and replaced rendered text-card/comparison images with native Markdown tables.

## [0.2.0] - 2026-12-28

### Added
- **Official optional Feishu live progress card bridge (`dispatchd[feishu]`)**:
  - Isolated optional dependency (`lark-oapi>=1.4`) under `pip install "dispatchd[feishu]"`; core `dispatchd` remains zero-Feishu-dependency.
  - Pure public HTTP REST + SSE `/v1/events` client (`DispatchdApiClient`, `DispatchdControlClient`) with bounded inactivity timeouts, clean cancellation, and exponential backoff reconnect across planned exit-75 restarts.
  - Feishu Card JSON 2.0 renderer (`render_task_card`, `render_overview_card`) with strict `24 KB` UTF-8 budget, secret redaction, live tool trajectory (`task.trace`), elapsed-time heartbeat, and terminal freeze.
  - Dual operating modes via `dispatchd feishu-bridge`: default Hermes-safe `push` mode (REST-only, zero WebSocket conflict when sharing an App ID with Hermes) and zero-public-URL `interactive` WebSocket callback mode with fail-closed `ALLOWED_FEISHU_USERS` / `ALLOWED_FEISHU_TENANTS` allowlists, atomic callback deduplication, and `gate_version` optimistic locking.
  - Destination-scoped v2 state persistence (`--state-file`), serialized per-card flush ordering, and setup guide `docs/feishu-cards.md`.
- **Operator audit passthrough**: `CoreTaskService.answer_approval` and `answer_question` (and HTTP `/approval` / `/answer` routes) accept optional `actor` and `via` attribution, recording Feishu operator `open_id` (`feishu:<open_id>`) and `via="feishu_card"` in the SQLite audit log while remaining backward compatible with custom downstream service overrides.

### Fixed
- **Fast `followup` terminal refresh**: `FeishuProgressBridge._on_tasks_snapshot` now detects `round`, `finished_at`, `summary`, and `error` changes on terminal tasks so quick multi-round followups never skip card updates.
- **Interactive WebSocket readiness and supervision**: `LarkWsCardListener.wait_ready()` now verifies survival past its startup grace window (eliminating false-positive readiness on immediate handshake/auth failures), and `FeishuProgressBridge.run()` supervises WS thread liveness with bounded reconnect recovery and explicit failure escalation.
- **Feishu bridge hardening**: Added thread-safe double-checked locking to `LarkSdkTransport._ensure_sdk`, compact-budget retry on `oversized` responses in `overview` card mode, symlink rejection (`O_NOFOLLOW` / `reject_symlink=True`) for state file persistence, and unified error handling for `--env-file` loading in `dispatchd feishu-bridge`.
- **Documentation consistency**: Updated `docs/feishu-cards.md`, `README.md`, `README.en.md`, `skills/dispatchd/SKILL.md`, and `MANIFEST.in` to align with the Chinese-default `README.md` / `README.en.md` layout.

## [0.1.1] - 2026-12-28

### Fixed
- **Crash and OOM status accuracy**: `AcpRunner` and `CodexAppServerAdapter` now
  raise on unexpected EOF or non-zero subprocess exit instead of letting
  `CoreTaskService` mark crashed runs as `completed` and unblock downstream DAG
  children.
- **Case-insensitive control-file protection**: `_is_internal_control_file` now
  normalizes filenames case-insensitively and blocks `dispatchd-restart-pending`,
  `events.jsonl`, `seq`, and `.db*` variants on macOS APFS and Windows NTFS
  (preventing `CLI_AUTH.JSON` token disclosure).
- **Workspace and sensitive-read hardening**: `CoreTaskService.create_task` now
  enforces configured `work_roots` and rejects filesystem-root `workdir` values;
  `DefaultApprovalPolicy` now escalates read-only commands targeting
  `protected_paths` and blocks process-substitution/interpreter pipes,
  macOS `/private/etc` / system subpath / home deletes, `xargs`/`find -exec`
  wrappers, and `git push --delete` / `:ref` deletes.
- **Bind safety, executor MCP scoping, and terminal report immutability**:
  `dispatchd serve` now refuses `--no-auth` on non-loopback hosts unless
  `--allow-insecure-bind` is explicitly passed; `/mcp/executor/` accepts
  per-task `0600` runtime tokens on loopback strictly scoped to the bound
  `task_id`; `submit_report` rejects writes to terminal tasks.
- **POSIX process-tree teardown**: `AcpRunner` and `CodexAppServerAdapter` now
  start POSIX children in their own session (`start_new_session=True`) and
  terminate the full process group (`os.killpg`) on cancel/close so descendant
  processes are not leaked as orphans.
- **ACP turn cleanliness & standalone trace**: Removed unsolicited post-denial
  follow-up prompts and raw regex leakage in `AcpRunner`; wired standalone
  `CoreTaskService.trace` to SQLite WAL and emitted live tool-call trace nodes
  with `plan_step` and `filter` support.
- **Cross-platform `init-config` & transport hardening**: `init-config` no
  longer overrides built-in Windows/POSIX read-only command allowlists (added
  additive `extra_readonly_bins`); `HttpAgentAdapter` blocks HTTP redirects
  (`allow_redirects=False`); `ClaudeCodeAdapter` scrubs all `DISPATCHD_SERVER_*`,
  `DISPATCHD_WEBHOOK_*`, `DISPATCHD_ENV_FILE`, and `HTTP_AGENT_API_KEY` env
  vars; `CoreBearerAuth` supports ASGI `root_path` and `/health/`.
- **CLI & API validation**: Added `dispatchd --version`, concise stderr error
  reporting without raw tracebacks, `eta_minutes` / `executor` /
  `reasoning_effort` validation across lifecycle endpoints, and unified
  structured `report_not_found` 404 JSON responses.

### Documentation
- Switched default `README.md` to Chinese (moving English to `README.en.md`),
  added top-of-page copy-paste AI Agent setup prompts, bundled standard Agent
  Skill `skills/dispatchd/SKILL.md`, and embedded four high-resolution visual
  architecture/feature/highlight/comparison diagrams under `docs/visuals/`.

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
