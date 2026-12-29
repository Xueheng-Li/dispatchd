# 飞书动态进度卡插件指南（`dispatchd[feishu]`）

[返回中文首页](../README.md) | [English README](../README.en.md)

`dispatchd[feishu]` 是 `dispatchd` 官方维护的可选扩展插件。它不修改核心调度内核，也不引入前端页面或公网服务器，而是通过订阅 `dispatchd` 公开的 HTTP REST 与 SSE `/v1/events` 接口，在飞书单聊或群聊中实时原地刷新 **Feishu Card JSON 2.0** 动态进度卡。因此，无论是课堂教学还是日常后台派工，你都可以直接在飞书里查看外部智能体（Claude Code、Codex、Gemini CLI、OpenCode、CodeBuddy 等）的运行状态、已用时长、步骤轨迹与终态交付结果。

## 一、先选模式：为什么必须区分 `push` 与 `interactive`

在实际使用 Hermes Agent 时，很多用户已经在飞书开放平台创建了一个自建应用机器人，并开启了 WebSocket 长连接供 Hermes 接收日常对话。飞书开放平台对**同一个 `FEISHU_APP_ID` 的多条长连接会做事件分流，而不是广播**。因此，如果 `dispatchd feishu-bridge` 使用与 Hermes 相同的 `FEISHU_APP_ID` 再建立一条长连接，就会与 Hermes 争抢事件，导致 Hermes 漏收消息或者卡片回调路由混乱。

为了避免长连接冲突，`dispatchd feishu-bridge` 提供两种显式模式，默认采用安全的 `push` 模式。下表按相同维度对比两种模式的适用边界与配置要求：

| 对比维度 | `push` 纯推送模式（默认推荐） | `interactive` 全交互模式 |
|:--|:--|:--|
| 适用场景 | 复用现有 Hermes 同一个飞书应用，零额外建应用成本 | 独立创建一个轻量监控飞书应用，或未运行其他长连接消费者 |
| 飞书长连接占用 | **不建立 WebSocket 长连接**，不与 Hermes 竞争事件，互不干扰 | 建立 `lark-oapi` 官方 WebSocket 长连接，**无需公网域名与内网穿透** |
| 所需飞书应用权限 | 仅需 `im:message:send_as_bot`（发送与原地刷新卡片） | `im:message:send_as_bot` 外加在控制台订阅卡片回传交互 `card.action.trigger` |
| 卡片实时刷新能力 | 支持 Card JSON 2.0 原地刷新（蓝/橙/绿/红/灰状态切换、轨迹、耗时、终态定格） | 与 `push` 模式一致，原地刷新动态进度卡 |
| 审批与任务控制方式 | 遇待审批或提问时在橙色卡片高亮提示，直接向 Hermes 说话批复 | 卡片自带交互按钮（允许一次、拒绝、暂停、恢复、取消及提问快捷回复） |
| 按钮操作安全门禁 | 无交互按钮，无回调入口 | **强制白名单 fail-closed**：未配置 `ALLOWED_FEISHU_USERS` 时拒绝一切按钮操作 |

## 二、安装与环境准备

首先安装 `dispatchd` 及其可选的飞书扩展依赖（支持 macOS、Linux 与原生 Windows，Python `3.11+`）：

```bash
pip install "dispatchd[feishu]"
```

如果从源码目录开发安装，请执行：

```bash
pip install -e ".[feishu,dev]"
```

确认本地 `dispatchd` 守护进程已启动并设置了 `DISPATCHD_SERVER_KEY`（详见 [README.md](../README.md)）：

```bash
export DISPATCHD_SERVER_KEY="change-me-local-secret"
dispatchd serve --host 127.0.0.1 --port 8420
```

## 三、五分钟上手（模式一）：复用 Hermes 飞书应用的纯推送进度卡

如果你已经有一个正在运行 Hermes Agent 的飞书应用机器人，推荐直接采用默认 `push` 模式。因为该模式只调用飞书 REST 接口发卡与原地 `PATCH`，所以不会抢占 Hermes 的长连接。

### 第一步：准备私有环境变量文件

复制 `templates/env.example` 或新建 `~/.config/dispatchd/feishu.env`（在 macOS/Linux 上执行 `chmod 600 ~/.config/dispatchd/feishu.env`；在 Windows 上置于 `%LOCALAPPDATA%\dispatchd\config\feishu.env`）：

