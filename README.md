# 🚀 dispatchd

**Headless Multi-Agent Task Control Plane for AI Assistants & Bots**

`dispatchd` is a lightweight, persistent Python daemon and library that gives
upstream AI assistants (such as OpenClaw and Hermes Agent) and chat bots
(Slack, Feishu, Telegram, Discord) a reliable, auditable control plane for
running long-lived background agent tasks.

Instead of building yet another desktop IDE or terminal multiplexer,
`dispatchd` focuses on headless orchestration reliability:

- 🔄 **Persistent 12-state scheduler**: Single-file SQLite WAL ledger with
  dual-pool concurrency (`interactive` and `background`), prerequisite DAG
  handoffs, mid-run steering, and optimistic-locked gates.
- 🔌 **Standard ACP first**: Zero-configuration `AcpRunner` speaking standard
  Agent Client Protocol (stdio JSON-RPC) with built-in profiles for Gemini CLI
  (`gemini --acp`), OpenCode (`opencode acp`), `claude-agent-acp`, and
  `codex-acp`, plus native adapters for Claude Code SDK, Codex `app-server`,
  and generic HTTP+SSE agents.
- 🛡️ **Deterministic approval gate**: Shell-tokenized command and workspace
  write checks driven by YAML policy, without OS sandbox lock-in or LLM
  guessing.
- 🧰 **Compact dual-sided MCP + CLI**: Upstream supervisor MCP compacted to
  **9 primitives + 1 discovery tool** (every tool schema `< 512 B`); downstream
  executor MCP locked to **4 safety-boundary tools**, with low-frequency
  reporting offloaded to a zero-dependency `dispatchd-cli`.
- 🔔 **Signed webhooks & SSE**: Real-time Server-Sent Events plus
  timestamped HMAC-SHA256 webhooks with retry and redirect blocking.
- ♻️ **Crash & restart resilience**: Planned hot restarts (exit code `75`)
  with one-shot markers, shutdown and liveness watchdogs, and provider quota
  reset parsing with automatic resumption.

## 📦 Installation

```bash
pip install -e .

# Optional Claude Code SDK support
pip install -e ".[claude]"

# Development & test suite
pip install -e ".[dev]"
```

## ⚡ Quick Start

1. Initialize a neutral configuration directory:

```bash
dispatchd init-config
```

2. Start the headless daemon:

```bash
export DISPATCHD_SERVER_KEY="change-me-local-secret"
dispatchd serve --host 127.0.0.1 --port 8420
```

3. Dispatch and inspect tasks over CLI or HTTP:

```bash
dispatchd dispatch --title "Audit API" --brief "Inspect routes and report findings" --workdir /path/to/repo
dispatchd list
dispatchd status 1
```

## 🧩 Five Inverted Plugin Protocols

`dispatchd` separates the headless scheduling kernel from host-specific
integrations via five `@runtime_checkable` Python `Protocol` interfaces in
`dispatchd.protocols`:

| Protocol | Default Implementation | Host Extension Point |
|:--|:--|:--|
| `ExecutorAdapter` | `AcpRunner`, `ClaudeCodeAdapter`, `CodexAppServerAdapter`, `HttpAgentAdapter` | Custom agent runners or subscription guardrails |
| `ApprovalPolicy` | `DefaultApprovalPolicy` (YAML shortlist) | Custom organizational approval workflows |
| `NotifySink` | `NullNotifySink`, `WebhookNotifySink`, Slack/Feishu webhooks | Voice assistants, mobile push, chat cards |
| `CredentialProvider` | `NullCredentialProvider` (disabled by default) | Encrypted blind credential vault (v0.2 `dispatchd[vault]`) |
| `StateStore` | `CoreSqliteStateStore` (SQLite WAL), `CoreJsonStateStore` | Host projection hooks and extended preference codecs |

## 🔧 Standard ACP Profiles & Optional Proxy

`AcpRunner` runs standard ACP agents with zero proxy or vendor lock-in by
default:

```python
from dispatchd.adapters import AcpRunner, AcpProfile

# Built-in presets: "gemini", "opencode", "claude-agent-acp", "codex-acp"
runner = AcpRunner(cwd="/path/to/repo", profile=AcpProfile.preset("gemini"))
```

Optional outbound proxy support is strictly opt-in via the `ACP_PROXY_URL`
environment variable or explicit `proxy_url` argument. See
`templates/acp_agy_profile.yaml` for an optional custom ACP guardrail template.

## 🔒 Security & Privacy Gate

Run the local test suite and privacy/secret scanners:

```bash
pytest -q
python scripts/privacy_scan.py --repo .
gitleaks detect --source . --config .gitleaks.toml
```

## 📄 License

Licensed under the [Apache License 2.0](LICENSE). See [SCOPE.md](SCOPE.md) for
project boundaries and contribution guidelines.
