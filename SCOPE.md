# Project Scope (`SCOPE.md`)

`dispatchd` is a **background multi-agent task scheduler** (with no GUI) for AI
assistants (such as OpenClaw and Hermes Agent) and chat bots (Feishu / Lark,
Slack, Telegram, Discord). It lets foreground assistants hand off long jobs to
multiple local or remote AI tools reliably.

This document defines what belongs in `dispatchd` and what is intentionally out
of scope so the core kernel stays small, reliable, auditable, and sustainable
to maintain.

## In Scope

1. **Core Scheduling Kernel**
   - Persistent 12-state task lifecycle backed by single-file SQLite WAL storage.
   - Dual-pool concurrency control (`interactive` and `background`) with
     same-session exclusion.
   - Prerequisite DAG validation, cycle detection, and automatic context handoff.
   - Mid-run steering, queued steer flushing, cooperative cancellation, and
     planned hot restart signaling (exit code `75` with one-shot
     `dispatchd-restart-pending` marker) plus reusable watchdog and
     quota-reset parser primitives.

2. **Standard Executor Adapters**
   - Zero-configuration standard ACP (Agent Client Protocol) runner supporting
     any stdio JSON-RPC 2.0 ACP agent (`gemini --acp`, `opencode acp`,
     `claude-agent-acp`, `codex-acp`, or custom commands via `acp.profiles`).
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

5. **Cross-Platform Daemon Operations, Minimal Examples & Optional Chat Card Bridges**
   - Portable macOS `launchd`, Linux `systemd`, and Windows Task Scheduler
     user-service templates, standard `XDG_DATA_HOME` / `DISPATCHD_DATA_DIR`
     paths, clean `pyproject.toml` packaging, and minimal headless integration
     examples (MCP configs, webhook card bridges).
   - Thin, opt-in chat-card bridge extras (such as `dispatchd[feishu]`) that
     install chat SDKs strictly as optional extras without polluting core
     dependencies, consume only the public HTTP REST + SSE `/v1/events` API,
     and keep the scheduler kernel completely headless.

## Out of Scope (PRs Will Be Declined)

To prevent scope creep and avoid competing with full desktop developer IDEs,
pull requests in the following categories will be declined. Build them as
separate repositories consuming `dispatchd`'s HTTP+SSE API or five plugin
`Protocol` interfaces instead:

| Category | Status | Recommended Alternative |
|:--|:--|:--|
| **Desktop GUIs, Electron/Swift/Tauri apps, mobile apps** | Declined | Build a separate client against `GET /v1/tasks`, `GET /v1/events` (SSE), and `POST /v1/tasks/...` |
| **Web Kanban boards, browser dashboards, admin portals** | Declined | Consume the REST + SSE API from an external web frontend |
| **TUI dashboards or terminal multiplexers (`tmux` wrappers)** | Declined | Use `dispatchd` CLI subcommands or write a standalone TUI client |
| **Git worktree automation and PR/CI review bots** | Declined | Handle branching/PR loops inside the executor prompt, repo scripts, or a host wrapper |
| **Personal assistant subsystems** (voice pipelines, calendars, meeting transcription, personal memory graphs, family multi-tenant apps) | Declined | Depend on `dispatchd` as a library and inject custom plugins via the five `Protocol` interfaces |
| **LLM-in-the-loop approval guessing or OS-specific sandbox wrappers** | Declined | Keep core approvals deterministic and portable; inject a custom `ApprovalPolicy` in your host if needed |
| **Hardcoded personal paths, private domains, or vendor-specific proxies** | Declined | Use `XDG_DATA_HOME`, `DISPATCHD_*`, `ACP_PROXY_URL`, and neutral RFC 5737 examples |

## 中文范围声明摘要

`dispatchd` 专注**后台多工具任务调度与管理**（不提供图形界面）。以下五类贡献欢迎提交 PR：标准 ACP 与多执行者适配器改进、确定性审批门禁加固、跨平台守护进程模板（macOS / Linux / Windows）、不污染核心依赖的可选聊天卡片桥接插件（如基于公开 HTTP REST + SSE 接口的 `dispatchd[feishu]`）与签名 Webhook 示例、测试与文档完善。

以下类别明确属于范围之外，相关 PR 将直接拒收：桌面图形界面（GUI）、网页看板与后台管理界面、终端 TUI 面板或 `tmux` 复用器、Git 工作树与 PR 自动审查机器人、个人语音管家或日程/会议/记忆专属子系统、依赖大模型猜测的审批逻辑，以及硬编码个人路径或私有代理的配置。如需人机界面或业务定制，请在外围仓库消费 `dispatchd` 的 HTTP+SSE 接口或通过五组 `Protocol` 插件协议反向依赖接入。

## Roadmap Boundaries

- **v0.1**: Headless kernel, standard ACP / Claude / Codex / HTTP adapters,
  9+1 supervisor MCP, 4-tool executor MCP + `dispatchd-cli`, deterministic
  approval shortlist, HMAC webhooks, cross-platform daemon templates, optional
  `dispatchd[feishu]` live progress card bridge, and five-minute integration
  examples.
- **v0.2 (planned optional extra)**: `dispatchd[vault]` for local Fernet `0600`
  blind credential execution and exact-byte secret scrubbing.
- **v0.3 (deferred)**: Optional workflow DAG orchestration and recurring
  schedule plugins, contingent on community demand.
