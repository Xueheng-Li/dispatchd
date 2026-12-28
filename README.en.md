# 🚀 dispatchd

**Background multi-agent task scheduler for AI assistants and chat bots: keep your foreground chat responsive while multiple AI coding and execution tools run reliably in the background.**

[简体中文](README.md) | English

## 💡 What `dispatchd` Is and Why You Need It

**What it is.** `dispatchd` is a lightweight background task scheduler that runs on your own machine. It sits behind your foreground AI assistant (such as OpenClaw, Hermes Agent, or a Feishu, Slack, Telegram, or Discord bot) and dispatches long-running work to local or remote AI tools like Claude Code, Codex, Gemini CLI, OpenCode, and CodeBuddy.

**When you use it.** Whenever you ask an assistant from your phone, a chat room, or your main conversation window to handle work that takes several minutes or longer—such as refactoring code, investigating a bug, writing a research report, running a full test suite, or chaining multi-step tasks—you do not have to sit in front of a terminal or manage multiple CLI windows by hand.

**What goes wrong without it.** First, if your foreground chat tries to run heavy work directly, the conversation blocks until the job finishes and you cannot discuss anything else. Second, launching several AI tools at once gets messy quickly because nothing tracks queue order or task dependencies, and a disconnect or reboot can wipe out progress. Third, giving an agent unrestricted shell and file access is risky, whereas approving every single command manually at a terminal is exhausting. Fourth, once you step away from your computer, you have no live visibility into progress and no easy way to jump in and adjust the instructions mid-run.

**How `dispatchd` solves these problems.** Because heavy jobs move into a persistent background service, your foreground assistant replies right away and stays free to chat while `dispatchd` queues parallel runs and hands off finished parent summaries and files to dependent follow-up tasks automatically. For shell commands and file edits, a rule-based approval gate auto-allows safe reads and workspace edits, blocks dangerous commands outright, and asks you to confirm borderline actions. In addition, every task state is persisted in a local SQLite database so upgrades or restarts never lose history, and you can track live progress or send mid-run steering instructions directly from your chat app.

## 🤖 One-Prompt Setup for Your AI Agent (Recommended)

Skip manual wiring—copy and paste the prompt below directly to your AI Agent (Claude Code, Hermes, Codex, OpenClaw, etc.) so it installs `dispatchd`, starts the daemon, connects MCP, and installs the bundled Agent Skill on its own:

