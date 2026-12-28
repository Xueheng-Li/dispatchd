---
name: dispatchd
description: >
  使用 dispatchd 后台多工具任务调度服务安装、启动守护进程、接入 /mcp/supervisor/ MCP、派发与管理后台长任务（查状态、steer 纠偏、审批与提问处理、暂停恢复取消、读取报告与交付物）。
  Use when installing, configuring, starting, or operating dispatchd (background multi-agent task scheduler for AI assistants and chat bots) via MCP (/mcp/supervisor/) or CLI to dispatch, monitor, steer, approve, answer, cancel, or inspect reports and files from background agent tasks.
---

# dispatchd 监督者操作手册（Agent Skill）

`dispatchd` 是一个跑在本机后台的轻量多工具任务调度服务（Python 守护进程，默认监听 `http://127.0.0.1:8420`）。你可以作为上游监督者 Agent（如 Claude Code、Hermes、Codex、OpenClaw），通过 `dispatchd` 把耗时的编码、调研、测试或文档任务交给后台执行者（Gemini CLI、OpenCode、CodeBuddy、Claude Code、Codex、HTTP Agent 等）异步运行，并随时掌控状态、纠偏、审批与验收。

## 1. 适用场景与分工边界

- **直接在前台完成**：几秒钟能答完的问答、单文件小改动、简单查询。
- **派给 `dispatchd` 后台执行**：多步骤排查、跨文件重构、全量测试与压测、长耗时检索或需要按依赖顺序接力（DAG）的任务。
- **核心原则**：派发后不要阻塞死等；按需调用 `list_tasks` 或 `task_status` 检查进度，遇到需要人类确认的审批或提问时如实转述并等待明确指示。

## 2. 安装、初始化、启动与健康检查

要求 Python `3.11+`（支持 macOS、Linux、原生 Windows）以及至少一个已安装并登录的外部执行者 CLI（如 `gemini`、`opencode`、`codebuddy`、`claude-agent-acp`、`codex-acp`、`claude` 或 `codex`）。

### 安装与初始化

```bash
pip install dispatchd
# 如需 Claude Code SDK 适配器，再安装可选扩展：
# pip install "dispatchd[claude]"
# 如需飞书动态进度卡桥接插件（免公网域名），再安装可选扩展：
# pip install "dispatchd[feishu]"

dispatchd init-config
```

`dispatchd init-config` 会创建配置目录（macOS / Linux 在 `~/.config/dispatchd/`，Windows 在 `%LOCALAPPDATA%\dispatchd\config\`），生成 `dispatchd.yaml`、`approval_policy.yaml` 与 `env.example`。

### 生成私有密钥并启动守护进程

**macOS / Linux：**

```bash
if [ ! -f ~/.config/dispatchd/env ]; then
  umask 077
  python3 -c 'import secrets; print("DISPATCHD_SERVER_KEY=" + secrets.token_urlsafe(32))' > ~/.config/dispatchd/env
fi
chmod 600 ~/.config/dispatchd/env

dispatchd serve \
  --host 127.0.0.1 \
  --port 8420 \
  --config ~/.config/dispatchd/dispatchd.yaml \
  --env-file ~/.config/dispatchd/env
```

**Windows（PowerShell）：**

```powershell
$envPath = Join-Path $env:LOCALAPPDATA "dispatchd\config\env"
if (-not (Test-Path -LiteralPath $envPath)) {
    $key = python -c "import secrets; print(secrets.token_urlsafe(32))"
    Set-Content -LiteralPath $envPath -Value "DISPATCHD_SERVER_KEY=$key" -Encoding UTF8
    icacls $envPath /inheritance:r /grant:r "${env:USERNAME}:(R,W)" | Out-Null
}

dispatchd serve `
  --host 127.0.0.1 `
  --port 8420 `
  --config "$env:LOCALAPPDATA\dispatchd\config\dispatchd.yaml" `
  --env-file "$env:LOCALAPPDATA\dispatchd\config\env"
```

如需开机自启与退出码 `75` 计划热重启，可运行 `dispatchd service-template --platform launchd|systemd|windows` 生成用户级服务模板。

### 健康检查

```bash
curl -sS http://127.0.0.1:8420/health
# 期望返回：{"ok": true, "pid": ..., "active": 0, "queued": 0, "store_mode": "sqlite"}
```

## 3. 接入监督者 MCP（`/mcp/supervisor/`）

上游监督者统一接入 Streamable HTTP 端点 `http://127.0.0.1:8420/mcp/supervisor/`（同时兼容无尾斜杠 `/mcp/supervisor`，不触发 POST 307 重定向），并在请求头中携带 `Authorization: Bearer <DISPATCHD_SERVER_KEY>`。

