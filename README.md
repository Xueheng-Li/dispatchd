# 🚀 dispatchd

**给 AI 助手和聊天机器人配的后台多工具任务调度服务：让前台对话不卡顿，让多个 AI 编程与执行工具在后台可靠并行干活**

简体中文 | [English](README.en.md)

## 💡 `dispatchd` 是什么，能解决什么问题

**它是什么。** `dispatchd` 是一个运行在本机后台的轻量任务调度服务，专门帮你的 AI 助手（例如 OpenClaw、Hermes Agent，或者飞书、Slack、Telegram、Discord 机器人）把耗时较长的工作派给本机的 Claude Code、Codex、Gemini CLI、OpenCode、CodeBuddy 等多个 AI 工具去执行。

**用在什么场景。** 当你在手机、聊天软件或主对话窗口里交代一项需要跑几分钟到几十分钟的工作时（例如改代码、做调研、整理报告、跑全量测试或执行多步流程），你不必守在电脑终端前盯屏，也不必手动开多个命令行窗口逐个照看。

**没有后台调度服务会遇到哪些麻烦。** 第一，如果直接让前台对话窗口执行耗时任务，对话会被长时间卡死，期间没法聊别的事。第二，同时运行多个 AI 工具容易混乱，任务之间的先后依赖没人管，电脑重启或网络断开后还容易丢状态。第三，直接放手让 AI 改文件、跑命令怕误删数据，每一步都弹窗人工确认又太耗精力。第四，人离开电脑后看不到后台做到哪一步，发现方向偏了也没法中途插话改要求。

**`dispatchd` 如何把这些环节管起来。** 因为耗时工作交给了后台常驻服务，所以前台助手派单后能立刻继续响应你的对话，后台则负责按并发上限排队并行，并在前一项任务完成后自动把结果摘要与文件路径交给下一项。对于改文件和跑命令，它按固定规则自动放行安全操作、直接拦截高危命令，遇到拿不准的操作再发消息请你确认。此外，所有任务状态持续保存在本地数据库，服务升级或重启也不会丢记录，而且你可以随时在聊天软件里查看实时进度，并在任务运行途中直接插话补充或纠正要求。

## 🤖 交给你的 AI Agent 一键安装与接入（推荐）

无需手动翻配置文档，直接复制下面这段指令发给你的 AI Agent（Claude Code、Hermes、Codex、OpenClaw 等），它会自己完成安装、启动、接入 MCP 并装好配套 Skill：

```text
请帮我安装并接入 dispatchd 作为后台多工具任务调度服务：
1. 在本机执行 pip install dispatchd 并运行 dispatchd init-config；生成私有 0600 环境变量文件保存随机 DISPATCHD_SERVER_KEY，随后在 127.0.0.1:8420 启动 dispatchd serve 并验证 GET http://127.0.0.1:8420/health 返回 ok。
2. 将监督者 MCP 端点 http://127.0.0.1:8420/mcp/supervisor/（Header 携带 Authorization: Bearer <DISPATCHD_SERVER_KEY>）接入你自己的 MCP 配置。
3. 读取并安装官方配套 Agent Skill：仓库路径 skills/dispatchd/SKILL.md（直链：https://raw.githubusercontent.com/Xueheng-Li/dispatchd/main/skills/dispatchd/SKILL.md）。
4. 完成后调用 list_tasks 与 list_executors 做一次联通自检，再向我汇报已就绪状态与可用执行者列表。
```

