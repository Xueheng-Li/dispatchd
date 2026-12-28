# 🚀 dispatchd

**面向 AI 管家与即时通讯机器人的无头多执行者后台任务控制面**

简体中文 | [English](README.en.md)

## 🤖 交给你的 AI Agent 一键安装与接入（推荐）

无需手动翻配置文档，直接复制下面这段指令发给你的 AI Agent（Claude Code、Hermes、Codex、OpenClaw 等），它会自己完成安装、启动、接入 MCP 并装好配套 Skill：

```text
请帮我安装并接入 dispatchd 作为后台多智能体任务控制面：
1. 在本机执行 pip install dispatchd 并运行 dispatchd init-config；生成私有 0600 环境变量文件保存随机 DISPATCHD_SERVER_KEY，随后在 127.0.0.1:8420 启动 dispatchd serve 并验证 GET http://127.0.0.1:8420/health 返回 ok。
2. 将监督者 MCP 端点 http://127.0.0.1:8420/mcp/supervisor/（Header 携带 Authorization: Bearer <DISPATCHD_SERVER_KEY>）接入你自己的 MCP 配置。
3. 读取并安装官方配套 Agent Skill：仓库路径 skills/dispatchd/SKILL.md（直链：https://raw.githubusercontent.com/Xueheng-Li/dispatchd/main/skills/dispatchd/SKILL.md）。
4. 完成后调用 list_tasks 与 list_executors 做一次联通自检，再向我汇报已就绪状态与可用执行者列表。
```