### 通用 Streamable HTTP MCP 参数

- **Transport**：`streamable-http`（HTTP JSON-RPC 2.0）
- **URL**：`http://127.0.0.1:8420/mcp/supervisor/`
- **Header**：`Authorization: Bearer ${DISPATCHD_SERVER_KEY}`

### 常见宿主配置示例

**OpenClaw（`openclaw.json`）：**

```json
{
  "mcp": {
    "servers": {
      "dispatchd": {
        "url": "http://127.0.0.1:8420/mcp/supervisor/",
        "transport": "streamable-http",
        "headers": {
          "Authorization": "Bearer ${DISPATCHD_SERVER_KEY}"
        }
      }
    }
  }
}
```

**Hermes Agent（`~/.hermes/config.yaml`）：**

```yaml
mcp_servers:
  dispatchd:
    url: "http://127.0.0.1:8420/mcp/supervisor/"
    headers:
      Authorization: "Bearer ${DISPATCHD_SERVER_KEY}"
    enabled: true
    timeout: 120
    connect_timeout: 30
```

**Claude Code（命令行注册用户级 HTTP MCP）：**

```bash
claude mcp add --transport http dispatchd http://127.0.0.1:8420/mcp/supervisor/ \
  --header "Authorization: Bearer ${DISPATCHD_SERVER_KEY}"
```

接入成功后，调用 `list_tasks` 与 `dispatch_tool(action="call", name="list_executors", args={})` 确认握手正常且可见可用执行者列表。

## 4. 监督者标准操作手册（9+1 紧凑工具面）

`/mcp/supervisor/` 常驻暴露 **9 个高频原语**和 **1 个低频发现入口 `dispatch_tool`**（每项 schema 均小于 `512 B`）。

### 4.1 派发后台任务（`dispatch_task`）

调用参数：
- `title`（必填）：简短任务标题（40 字以内）。
- `brief`（必填）：完整、自包含的任务说明，写清目标、输入路径、约束与完成标准。
- `workdir`（推荐显式填写）：任务工作目录绝对路径；后台写入默认仅自动放行该目录内部，因此务必精确指向目标项目目录，切勿填 `/` 或过宽目录。
- `executor`（可选）：执行者 ID（先用 `list_executors` 查看，如 `acp`、`gemini`、`opencode`、`codebuddy`、`claude_code`、`codex` 或自定义配置名）。
- `model`（可选）：模型标识。
- `depends_on`（可选）：前置依赖任务 ID 或序号数组（如 `["1"]`）；所有前置任务完成后，`dispatchd` 会自动注入前置摘要与交付文件路径并把本任务入队。

### 4.2 查列表与查状态（`list_tasks` / `task_status`）

- `list_tasks(include_finished=true, finished_limit=20)`：查看进行中、排队中与近期结束的任务列表，字段包含 `status`、`queue_position`、`progress`、`pending_approval`、`pending_question`。
- `task_status(task="<task_id | 序号 | 标题片段>")`：读取单任务详情，包含 `brief`、`files`、`questions`、`report_markdown`、`error`、`rounds`。

任务十二态流转：`waiting_deps` -> `queued` -> `running`（可进入 `waiting_approval`、`waiting_answer`、`pausing`、`paused`、`cancelling`）-> 终态（`completed`、`failed`、`interrupted`、`cancelled`）。

### 4.3 运行中纠偏与补充要求（`steer_task`）

```json
{"task": "1", "message": "同时补充检查未授权请求的 401 返回码，不需要修改接口签名。"}
```

适用于任务已排队或正在运行时追加约束、纠正方向或补充上下文；若任务尚未就绪，消息会自动排队并在就绪后投递。

### 4.4 处理审批关口与执行者提问（`answer_approval` / `answer_question`）

当任务状态变为 `waiting_approval` 时：
1. 调用 `task_status` 读取 `pending_approval` 中的完整 `command`、`reason`、`approval_id` 和 `gate_version`。
2. 审慎核对命令是否超出预期范围；涉及删除数据、对外发送、改系统配置或高风险命令时，先向用户如实汇报并取得明确同意。
3. 回写决策时**务必带上 `approval_id` 与 `gate_version`** 以启用乐观锁防误放行：
   - 允许本次执行：`answer_approval(task="1", choice="once", approval_id="ap-...", gate_version=1)`
   - 拒绝本次执行：`answer_approval(task="1", choice="deny", approval_id="ap-...", gate_version=1)`