> 配套标准 Agent Skill 文件：[skills/dispatchd/SKILL.md](skills/dispatchd/SKILL.md) ｜ [GitHub Raw 直链](https://raw.githubusercontent.com/Xueheng-Li/dispatchd/main/skills/dispatchd/SKILL.md)

## ✨ 核心能力：它能帮你管好哪些环节

`dispatchd` 是一个轻量的常驻 Python 服务与核心调度库，专注于后台多工具任务的可靠调度、安全审批与状态可恢复，不替你重造新的桌面编辑器或终端面板。

![dispatchd 核心功能全景](https://raw.githubusercontent.com/Xueheng-Li/dispatchd/main/docs/visuals/02-features.png)

- 🔄 **排队并行、多步接力，断线重启不丢状态**：日常临时任务（`interactive` 池）与后台定时任务（`background` 池）分开控制并发，互不占用彼此名额。此外，多步工作支持声明前置依赖（DAG），上一步完成后自动把摘要与产物路径交给下一步，运行途中也可以随时插话纠偏或协作取消。底层采用单文件 SQLite WAL 数据库持久保存 12 个任务生命周期状态，并用 `gate_version` 乐观锁保护审批与提问关口。
- 🔌 **一套接口统一驱动多家 AI 工具，不锁定单一厂商**：你可以按任务特点混用不同厂商的 AI 命令行工具，而不需要为每个工具单独编写调度代码。技术上通过零配置的 `AcpRunner` 优先适配标准 Agent Client Protocol（stdio JSON-RPC 2.0），内置 Gemini CLI（`gemini --acp`）、OpenCode（`opencode acp`）、CodeBuddy（`codebuddy --acp`）、`claude-agent-acp` 与 `codex-acp` 五组预设，同时原生支持 Claude Code SDK、Codex `app-server` 以及通用 HTTP+SSE 远程代理。
- 🛡️ **命令与文件改动按规则自动检查，高危操作人工确认**：安全查询与工作目录内的常规写入自动放行，提权、强推代码或删系统目录等高危命令直接拦截，拿不准的操作则暂停等待人工确认。技术上基于跨平台 Shell 语法分词（兼容 POSIX `sh`/`bash`/`zsh` 与原生 Windows `powershell`/`pwsh`/`cmd /c`）和 YAML 规则清单做确定性判定，既不绑定特定操作系统沙盒，也不依赖大模型临场猜测。
- 🧰 **精简工具声明体积，不占用过多 AI 助手上下文**：为了让前台 AI 助手挂载后响应快、不触发工具参数截断，上游主管侧 MCP 压缩为 **9 个高频核心工具加 1 个按需发现入口**（每项工具参数声明均小于 `512 B`）。同时，下游执行者侧 MCP 仅保留 **4 个安全边界工具**，低频进度汇报与文件登记交给零外部依赖的纯标准库 `dispatchd-cli` 与每任务独立 `0600` 运行期令牌完成。
- 🔔 **在聊天软件里随时看进度，必要时点按钮批复**：对外提供实时 SSE 事件流（`/v1/events`）和带时间戳防重放的 HMAC-SHA256 签名 Webhook（`X-Dispatchd-Signature`），方便接入各类聊天机器人。此外，内置可选扩展 `dispatchd[feishu]`（`dispatchd feishu-bridge`）可在飞书单聊或群聊中原地刷新 Card JSON 2.0 动态进度卡，其中默认 `push` 模式与 Hermes 共用飞书应用零冲突，独立应用还可启用免公网域名的 `interactive` 长连接按钮审批。
- ♻️ **升级维护可平滑热重启，长时间运行更稳定**：需要更新配置或升级服务时，不必强杀进程丢弃任务记录。`dispatchd serve` 内置退出码 `75` 的计划热重启机制（配合一次性 `dispatchd-restart-pending` 标记）与 `ShutdownWatchdog` 优雅停机保护，同时提供可复用的 `LivenessWatchdog` 与三家供应商限额重置时间解析模块（`quota_wait`）供宿主按需接入。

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

启动前请确认本机已安装并登录目标外部代理 CLI（例如 `gemini`、`opencode`、`codebuddy`、`claude-agent-acp`、`codex-acp`、`claude` 或 `codex`）。安装 `dispatchd` 后无需预先编写配置文件即可直接启动。若未设置 `DISPATCHD_SERVER_KEY`，进程会在标准错误流打印本次生成的临时 Bearer 密钥：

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

## 🔗 五分钟上手接入示例与对照演示

下列每个目录都附带可直接复制的配置模板，以及可离线连接真实 `dispatchd` 进程的自动化自测脚本：

| 接入场景 | 核心能力与验收闭环 | 目录入口 |
|:--|:--|:--|
| **OpenClaw MCP 挂载** | 在 `openclaw.json` 或经 `openclaw mcp set` 挂载 `9+1` 主管侧 `streamable-http` MCP | [examples/openclaw-mcp/](examples/openclaw-mcp/README.md) |
| **Hermes Agent MCP 挂载** | 在 `~/.hermes/config.yaml` 用 `${DISPATCHD_SERVER_KEY}` 挂载 `/mcp/supervisor/` 并附派工指令片段 | [examples/hermes-mcp/](examples/hermes-mcp/README.md) |
| **飞书动态进度卡插件（`dispatchd[feishu]`）** | 订阅 `/v1/events` SSE 原地刷新飞书 Card JSON 2.0 动态进度卡，内置与 Hermes 共用零冲突的默认 `push` 模式及免公网长连接 `interactive` 审批控制模式 | [docs/feishu-cards.md](docs/feishu-cards.md) |
| **飞书 / Slack Webhook 加交互审批卡片** | 校验 `X-Dispatchd-Signature` 签名，渲染飞书 2.0 交互卡片与 Slack Block Kit 按钮并按 `gate_version` 乐观锁回写放行 | [examples/chat-webhook-cards/](examples/chat-webhook-cards/README.md) |
| **单会话 ACP 与 `dispatchd` 后台调度对照演示** | 并排实跑直接调用 stdio ACP 与经 `dispatchd` 调度，直观对比多步依赖交接、规则审批、中途纠偏、Webhook 回调与断点恢复 | [examples/acp-control-plane-demo/](examples/acp-control-plane-demo/README.md) |

## 🏗️ 架构与五组可扩展插件接口

`dispatchd` 通过 `dispatchd.protocols` 中五组带 `@runtime_checkable` 标记的 Python `Protocol` 接口，将核心调度逻辑与宿主业务解耦，因此你可以按需替换执行工具、审批规则、通知方式或存储后端，而无需修改核心代码。完整状态机、数据流与模块边界请参阅 [docs/architecture.md](docs/architecture.md)。

![dispatchd 系统整体架构](https://raw.githubusercontent.com/Xueheng-Li/dispatchd/main/docs/visuals/01-architecture.png)

| 插件协议 | 独立版内置默认实现 | 下游宿主扩展点 |
|:--|:--|:--|
| `ExecutorAdapter` | `AcpRunner`、`ClaudeCodeAdapter`、`CodexAppServerAdapter`、`HttpAgentAdapter` | 自定义代理运行器或订阅护栏 |
| `ApprovalPolicy` | `DefaultApprovalPolicy`（YAML 短清单） | 组织级自定义审批策略或自动审批管线 |
| `NotifySink` | `NullNotifySink`、`WebhookNotifySink`、`SlackWebhookSink`、`FeishuWebhookSink` | 语音助手、移动端推送或定制聊天卡片 |
| `CredentialProvider` | `NullCredentialProvider`（默认关闭） | 本地加密凭据盲填插件（规划于 v0.2 `dispatchd[vault]`） |
| `StateStore` | `CoreSqliteStateStore`（SQLite WAL）、`CoreJsonStateStore` | 宿主旁路投影钩子与扩展偏好编解码器 |

### 🌐 关键工程设计与双面精简协议

| 工程设计 | 具体做法 | 实际收益 |
|:--|:--|:--|
| **双面精简协议，降低上下文开销** | 高频调度操作保留在常驻 MCP，低频操作按需发现或下沉至纯标准库 CLI | 大幅减少大模型上下文占用，避免工具声明过长触发截断 |
| **跨平台 Shell 分词审批** | 基于 POSIX 与 Windows 命令语法分词，结合 YAML 短清单做三态判定并附 `gate_version` 乐观锁 | 不依赖特定操作系统沙盒，不靠模型猜测，全程可审计 |
| **标准 ACP 优先与五组插件接口** | 核心调度与宿主解耦，通过标准 ACP 协议与 Python `Protocol` 注入执行器、存储与通知 | 不锁定单一厂商，既可作为独立服务运行，也可作为库嵌入宿主应用 |
| **无外部中间件的单文件持久化** | 使用 SQLite WAL 单文件记录全流程状态，配合退出码 `75` 计划热重启与系统自启模板 | 免装 Redis、Docker 或消息队列，一条命令可跑，升级重启不丢状态 |

具体协议端点与工具边界如下：

- **上游主管侧 MCP（`/mcp/supervisor/`）**：常驻工具为 9 个高频核心原语（`dispatch_task`、`list_tasks`、`task_status`、`steer_task`、`pause_task`、`resume_task`、`cancel_task`、`answer_approval`、`answer_question`）加 1 个按需发现入口（`dispatch_tool`）。全部常驻工具参数声明均小于 `512 B`，且 `/mcp/supervisor` 与 `/mcp/supervisor/` 均直接受理，不触发 POST 307 重定向。
- **下游执行者侧 MCP（`/mcp/executor/`）**：独立守护进程在发现与调用两层均锁定为 4 个安全边界工具（`submit_report`、`ask_user`、`credential_use`、`push_qr_login`）。其余低频汇报与查询走纯标准库 `dispatchd-cli`，使用每任务独立 `0600` 运行期令牌文件且仅限本机回环 HTTP 通信。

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

`AcpRunner` 默认不绑定特定代理、不锁定单一厂商，开箱运行任意标准 ACP 代理：

```python
from dispatchd.adapters import AcpProfile, AcpRunner

# 内置预设："gemini"、"opencode"、"codebuddy"、"claude-agent-acp"、"codex-acp"
runner = AcpRunner(cwd="/path/to/repo", profile=AcpProfile.preset("codebuddy"))
```

如需接入自定义 ACP 代理或启用可选护栏，可在 `dispatchd.yaml` 的 `acp.profiles` 中配置 YAML 文件路径（例如参考 `templates/acp_agy_profile.yaml`）或内联命令字典。内核不内置任何默认代理端口。显式设置 `ACP_PROXY_URL` 或 `proxy_url` 时会自动注入代理并保留回环 `NO_PROXY`，未设置时则按当前运行环境原样继承。

## 🧭 与同类项目的定位对比和范围边界

按同一套五个维度对照市面上常见的四类工具，可以直观看出 `dispatchd` 的适用位置：

| 对比维度 | `dispatchd`（后台多工具任务调度服务） | 多代理编排框架（LangGraph / CrewAI / AutoGen） | 分布式任务队列（Temporal / Celery） | 桌面与终端面板（Conductor / Claude Squad / Vibe Kanban） |
|:--|:--|:--|:--|:--|
| **解决什么问题** | 帮 AI 助手和聊天机器人把长任务派给后台多个 AI 工具执行并管到底 | 在应用代码内部编排大模型 API 调用流程与多角色对话 | 运行企业级通用后台作业与微服务工作流 | 给守在电脑前的开发者提供可视化工作台或多窗终端 |
| **部署成本** | 单文件 SQLite，一条命令启动，不需要装 Redis 或消息队列 | 需要自己搭建后端服务，生产环境通常还要配 Postgres 与 Redis | 需要部署独立集群、Broker 或专用数据库 | 强依赖本机桌面软件、浏览器页面或 `tmux` 窗口 |
| **支持哪些执行工具** | 优先支持标准 ACP，可统一调度多家外部 AI 编程与执行 CLI | 主要面向应用内大模型 API 调用与代码节点函数 | 面向普通程序函数，不内置 ACP 或 MCP 代理适配 | 通常只封装少数编码 CLI 与本机 Git 工作树 |
| **安全审批与人工介入** | 跨平台命令解析加规则清单，配合防重复批复乐观锁与聊天卡片审批 | 提供流程断点或回调，但缺少统一的命令安全检查 | 只提供底层异步信号，审批规则与聊天卡片需从零构建 | 依赖本机弹窗或开发者盯着终端逐条确认 |
| **持久化与断点恢复** | 任务全流程状态实时落盘，支持计划热重启不丢任务 | 需要额外接入外部检查点存储，部分场景断线易丢状态 | 集群级耐恢复能力强，但搭建与运维门槛高 | 容易受桌面软件关闭或终端断连影响 |

总结起来，`dispatchd` 的差异化体现在三点：

- **与编码工具和可视化面板互补，不互相替代**：`dispatchd` 不取代你常用的 AI 编程工具，也不做桌面操作台，而是补上“前台助手派单、后台多个 AI 工具稳定长时间运行”这一层调度能力。
- **零外部中间件，一条命令开箱即用**：基于 Python `3.11+`，原生跨 macOS、Linux 与 Windows 运行，不需要提前部署 Docker、Redis 或外部队列。
- **原生面向 AI 助手与聊天工具接入**：提供精简 MCP 接口、标准 ACP 适配、实时 SSE 事件流与签名 Webhook，可以快速对接 OpenClaw、Hermes Agent 以及飞书、Slack 等聊天工具。

### 项目范围边界：什么不做

为了让核心服务保持轻量、可靠且容易维护，`dispatchd` 只专注做好后台任务调度、多工具适配、规则审批与状态回传，不提供图形界面。因此，桌面客户端（GUI）、终端面板（TUI）、终端多路复用器、网页看板、Git 工作树与 PR 自动审查机器人，以及个人语音助手专属功能，都不在本仓库范围内，相关 PR 将被礼貌拒收。如果你需要人机界面或业务定制，可以在独立项目中通过 HTTP REST 与 SSE 接口或五组插件协议接入 `dispatchd`。提交需求或 PR 前请先阅读 [SCOPE.md](SCOPE.md)。

## 🔒 测试、安全与隐私门禁

```bash
pytest -q
python scripts/privacy_scan.py --repo . --check-git
gitleaks detect --source . --config .gitleaks.toml
```

## 📄 开源协议

本项目基于 [Apache License 2.0](LICENSE) 开源发布。