```dotenv
DISPATCHD_URL=http://127.0.0.1:8420
DISPATCHD_SERVER_KEY=change-me-local-secret

# 直接复用现有 Hermes 飞书应用凭据
FEISHU_APP_ID=cli_example_app_id
FEISHU_APP_SECRET=change-me-feishu-app-secret

# 目标会话二选一：填本人单聊 open_id，或填机器人所在群的 chat_id
FEISHU_OPEN_ID=ou_example_owner
# FEISHU_CHAT_ID=oc_example_group

# 默认纯推送模式（不建立 WebSocket 长连接）
DISPATCHD_FEISHU_MODE=push
```

### 第二步：启动桥接进程

**macOS / Linux：**

```bash
dispatchd feishu-bridge --env-file ~/.config/dispatchd/feishu.env --mode push
```

**Windows（PowerShell）：**

```powershell
dispatchd feishu-bridge --env-file "$env:LOCALAPPDATA\dispatchd\config\feishu.env" --mode push
```

### 第三步：派发任务并观察飞书动态刷新

保持桥接进程运行，在另一终端先导出相同的 `DISPATCHD_SERVER_KEY` 再派发后台任务（或直接通过已挂载 `dispatchd` MCP 的 Hermes 派发）：

```bash
export DISPATCHD_SERVER_KEY="change-me-local-secret"
dispatchd dispatch --title "审计接口权限" --brief "检查路由鉴权并输出结论" --workdir /path/to/repo
```

飞书单聊（或指定群聊）会立即出现一张基于 Card JSON 2.0 双色分栏设计的动态进度卡，并按节流周期原地刷新：

1. **排队与运行期**：标题栏由浅蓝（排队）切为蓝色（运行中），主体采用左侧深阶状态时间锚点栏加右侧浅阶内容栏的视觉分区，配语义胶囊标签展示当前步骤与进展备注；执行轨迹收纳在可折叠面板（`collapsible_panel`）中，运行期默认展开、进入审批或终态后自动收起。
2. **等待审批或提问期**：标题栏立即切为橙色，待审批卡采用橙色双色分栏，待回复卡采用暖黄双色分栏加橙色标签区分；高亮展示原样保留换行的待执行命令、拦截原因与审批版本号，超长命令截断时自动隐藏快捷放行按钮以防误批，纯推送模式下提示直接对 Hermes 说话批复（例如回复“允许 #1”或“拒绝 #1”）。
3. **终态定格**：完成后切为绿色双色分栏展示交付结论，若有交付文件则另起中性灰分栏区列出文件名与说明；失败或中断切为红色展示报错信息，取消切为灰色。终态定格后不再触发多余刷新。
4. **多任务总览看板（`--card-mode overview`）**：按“待处理审批/提问 -> 运行中 -> 排队与暂停 -> 近期结束”优先级自动排序，每条任务渲染为独立双色分栏卡片行，一眼分辨状态与耗时。当单卡内容逼近字节预算上限时，系统自动渐进收紧轨迹条数、折叠容器与列表排版，确保始终稳定低于飞书 30 KB 协议硬限。

## 四、五分钟上手（模式二）：独立飞书应用的全交互审批卡

如果你希望直接在飞书卡片上点击「允许一次」「拒绝」「暂停任务」「恢复任务」「取消任务」，请按以下步骤创建一个**独立的轻量飞书自建应用**（不要与正在运行长连接的 Hermes 机器人共用同一个 `FEISHU_APP_ID`）。

### 第一步：在飞书开放平台完成三项配置

1. **权限配置**：为该独立应用开通 `im:message:send_as_bot` 权限，并启用机器人能力。
2. **回调订阅（长连接模式）**：在“事件与回调 -> 回调配置”中将订阅方式设为**使用长连接接收回调**，并添加回调 **`card.action.trigger`**（卡片回传交互）。这一步无需准备公网域名、服务器或内网穿透。
3. **发布版本**：创建应用版本并完成企业内发布，然后把该机器人拉入目标群聊或直接与其单聊发一条消息建立会话。

### 第二步：配置白名单并启动 `interactive` 模式

在私有环境变量文件中填入该独立应用的凭据，并且**必须配置 `ALLOWED_FEISHU_USERS`**（允许操作卡片按钮的飞书 `open_id`、`user_id` 或 `union_id`，多个以英文逗号分隔）。因为按钮控制遵循严格 fail-closed 策略，所以未配置白名单或点击者不在白名单中时，桥接进程会直接拒绝放行并返回提示：

```dotenv
DISPATCHD_URL=http://127.0.0.1:8420
DISPATCHD_SERVER_KEY=change-me-local-secret

# 独立监控专用飞书应用（不与 Hermes 共用 App ID）
FEISHU_APP_ID=cli_example_monitor_app
FEISHU_APP_SECRET=change-me-monitor-secret
FEISHU_OPEN_ID=ou_example_owner

DISPATCHD_FEISHU_MODE=interactive
ALLOWED_FEISHU_USERS=ou_example_owner
# 可选：进一步限制企业租户 tenant_key
# ALLOWED_FEISHU_TENANTS=tenant_example
```

