# 🚀 dispatchd

**Headless Multi-Agent Task Control Plane for AI Assistants & Bots**

[简体中文](README.md) | English

## 🤖 One-Prompt Setup for Your AI Agent (Recommended)

Skip manual wiring—copy and paste the prompt below directly to your AI Agent (Claude Code, Hermes, Codex, OpenClaw, etc.) so it installs `dispatchd`, starts the daemon, connects MCP, and installs the bundled Agent Skill on its own:

```text
Please install and connect dispatchd as my headless background multi-agent task control plane:
1. Run `pip install dispatchd` and `dispatchd init-config`, create a private `0600` env file with a random `DISPATCHD_SERVER_KEY`, start `dispatchd serve` on `127.0.0.1:8420`, and verify `GET http://127.0.0.1:8420/health` returns ok.
2. Add the supervisor MCP endpoint `http://127.0.0.1:8420/mcp/supervisor/` (`Authorization: Bearer <DISPATCHD_SERVER_KEY>`) to your MCP configuration.
3. Read and install the official bundled Agent Skill at repo path `skills/dispatchd/SKILL.md` (Raw URL: https://raw.githubusercontent.com/Xueheng-Li/dispatchd/main/skills/dispatchd/SKILL.md).
4. Run a quick self-check with `list_tasks` and `list_executors`, then report readiness and available executors.
```

> Bundled standard Agent Skill: [skills/dispatchd/SKILL.md](skills/dispatchd/SKILL.md) | [GitHub Raw URL](https://raw.githubusercontent.com/Xueheng-Li/dispatchd/main/skills/dispatchd/SKILL.md)

`dispatchd` is a lightweight, persistent Python daemon and library that gives
upstream AI assistants (such as OpenClaw and Hermes Agent) and chat bots
(Feishu / Lark, Slack, Telegram, Discord) a reliable, auditable control plane
for running long-lived background agent tasks.

Instead of building another desktop IDE, terminal multiplexer, or web Kanban
board, `dispatchd` focuses exclusively on **headless orchestration
reliability**:

![dispatchd Core Features Overview](https://raw.githubusercontent.com/Xueheng-Li/dispatchd/main/docs/visuals/02-features.png)

- 🔄 **Persistent 12-state scheduler**: Single-file SQLite WAL ledger with
  dual-pool concurrency (`interactive` and `background`), prerequisite DAG
  handoffs, mid-run steering, cooperative cancellation, and optimistic-locked
  approval/question gates.
- 🔌 **Standard ACP first**: Zero-configuration `AcpRunner` speaking standard
  Agent Client Protocol (stdio JSON-RPC 2.0) with built-in presets for Gemini
  CLI (`gemini --acp`), OpenCode (`opencode acp`), CodeBuddy (`codebuddy --acp`),
  `claude-agent-acp`, and `codex-acp`, plus native adapters for Claude Code SDK,
  Codex `app-server`, and generic HTTP+SSE agents.
- 🛡️ **Deterministic approval gate**: Cross-platform shell-tokenized command
  (POSIX `sh`/`bash`/`zsh` plus native Windows `powershell`/`pwsh`/`cmd /c`)
  and workspace write checks driven by YAML policy, without OS sandbox lock-in
  or LLM guessing.
- 🧰 **Compact dual-sided MCP + CLI**: Upstream supervisor MCP compacted to
  **9 primitives + 1 discovery tool** (every tool schema `< 512 B`); downstream
  executor MCP locked to **4 safety-boundary tools**, with low-frequency
  reporting offloaded to a zero-dependency `dispatchd-cli`.
- 🔔 **Signed webhooks, SSE & Feishu live progress cards**: Real-time Server-Sent Events (`/v1/events`), timestamped HMAC-SHA256 webhooks (`X-Dispatchd-Signature`) with retry and redirect blocking, plus the optional `dispatchd[feishu]` bridge (`dispatchd feishu-bridge`) for in-place Feishu Card JSON 2.0 progress cards (Hermes-safe `push` default plus zero-public-URL `interactive` WebSocket approval controls).
- ♻️ **Planned restart & resilience primitives**: Planned hot restarts (exit
  code `75` with one-shot `dispatchd-restart-pending` marker) and
  `ShutdownWatchdog` wired in `dispatchd serve`, plus reusable
  `LivenessWatchdog` and provider quota-reset parser primitives (`quota_wait`)
  for host applications.

## 📦 Installation & One-Command Start

Requires Python `3.11+` on **macOS, Linux, or native Windows** (no WSL required).

```bash
pip install dispatchd

# Optional Claude Code SDK adapter support
pip install "dispatchd[claude]"

# Optional Feishu live progress card bridge (no public server required)
pip install "dispatchd[feishu]"
```

From a local source checkout:

```bash
pip install -e ".[dev]"
```

### ⚡ One-Command Local Startup

Make sure the external agent CLI you plan to dispatch to (for example `gemini`,
`opencode`, `codebuddy`, `claude-agent-acp`, `codex-acp`, `claude`, or `codex`)
is installed and authenticated on your machine. Start the daemon immediately
with zero required configuration (generates an ephemeral local Bearer key on
stderr if `DISPATCHD_SERVER_KEY` is unset):

**macOS / Linux:**

```bash
export DISPATCHD_SERVER_KEY="$(python3 -c 'import secrets; print(secrets.token_urlsafe(32))')"
dispatchd serve --host 127.0.0.1 --port 8420
```

**Windows (PowerShell):**

```powershell
$env:DISPATCHD_SERVER_KEY = python -c "import secrets; print(secrets.token_urlsafe(32))"
dispatchd serve --host 127.0.0.1 --port 8420
```

For persistent configuration and policy customization:

```bash
dispatchd init-config
# macOS / Linux:
dispatchd serve --config ~/.config/dispatchd/dispatchd.yaml --env-file ~/.config/dispatchd/env
# Windows (PowerShell):
# dispatchd serve --config "$env:LOCALAPPDATA\dispatchd\config\dispatchd.yaml" --env-file "$env:LOCALAPPDATA\dispatchd\config\env"
```

Dispatch and control tasks from another terminal (reusing the same `DISPATCHD_SERVER_KEY`):

```bash
dispatchd health
dispatchd dispatch --title "Audit API" --brief "Inspect routes and report findings" --workdir /path/to/repo
dispatchd list
dispatchd status 1
dispatchd steer 1 "Also check error response codes"
dispatchd approval 1 once --version 1
```

## 🔗 Five-Minute Integration Examples

Every example below includes copy-paste configuration and an executable offline
self-test script verified against a live `dispatchd` server:

| Integration | What You Get | Directory |
|:--|:--|:--|
| **OpenClaw MCP** | Mount the 9+1 compact supervisor MCP (`streamable-http`) in `openclaw.json` or via `openclaw mcp set` | [examples/openclaw-mcp/](examples/openclaw-mcp/README.md) |
| **Hermes Agent MCP** | Mount `/mcp/supervisor/` in `~/.hermes/config.yaml` using `${DISPATCHD_SERVER_KEY}` plus delegation prompt snippet | [examples/hermes-mcp/](examples/hermes-mcp/README.md) |
| **Feishu Live Progress Cards (`dispatchd[feishu]`)** | Subscribe to `/v1/events` SSE and refresh Feishu Card JSON 2.0 progress cards in place; supports Hermes-safe `push` mode (default, zero WS conflict) and zero-public-URL `interactive` WebSocket button controls | [docs/feishu-cards.md](docs/feishu-cards.md) |
| **Feishu / Slack Webhook + Interactive Approval Cards** | Verify `X-Dispatchd-Signature`, render Feishu Schema 2.0 & Slack Block Kit approval cards, and resolve gates with `gate_version` optimistic locking | [examples/chat-webhook-cards/](examples/chat-webhook-cards/README.md) |
| **Single-Session ACP vs `dispatchd` Control Plane** | Side-by-side runnable demo contrasting raw stdio ACP CLI execution with DAG handoff, approval gates, steering, webhooks, and SQLite persistence | [examples/acp-control-plane-demo/](examples/acp-control-plane-demo/README.md) |

## 🏗️ Architecture & Five Inverted Plugin Protocols

`dispatchd` separates its pure headless scheduling kernel from host-specific
extensions through five `@runtime_checkable` Python `Protocol` interfaces in
`dispatchd.protocols`. See [docs/architecture.md](docs/architecture.md) for the
complete architecture specification and state machine diagram.

![dispatchd System Architecture](https://raw.githubusercontent.com/Xueheng-Li/dispatchd/main/docs/visuals/01-architecture.png)

| Protocol | Built-In Standalone Default | Downstream Host Extension Point |
|:--|:--|:--|
| `ExecutorAdapter` | `AcpRunner`, `ClaudeCodeAdapter`, `CodexAppServerAdapter`, `HttpAgentAdapter` | Custom agent runners or subscription guardrails |
| `ApprovalPolicy` | `DefaultApprovalPolicy` (YAML shortlist) | Custom organizational approval workflows |
| `NotifySink` | `NullNotifySink`, `WebhookNotifySink`, `SlackWebhookSink`, `FeishuWebhookSink` | Voice assistants, mobile push, custom chat cards |
| `CredentialProvider` | `NullCredentialProvider` (disabled by default) | Encrypted blind credential vault (planned v0.2 `dispatchd[vault]`) |
| `StateStore` | `CoreSqliteStateStore` (SQLite WAL), `CoreJsonStateStore` | Host projection hooks and extended preference codecs |

### 🌐 Core Design Highlights & Compact Dual-Sided Protocol Surface

![dispatchd Core Design Highlights](https://raw.githubusercontent.com/Xueheng-Li/dispatchd/main/docs/visuals/03-highlights.png)

- **Upstream Supervisor MCP (`/mcp/supervisor/`)**: 9 core primitives
  (`dispatch_task`, `list_tasks`, `task_status`, `steer_task`, `pause_task`,
  `resume_task`, `cancel_task`, `answer_approval`, `answer_question`) plus 1
  discovery tool (`dispatch_tool`). Every resident tool schema stays below
  `512 B`. Both `/mcp/supervisor` and `/mcp/supervisor/` are accepted without
  redirecting POST requests.
- **Downstream Executor MCP (`/mcp/executor/`)**: Locked to 4 safety-boundary
  tools (`submit_report`, `ask_user`, `credential_use`, `push_qr_login`) enforced
  on both discovery and invocation in standalone `dispatchd serve`. Low-frequency
  reporting (`report_progress`, `report_file`, `wait_answer`, `get_report`,
  `task_status`, `get_credential_meta`) runs over pure-stdlib `dispatchd-cli`
  authenticated by a per-task `0600` runtime token file on loopback HTTP only.

## 🖥️ Cross-Platform Background Service (macOS, Linux & Windows)

Generate or copy a ready-to-install user service definition supporting planned
exit-code `75` hot restarts. See [docs/deployment.md](docs/deployment.md) for
complete setup, logging, and upgrade instructions.

```bash
# macOS LaunchAgent (stdout or write directly to ~/Library/LaunchAgents/)
dispatchd service-template --platform launchd

# Linux systemd --user service
dispatchd service-template --platform systemd

# Windows Task Scheduler + PowerShell supervisor installer
dispatchd service-template --platform windows -o "$env:LOCALAPPDATA\dispatchd\install-dispatchd-task.ps1"
```

Static templates are also provided under:

- macOS: `templates/launchd/io.dispatchd.server.plist` and `templates/launchd/run-dispatchd.sh`
- Linux: `templates/systemd/dispatchd.service`
- Windows: `templates/windows/run-dispatchd.ps1` and `templates/windows/dispatchd-task.xml`
- Environment variables: `templates/env.example`

## 🔧 Standard ACP Profiles & Optional Proxy

`AcpRunner` runs standard ACP agents with zero vendor lock-in and zero default
proxy:

```python
from dispatchd.adapters import AcpProfile, AcpRunner

# Built-in presets: "gemini", "opencode", "codebuddy", "claude-agent-acp", "codex-acp"
runner = AcpRunner(cwd="/path/to/repo", profile=AcpProfile.preset("codebuddy"))
```

Custom ACP profiles can also be registered directly in `dispatchd.yaml` under
`acp.profiles` (referencing a YAML file such as `templates/acp_agy_profile.yaml`
or an inline command mapping). `dispatchd` never hardcodes a default proxy:
when `ACP_PROXY_URL` or `proxy_url` is set, it injects proxy variables while
preserving loopback `NO_PROXY`; otherwise it inherits the operator's normal
shell environment unchanged.

## 🧭 Positioning Comparison & Project Scope

![dispatchd vs Related Multi-Agent & Queue Projects](https://raw.githubusercontent.com/Xueheng-Li/dispatchd/main/docs/visuals/04-comparison.png)

`dispatchd` is intentionally headless. Desktop GUIs, TUI dashboards, terminal
multiplexers, web Kanban boards, Git worktree/PR bots, and personal assistant
subsystems are out of scope and PRs adding them will be declined. Please read
[SCOPE.md](SCOPE.md) before opening a feature proposal or pull request.

## 🔒 Security, Testing & Privacy Gate

```bash
pytest -q
python scripts/privacy_scan.py --repo . --check-git
gitleaks detect --source . --config .gitleaks.toml
```

## 📄 License

Licensed under the [Apache License 2.0](LICENSE).