当任务状态变为 `waiting_answer` 时：
1. 调用 `task_status` 读取 `questions` 末尾 `status == "pending"` 的记录（含 `question_id`、`question`、`options`、`default`、`gate_version`）。
2. 取得回答后调用：`answer_question(task="1", answer="...", question_id="q-...", gate_version=2)`。

### 4.5 暂停、恢复与取消（`pause_task` / `resume_task` / `cancel_task`）

- `pause_task(task="1")`：将排队中或运行中的任务暂停。
- `resume_task(task="1", model=null)`：恢复已暂停任务（可同时切换模型）。
- `cancel_task(task="1")`：终止并取消任务。

### 4.6 低频工具与读取交付物（`dispatch_tool`）

全部低频操作通过 `dispatch_tool(action="list"|"help"|"call", name=..., domain=..., args={...})` 发现和调用：

| 工具名 | 所属域 | 典型用途 |
|:--|:--|:--|
| `get_report` | `artifacts` | 读取完整持久化 Markdown 报告（支持 `round_no` 按轮次查看） |
| `read_file` | `artifacts` | 读取该任务通过 `report_file` 登记的文本类交付文件内容 |
| `followup_task` | `tasks` | 对已结束任务发起下一轮追问续做（`task`、`message`、可选 `model`） |
| `retry_task` | `tasks` | 重试 `failed` / `interrupted` / `cancelled` 任务 |
| `set_task_model` | `tasks` | 切换任务模型或推理强度（`reasoning_effort`） |
| `set_permission_mode` | `tasks` | 调整权限模式（`default`、`acceptEdits`、`plan`、`auto`、`bypassPermissions`） |
| `release_dependencies` | `tasks` | 手动解除阻塞中的前置依赖 |
| `hide_task` | `tasks` | 从默认列表中软隐藏已结束任务 |
| `list_executors` | `system` | 列出守护进程已注册的所有执行者 |
| `get_prefs` / `set_prefs` | `system` | 查询或调整并发池上限（`max_active`、`max_scheduled`）与提问超时 |

读取完成任务交付物的标准两步：
1. 调用 `dispatch_tool(action="call", name="get_report", args={"task": "1"})` 获取完整报告。
2. 从 `task_status` 的 `files` 列表中取出已登记文件路径，调用 `dispatch_tool(action="call", name="read_file", args={"task": "1", "path": "/abs/path/to/file.md"})` 按需核验正文。

## 5. 无 MCP 时的 CLI 兜底命令

若当前宿主未挂载 MCP，可直接用命令行操作同一个本机 `dispatchd` 实例（确保已导出 `DISPATCHD_SERVER_KEY`）：

```bash
dispatchd health
dispatchd dispatch --title "审计接口" --brief "核对路由鉴权并汇报" --workdir /path/to/repo
dispatchd list
dispatchd status 1
dispatchd steer 1 "补充检查 401 响应体格式"
dispatchd approval 1 once --approval-id ap-xxxx --version 1
dispatchd answer 1 "采用方案 B" --question-id q-xxxx --version 2
dispatchd pause 1
dispatchd resume 1
dispatchd cancel 1
# 若已安装 dispatchd[feishu]，可启动飞书动态进度卡桥接（默认 push 模式不抢占 Hermes 长连接）：
# dispatchd feishu-bridge --env-file ~/.config/dispatchd/feishu.env --mode push
```

## 6. 安全红线与常见排查

- **仅限回环监听**：始终绑定 `127.0.0.1`；不要在 `0.0.0.0` 上裸奔服务，更不要对非回环地址使用 `--no-auth`。
- **保护服务端密钥**：`DISPATCHD_SERVER_KEY` 保存在 `0600` 权限的 env 文件中，切勿把它写进任务 `brief` 或传给不可信外部工具。
- **HTTP 401 Unauthorized**：检查调用方携带的 `DISPATCHD_SERVER_KEY` 与 `dispatchd serve` 启动时载入的密钥是否一致。
- **HTTP 409 Conflict**：多半是 `gate_version` 已过期或任务状态已变更，先调用 `task_status` 刷新最新状态再操作。
- **任务立刻失败并提示找不到命令**：确认所选 `executor` 对应的外部代理 CLI 已安装且在 `dispatchd serve` 进程的 `PATH` 中，并已完成该 CLI 的账号登录。