> 配套标准 Agent Skill 文件：[skills/dispatchd/SKILL.md](skills/dispatchd/SKILL.md) ｜ [GitHub Raw 直链](https://raw.githubusercontent.com/Xueheng-Li/dispatchd/main/skills/dispatchd/SKILL.md)

`dispatchd` 是一个轻量的常驻 Python 守护进程与核心调度库。它为上游 AI 助手（如 OpenClaw 与 Hermes Agent）以及聊天机器人（飞书、Slack、Telegram、Discord）提供可靠、可审计、可恢复的后台长任务执行底座。

与面向人类盯屏操作的桌面代理开发环境（ADE）、终端多开面板或网页看板不同，`dispatchd` 专注解决**无头后台编排可靠性**这一核心问题：

![dispatchd 核心功能全景](https://raw.githubusercontent.com/Xueheng-Li/dispatchd/main/docs/visuals/02-features.png)

- 🔄 **持久化十二态调度内核**：采用单文件 SQLite WAL 账本，内置双并发池（`interactive` 与 `background`）、前置依赖有向无环图（DAG）自动交接、运行中纠偏插话、协作取消以及带 `gate_version` 乐观锁的审批与提问关口。
- 🔌 **标准 ACP 优先的多执行者适配**：提供零配置的 `AcpRunner` 适配标准 Agent Client Protocol（stdio JSON-RPC 2.0），内置 Gemini CLI（`gemini --acp`）、OpenCode（`opencode acp`）、CodeBuddy（`codebuddy --acp`）、`claude-agent-acp` 与 `codex-acp` 五组预设，并原生支持 Claude Code SDK、Codex `app-server` 以及通用 HTTP+SSE 远程代理。
- 🛡️ **确定性命令与写入审批门禁**：基于跨平台 Shell 分词（兼容 POSIX `sh`/`bash`/`zsh` 与原生 Windows `powershell`/`pwsh`/`cmd /c`）及 YAML 策略清单对命令和工作区写入做确定性判定，既不绑定操作系统专用沙盒，也不依赖大模型临场猜测。
- 🧰 **紧凑双面 MCP 与零依赖 CLI**：上游主管侧 MCP 压缩为 **9 项高频原语加 1 项按需发现工具**（每项工具参数声明均小于 `512 B`）；下游执行者侧 MCP 锁定为 **4 项安全边界工具**，低频进度汇报与文件登记转交纯标准库 `dispatchd-cli` 与每任务独立 `0600` 运行期令牌。
- 🔔 **签名 Webhook、实时 SSE 与飞书动态进度卡**：提供实时 SSE 流（`/v1/events`）和带时间戳防重放的 HMAC-SHA256 签名 Webhook（`X-Dispatchd-Signature`），并内置可选扩展 `dispatchd[feishu]`（`dispatchd feishu-bridge`）在飞书原地刷新 Card JSON 2.0 进度卡（默认 `push` 模式与 Hermes 零冲突，支持免公网长连接 `interactive` 审批控制）。
- ♻️ **计划热重启与可靠性基础组件**：`dispatchd serve` 内置退出码 `75` 计划热重启（配合一次性 `dispatchd-restart-pending` 标记）与 `ShutdownWatchdog` 优雅停机兜底，同时提供可复用的 `LivenessWatchdog` 与三家供应商限额重置时间解析模块（`quota_wait`）供宿主按需接入。

## 📦 安装与一键启动

运行环境要求 **macOS、Linux 或原生 Windows**（无需 WSL）下的 Python `3.11+`。

```bash
pip install dispatchd

# 按需安装 Claude Code SDK 可选扩展
pip install "dispatchd[claude]"

# 按需安装飞书动态进度卡桥接扩展（免公网域名）
pip install "dispatchd[feishu]"
```

从本地源码目录以可编辑方式安装：

```bash
pip install -e ".[dev]"
```

### ⚡ 一条命令启动本机守护进程

启动前请确认本机已安装并登录目标外部代理 CLI（例如 `gemini`、`opencode`、`codebuddy`、`claude-agent-acp`、`codex-acp`、`claude` 或 `codex`）。安装 `dispatchd` 后无需预先编写配置文件即可直接启动；若未设置 `DISPATCHD_SERVER_KEY`，进程会在标准错误流打印本次生成的临时 Bearer 密钥：

**macOS / Linux：**

```bash
export DISPATCHD_SERVER_KEY="$(python3 -c 'import secrets; print(secrets.token_urlsafe(32))')"
dispatchd serve --host 127.0.0.1 --port 8420
```

**Windows（PowerShell）：**

```powershell
$env:DISPATCHD_SERVER_KEY = python -c "import secrets; print(secrets.token_urlsafe(32))"
dispatchd serve --host 127.0.0.1 --port 8420
```

若需要持久化配置与自定义审批策略，先初始化配置目录再通过 `--env-file` 载入环境变量文件启动：

```bash
dispatchd init-config
# macOS / Linux：
dispatchd serve --config ~/.config/dispatchd/dispatchd.yaml --env-file ~/.config/dispatchd/env
# Windows（PowerShell）：
# dispatchd serve --config "$env:LOCALAPPDATA\dispatchd\config\dispatchd.yaml" --env-file "$env:LOCALAPPDATA\dispatchd\config\env"
```

随后可在另一个终端沿用同一 `DISPATCHD_SERVER_KEY` 派发与控制任务：

```bash
dispatchd health
dispatchd dispatch --title "审计接口" --brief "核对路由鉴权与错误返回码" --workdir /path/to/repo
dispatchd list
dispatchd status 1
dispatchd steer 1 "顺便核查未授权请求的返回码"
dispatchd approval 1 once --version 1
```

## 🔗 三套五分钟零门槛接入示例与对照演示

下列每个目录都附带可直接复制的配置模板，以及可离线连接真实 `dispatchd` 进程的自动化自测脚本：

| 接入场景 | 核心能力与验收闭环 | 目录入口 |
|:--|:--|:--|
| **OpenClaw MCP 挂载** | 在 `openclaw.json` 或经 `openclaw mcp set` 挂载 `9+1` 主管侧 `streamable-http` MCP | [examples/openclaw-mcp/](examples/openclaw-mcp/README.md) |
| **Hermes Agent MCP 挂载** | 在 `~/.hermes/config.yaml` 用 `${DISPATCHD_SERVER_KEY}` 挂载 `/mcp/supervisor/` 并附派工指令片段 | [examples/hermes-mcp/](examples/hermes-mcp/README.md) |
| **飞书动态进度卡插件（`dispatchd[feishu]`）** | 订阅 `/v1/events` SSE 原地刷新飞书 Card JSON 2.0 动态进度卡，内置与 Hermes 共用零冲突的默认 `push` 模式及免公网长连接 `interactive` 审批控制模式 | [docs/feishu-cards.md](docs/feishu-cards.md) |
| **飞书 / Slack Webhook 加交互审批卡片** | 校验 `X-Dispatchd-Signature` 签名，渲染飞书 2.0 交互卡片与 Slack Block Kit 按钮并按 `gate_version` 乐观锁回写放行 | [examples/chat-webhook-cards/](examples/chat-webhook-cards/README.md) |
| **单会话 ACP 与 `dispatchd` 控制面对照演示** | 并排实跑单会话 stdio ACP 与 `dispatchd` 控制面，直观展示 DAG 交接、确定性审批、中途纠偏、Webhook 与持久化 | [examples/acp-control-plane-demo/](examples/acp-control-plane-demo/README.md) |

## 🏗️ 架构与五组反转插件协议

`dispatchd` 通过 `dispatchd.protocols` 中五组带 `@runtime_checkable` 标记的 Python `Protocol` 接口，将纯无头调度内核与宿主定制逻辑解耦。完整状态机、数据流与模块边界请参阅 [docs/architecture.md](docs/architecture.md)。

![dispatchd 系统整体架构](https://raw.githubusercontent.com/Xueheng-Li/dispatchd/main/docs/visuals/01-architecture.png)

| 插件协议 | 独立版内置默认实现 | 下游宿主扩展点 |
|:--|:--|:--|
| `ExecutorAdapter` | `AcpRunner`、`ClaudeCodeAdapter`、`CodexAppServerAdapter`、`HttpAgentAdapter` | 自定义代理运行器或订阅护栏 |
| `ApprovalPolicy` | `DefaultApprovalPolicy`（YAML 短清单） | 组织级自定义审批策略或自动审批管线 |
| `NotifySink` | `NullNotifySink`、`WebhookNotifySink`、`SlackWebhookSink`、`FeishuWebhookSink` | 语音助手、移动端推送或定制聊天卡片 |
| `CredentialProvider` | `NullCredentialProvider`（默认关闭） | 本地加密凭据盲填插件（规划于 v0.2 `dispatchd[vault]`） |
| `StateStore` | `CoreSqliteStateStore`（SQLite WAL）、`CoreJsonStateStore` | 宿主旁路投影钩子与扩展偏好编解码器 |

### 🌐 核心设计亮点与双面精简协议边界

![dispatchd 核心设计亮点](https://raw.githubusercontent.com/Xueheng-Li/dispatchd/main/docs/visuals/03-highlights.png)

- **上游主管侧 MCP（`/mcp/supervisor/`）**：常驻工具为 9 项高频原语（`dispatch_task`、`list_tasks`、`task_status`、`steer_task`、`pause_task`、`resume_task`、`cancel_task`、`answer_approval`、`answer_question`）加 1 项发现调用入口（`dispatch_tool`）。全部常驻工具参数声明保持在 `512 B` 以内，且 `/mcp/supervisor` 与 `/mcp/supervisor/` 均直接受理，不触发 POST 307 重定向。
- **下游执行者侧 MCP（`/mcp/executor/`）**：独立守护进程在发现与调用两层均锁定为 4 项安全边界工具（`submit_report`、`ask_user`、`credential_use`、`push_qr_login`）。其余低频汇报与查询走纯标准库 `dispatchd-cli`，通过单任务 `0600` 运行期令牌文件且仅限回环 HTTP 通信。

## 🖥️ 跨平台后台服务模板（macOS、Linux 与 Windows）

`dispatchd` 提供 macOS `launchd`、Linux `systemd` 与 Windows 计划任务（PowerShell 守护循环）用户级服务模板，原生配合退出码 `75` 的计划热重启机制。详细安装、日志与升级步骤见 [docs/deployment.md](docs/deployment.md)。

```bash
# 生成 macOS LaunchAgent 模板
dispatchd service-template --platform launchd

# 生成 Linux systemd 用户服务模板
dispatchd service-template --platform systemd

# 生成 Windows 计划任务与后台守护安装脚本
dispatchd service-template --platform windows -o "$env:LOCALAPPDATA\dispatchd\install-dispatchd-task.ps1"
```

静态模板文件同时保存在仓库 `templates/` 目录下：

- macOS：`templates/launchd/io.dispatchd.server.plist` 与 `templates/launchd/run-dispatchd.sh`
- Linux：`templates/systemd/dispatchd.service`
- Windows：`templates/windows/run-dispatchd.ps1` 与 `templates/windows/dispatchd-task.xml`
- 环境变量模板：`templates/env.example`

## 🔧 标准 ACP 预设与可选代理

`AcpRunner` 默认不绑定代理、不锁死单一厂商，开箱运行任意标准 ACP 代理：

```python
from dispatchd.adapters import AcpProfile, AcpRunner

# 内置预设："gemini"、"opencode"、"codebuddy"、"claude-agent-acp"、"codex-acp"
runner = AcpRunner(cwd="/path/to/repo", profile=AcpProfile.preset("codebuddy"))
```

如需接入自定义 ACP 代理或启用可选护栏，可在 `dispatchd.yaml` 的 `acp.profiles` 中配置 YAML 文件路径（例如参考 `templates/acp_agy_profile.yaml`）或内联命令字典。内核不内置任何默认代理端口；显式设置 `ACP_PROXY_URL` 或 `proxy_url` 时会自动注入代理并保留回环 `NO_PROXY`，未设置时按当前运行环境原样继承。

## 🧭 定位对比与项目范围边界

![dispatchd 与市面相关项目对比与优势](https://raw.githubusercontent.com/Xueheng-Li/dispatchd/main/docs/visuals/04-comparison.png)

`dispatchd` 坚持无头后台控制面定位。桌面 GUI、终端 TUI 面板、终端多路复用器、网页看板、Git 工作树与 PR 机器人以及个人语音助手专属功能均不在本仓库范围内，相关 PR 将被礼貌拒收。提交特性提案或 PR 前请先阅读 [SCOPE.md](SCOPE.md)。

## 🔒 测试、安全与隐私门禁

```bash
pytest -q
python scripts/privacy_scan.py --repo . --check-git
gitleaks detect --source . --config .gitleaks.toml
```

## 📄 开源协议

本项目基于 [Apache License 2.0](LICENSE) 开源发布。