```text
Please install and connect dispatchd as my background multi-agent task scheduler:
1. Run `pip install dispatchd` and `dispatchd init-config`, create a private `0600` env file with a random `DISPATCHD_SERVER_KEY`, start `dispatchd serve` on `127.0.0.1:8420`, and verify `GET http://127.0.0.1:8420/health` returns ok.
2. Add the supervisor MCP endpoint `http://127.0.0.1:8420/mcp/supervisor/` (`Authorization: Bearer <DISPATCHD_SERVER_KEY>`) to your MCP configuration.
3. Read and install the official bundled Agent Skill at repo path `skills/dispatchd/SKILL.md` (Raw URL: https://raw.githubusercontent.com/Xueheng-Li/dispatchd/main/skills/dispatchd/SKILL.md).
4. Run a quick self-check with `list_tasks` and `list_executors`, then report readiness and available executors.
```

> Bundled standard Agent Skill: [skills/dispatchd/SKILL.md](skills/dispatchd/SKILL.md) | [GitHub Raw URL](https://raw.githubusercontent.com/Xueheng-Li/dispatchd/main/skills/dispatchd/SKILL.md)

## ✨ Core Capabilities

`dispatchd` is a persistent Python daemon and embeddable scheduling library focused on reliable background execution, deterministic safety checks, and crash-safe recovery, without building another desktop IDE or terminal multiplexer.

![dispatchd Core Features Overview](https://raw.githubusercontent.com/Xueheng-Li/dispatchd/main/docs/visuals/02-features.png)

- 🔄 **Parallel queues, automatic multi-step handoffs, and crash-safe state**: Interactive user requests (`interactive` pool) and scheduled background jobs (`background` pool) run under separate concurrency limits so routine batch jobs never starve urgent tasks. In addition, multi-step tasks support prerequisite DAG dependencies that pass finished summaries and artifacts to downstream tasks automatically, plus mid-run steering and cooperative cancellation. Under the hood, a single-file SQLite WAL store tracks a 12-state task lifecycle with `gate_version` optimistic locking on approval and question gates.
- 🔌 **One interface for multiple AI tools with no vendor lock-in**: Mix and match local or remote AI CLIs without maintaining custom wrapper code for each vendor. `AcpRunner` speaks standard Agent Client Protocol (stdio JSON-RPC 2.0) out of the box with five built-in presets for Gemini CLI (`gemini --acp`), OpenCode (`opencode acp`), CodeBuddy (`codebuddy --acp`), `claude-agent-acp`, and `codex-acp`, alongside native adapters for Claude Code SDK, Codex `app-server`, and generic HTTP+SSE remote agents.
- 🛡️ **Rule-based command and file approval without OS lock-in**: Safe read-only commands and in-workspace edits pass automatically, destructive or privileged commands are rejected immediately, and ambiguous operations pause for human confirmation. Implementation relies on cross-platform shell tokenization (POSIX `sh`/`bash`/`zsh` plus native Windows `powershell`/`pwsh`/`cmd /c`) and a YAML policy shortlist, avoiding both OS-specific sandbox lock-in and LLM guessing.
- 🧰 **Compact tool surface that preserves assistant context**: To keep foreground assistant prompts lean and avoid tool-schema truncation, the upstream supervisor MCP stays fixed at **9 core primitives + 1 discovery tool** (every tool schema `< 512 B`). Meanwhile, the downstream executor MCP is locked to **4 safety-boundary tools**, while low-frequency progress updates and file reports run through the zero-dependency `dispatchd-cli` with a per-task `0600` runtime token.
- 🔔 **Live progress updates and approvals right in chat**: Integrates cleanly with external bots via real-time Server-Sent Events (`/v1/events`) and timestamped HMAC-SHA256 signed webhooks (`X-Dispatchd-Signature`) with retry and redirect blocking. Furthermore, the optional `dispatchd[feishu]` bridge (`dispatchd feishu-bridge`) updates Feishu Card JSON 2.0 progress cards in place—using a Hermes-safe `push` mode by default and an optional zero-public-URL `interactive` WebSocket mode for button approvals.
- ♻️ **Smooth planned restarts and long-running resilience**: Upgrade or reconfigure the daemon without dropping task history. `dispatchd serve` wires exit-code `75` planned hot restarts (via a one-shot `dispatchd-restart-pending` marker) and `ShutdownWatchdog` graceful shutdown bounds, and also exports reusable `LivenessWatchdog` and provider quota-reset parsers (`quota_wait`) for host applications.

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

Make sure the external agent CLI you plan to dispatch to (for example `gemini`, `opencode`, `codebuddy`, `claude-agent-acp`, `codex-acp`, `claude`, or `codex`) is installed and authenticated on your machine. You can start the daemon immediately with zero required configuration. If `DISPATCHD_SERVER_KEY` is unset, the daemon prints an ephemeral local Bearer key to stderr:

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

Every example below includes copy-paste configuration and an executable offline self-test script verified against a live `dispatchd` server:

| Integration | What You Get | Directory |
|:--|:--|:--|
| **OpenClaw MCP** | Mount the 9+1 compact supervisor MCP (`streamable-http`) in `openclaw.json` or via `openclaw mcp set` | [examples/openclaw-mcp/](examples/openclaw-mcp/README.md) |
| **Hermes Agent MCP** | Mount `/mcp/supervisor/` in `~/.hermes/config.yaml` using `${DISPATCHD_SERVER_KEY}` plus delegation prompt snippet | [examples/hermes-mcp/](examples/hermes-mcp/README.md) |
| **Feishu Live Progress Cards (`dispatchd[feishu]`)** | Subscribe to `/v1/events` SSE and refresh Feishu Card JSON 2.0 progress cards in place; supports Hermes-safe `push` mode (default, zero WS conflict) and zero-public-URL `interactive` WebSocket button controls | [docs/feishu-cards.md](docs/feishu-cards.md) |
| **Feishu / Slack Webhook + Interactive Approval Cards** | Verify `X-Dispatchd-Signature`, render Feishu Schema 2.0 & Slack Block Kit approval cards, and resolve gates with `gate_version` optimistic locking | [examples/chat-webhook-cards/](examples/chat-webhook-cards/README.md) |
| **Single-Session ACP vs `dispatchd` Scheduler Demo** | Side-by-side runnable demo contrasting raw stdio ACP CLI execution with DAG handoff, rule-based approvals, steering, webhooks, and SQLite persistence | [examples/acp-control-plane-demo/](examples/acp-control-plane-demo/README.md) |

## 🏗️ Architecture & Five Pluggable Interfaces

`dispatchd` separates its core scheduling engine from host-specific integrations through five `@runtime_checkable` Python `Protocol` interfaces in `dispatchd.protocols`. As a result, you can swap out executors, approval policies, notification channels, or storage backends without modifying core scheduling code. See [docs/architecture.md](docs/architecture.md) for the complete architecture specification and state machine diagram.

![dispatchd System Architecture](https://raw.githubusercontent.com/Xueheng-Li/dispatchd/main/docs/visuals/01-architecture.png)

| Protocol | Built-In Standalone Default | Downstream Host Extension Point |
|:--|:--|:--|
| `ExecutorAdapter` | `AcpRunner`, `ClaudeCodeAdapter`, `CodexAppServerAdapter`, `HttpAgentAdapter` | Custom agent runners or subscription guardrails |
| `ApprovalPolicy` | `DefaultApprovalPolicy` (YAML shortlist) | Custom organizational approval workflows |
| `NotifySink` | `NullNotifySink`, `WebhookNotifySink`, `SlackWebhookSink`, `FeishuWebhookSink` | Voice assistants, mobile push, custom chat cards |
| `CredentialProvider` | `NullCredentialProvider` (disabled by default) | Encrypted blind credential vault (planned v0.2 `dispatchd[vault]`) |
| `StateStore` | `CoreSqliteStateStore` (SQLite WAL), `CoreJsonStateStore` | Host projection hooks and extended preference codecs |

### 🌐 Key Engineering Decisions & Compact Dual-Sided Protocol

| Design Choice | Mechanism | Practical Payoff |
|:--|:--|:--|
| **Compact dual-sided protocol** | High-frequency controls stay in resident MCP, while low-frequency actions use on-demand discovery or pure-stdlib CLI | Cuts model context overhead and prevents tool schema truncation |
| **Deterministic shell-tokenized approvals** | Cross-platform POSIX / Windows command parsing plus a YAML shortlist and `gate_version` optimistic locking | Portable safety enforcement without OS sandbox lock-in or LLM guessing |
| **Standard ACP first + five plugin protocols** | Scheduling kernel decoupled from hosts via ACP and five `@runtime_checkable` Python `Protocol` interfaces | Zero vendor lock-in; runs either as a standalone daemon or an embedded library |
| **Single-file persistence with zero brokers** | SQLite WAL ledger paired with exit-code `75` planned hot restarts and native OS service templates | No Redis, Docker, or message queue required; survives planned upgrades cleanly |

Exact protocol endpoints and resident tool boundaries:

- **Upstream Supervisor MCP (`/mcp/supervisor/`)**: 9 core primitives (`dispatch_task`, `list_tasks`, `task_status`, `steer_task`, `pause_task`, `resume_task`, `cancel_task`, `answer_approval`, `answer_question`) plus 1 discovery tool (`dispatch_tool`). Every resident tool schema stays below `512 B`, and both `/mcp/supervisor` and `/mcp/supervisor/` are accepted without issuing POST `307` redirects.
- **Downstream Executor MCP (`/mcp/executor/`)**: Locked to 4 safety-boundary tools (`submit_report`, `ask_user`, `credential_use`, `push_qr_login`) enforced on both discovery and invocation in standalone `dispatchd serve`. Low-frequency reporting (`report_progress`, `report_file`, `wait_answer`, `get_report`, `task_status`, `get_credential_meta`) runs over pure-stdlib `dispatchd-cli` authenticated by a per-task `0600` runtime token file on loopback HTTP only.

## 🖥️ Cross-Platform Background Service (macOS, Linux & Windows)

Generate or copy a ready-to-install user service definition supporting planned exit-code `75` hot restarts. See [docs/deployment.md](docs/deployment.md) for complete setup, logging, and upgrade instructions.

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

`AcpRunner` runs standard ACP agents with zero vendor lock-in and zero default proxy:

```python
from dispatchd.adapters import AcpProfile, AcpRunner

# Built-in presets: "gemini", "opencode", "codebuddy", "claude-agent-acp", "codex-acp"
runner = AcpRunner(cwd="/path/to/repo", profile=AcpProfile.preset("codebuddy"))
```

Custom ACP profiles can also be registered directly in `dispatchd.yaml` under `acp.profiles` (referencing a YAML file such as `templates/acp_agy_profile.yaml` or an inline command mapping). `dispatchd` never hardcodes a default proxy. When `ACP_PROXY_URL` or `proxy_url` is set, it injects proxy variables while preserving loopback `NO_PROXY`. Otherwise, it inherits the operator's normal shell environment unchanged.

## 🧭 How `dispatchd` Compares & Project Scope

Comparing `dispatchd` against four common tool categories across the same five dimensions shows where it fits:

| Dimension | `dispatchd` (Background Multi-Agent Scheduler) | Agent Workflow Frameworks (LangGraph / CrewAI / AutoGen) | Distributed Task Queues (Temporal / Celery) | Desktop & Terminal Dashboards (Conductor / Claude Squad / Vibe Kanban) |
|:--|:--|:--|:--|:--|
| **Primary Job** | Let AI assistants and chat bots hand off and manage long background runs across multiple AI tools | Orchestrate LLM API calls and multi-role conversation graphs inside application code | Execute general-purpose enterprise background jobs and microservice workflows | Give developers at a screen a visual workbench or multi-pane terminal |
| **Deployment Footprint** | Single-file SQLite, one command to start, no Redis or message broker | Requires building your own service, often paired with Postgres and Redis in production | Requires dedicated clusters, brokers, or specialized databases | Tied to a local desktop GUI, browser dashboard, or `tmux` session |
| **Tool & Agent Support** | Standard ACP first, unifying multiple external AI coding and execution CLIs | Focused on in-app LLM API calls and Python/JS node functions | Focused on generic code functions with no native ACP or MCP support | Usually wraps a small set of coding CLIs and local Git worktrees |
| **Safety & Human Approvals** | Cross-platform shell parsing + YAML policy, optimistic locking, and chat approval cards | Graph breakpoints or callbacks, but no unified shell command safety gate | Low-level async signals only; approval logic and chat cards must be built from scratch | Relies on local desktop prompts or manual terminal confirmation |
| **Persistence & Recovery** | Full task lifecycle stored on disk with planned hot restarts that preserve history | Needs external checkpoint storage; in-memory runs can be lost on disconnect | Strong cluster-grade durability, but high setup and operations overhead | Vulnerable to desktop app closure or dropped terminal sessions |

In short, `dispatchd` stands out in three ways:

- **Complements coding agents and visual dashboards instead of replacing them**: It does not compete with your favorite coding CLI or desktop UI. Instead, it fills the gap between foreground chat assistants and reliable long-running background agents.
- **Zero external infrastructure to run**: Built on Python `3.11+` for native macOS, Linux, and Windows, so you can start scheduling without deploying Docker, Redis, or message brokers.
- **Built for AI assistants and chat tools from day one**: Compact MCP endpoints, standard ACP adapters, real-time SSE, and signed webhooks plug directly into OpenClaw, Hermes Agent, Feishu, Slack, and custom bots.

### What Is Out of Scope

To keep the core service small, reliable, and easy to maintain, `dispatchd` focuses solely on background task scheduling, multi-agent execution, rule-based approvals, and status delivery, with no built-in graphical interface. Therefore, desktop GUIs, TUI dashboards, terminal multiplexers, web Kanban boards, Git worktree/PR bots, and personal voice assistant subsystems are out of scope and PRs adding them will be declined. If you need a user interface or custom workflow layer, build it in a separate repository consuming `dispatchd`'s HTTP REST + SSE API or its five plugin protocols. Please read [SCOPE.md](SCOPE.md) before opening a feature proposal or pull request.

## 🔒 Security, Testing & Privacy Gate

```bash
pytest -q
python scripts/privacy_scan.py --repo . --check-git
gitleaks detect --source . --config .gitleaks.toml
```

## 📄 License

Licensed under the [Apache License 2.0](LICENSE).