启动全交互桥接进程：

```bash
dispatchd feishu-bridge --env-file ~/.config/dispatchd/feishu-monitor.env --mode interactive
```

当任务触发命令或文件写入审批时，卡片会呈现橙色审批框及「允许一次」「拒绝」「取消任务」按钮；每次点击均携带 `approval_id` 与 `gate_version` 乐观锁请求 `POST /v1/tasks/{task_id}/approval`，因此多人并发点击或重复点击不会触发误放行，过期版本会直接收到飞书 Toast 冲突提示并同步最新卡片状态。

## 五、常用选项与运行特性

`dispatchd feishu-bridge` 支持以下常用参数（所有参数均可通过命令行或环境变量覆盖）：

| 参数 | 对应环境变量 | 默认值 | 说明 |
|:--|:--|:--|:--|
| `--mode` | `DISPATCHD_FEISHU_MODE` | `push` | `push` 纯推送模式，或 `interactive` 长连接交互模式 |
| `--card-mode` | `DISPATCHD_FEISHU_CARD_MODE` | `per_task` | `per_task` 每任务独立一张卡，或 `overview` 只读单卡总览看板（仅配合 `--mode push` 使用） |
| `--throttle` | `DISPATCHD_FEISHU_THROTTLE_SECONDS` | `1.8` | 常规轨迹刷新节流间隔（秒，范围 `0.5` 至 `30.0`），状态跃迁立即刷新 |
| `--heartbeat` | `DISPATCHD_FEISHU_HEARTBEAT_SECONDS` | `15.0` | 运行中任务无新轨迹时更新已用时长的心跳间隔（秒，`0` 表示关闭） |
| `--state-file` | `DISPATCHD_FEISHU_STATE_FILE` | 无 | 可选私有 JSON 状态文件，保存活跃 `task_id -> message_id` 映射，重启桥接后续刷同一张卡 |
| `--domain` | `FEISHU_DOMAIN` | `feishu` | `feishu`（国内飞书）、`lark`（海外 Lark）或自定义 `https://` 域名 |
| `--no-attach-existing` | `DISPATCHD_FEISHU_ATTACH_EXISTING=false` | 否 | 启动时跳过已经处于运行中的存量任务，仅跟踪后续新任务 |

### 内置可靠性与防限流机制

1. **节流合并与关键跃迁即时刷新**：运行中的高频工具调用按 `--throttle` 窗口合并为一次尾沿原地 `PATCH`（远低于飞书单消息 5 QPS 上限）；一旦发生状态跃迁（排队转运行、进入等待审批或等待回复、暂停、恢复、终态完成/失败/取消），立刻绕过节流窗口刷新卡片。
2. **结构指纹去重**：当 `dispatchd` 下发相同快照且任务状态与轨迹未变化时，直接跳过飞书 `PATCH` 请求，既减少接口配额消耗也避免重复触发客户端重绘。
3. **自动重连与状态恢复**：订阅 `/v1/events` 的 SSE 流内置指数退避重连，在 `dispatchd` 触发退出码 `75` 计划热重启后可自动恢复连接并同步最新任务快照。
4. **卡片体积保护与内存有界清理**：单张卡片严格控制在 `24 KB` UTF-8 字节以内（低于飞书 `30 KB` 硬上限），超长轨迹与报错自动分档截断；单任务轨迹节点最多保留 80 条，已完成任务映射按 TTL 与数量上限自动清理，防止长跑内存泄漏。

## 六、常见问题排查

1. **启动报错 `Feishu integration requires optional dependency lark-oapi`**：说明只安装了核心 `dispatchd`，请执行 `pip install "dispatchd[feishu]"` 补装可选依赖。
2. **点击按钮提示 `未配置 ALLOWED_FEISHU_USERS 操作白名单`**：这是 `interactive` 模式的安全 fail-closed 保护。请先获取你在该应用下的 `open_id` 并写入 `ALLOWED_FEISHU_USERS` 后重启桥接进程。
3. **Hermes 突然漏收飞书消息**：请核对是否误用与 Hermes 相同的 `FEISHU_APP_ID` 启动了 `--mode interactive`。共用同一应用时请改回 `--mode push`，或者为监控卡片单独创建一个飞书应用。
4. **提示缺少权限（错误码 `230027` 或 `99991672`）**：请在飞书开放平台确认应用已开通 `im:message:send_as_bot` 并已发布上线版本；如发送到群聊，请确认机器人已被拉入该群。
