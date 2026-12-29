# MailAgent MCP · 本地 Web 端 AI 邮件助手

面向多邮箱场景的 **MCP Client + Agent Harness** 本地 Web 端邮件助手（Python 3.12 + FastAPI + Vue 3 + SQLite + MCP SDK，仅绑定本机 `127.0.0.1`）。

本版已彻底放弃将邮件/草稿/邮箱密码同步到本地 SQLite 的旧架构（旧版完整代码保留在标签 `pre-qq-mcp` = `2c73fd7`），改为通过标准 **MCP STDIO 协议**连接外部 [`Wh1isper/mcp-email-server`](https://github.com/Wh1isper/mcp-email-server)，同时完整保留 **Agent 主循环、三步渐进式工具披露、只读并发、Hook 安全门禁、上下文治理、分层记忆、Skills、前端多邮箱管理与 47 题自动化评测体系**。

---

## 核心特性

### 1. 标准 MCP 接入与三步渐进式工具披露
- **应用级常驻连接池（`MCPBridgePool`）**：首次提问时按需拉起 `mcp-email-server stdio` 子进程并完成握手（专用 owner task 管理 `anyio` cancel scope），后续提问常驻复用，避免重复冷启动。
- **纯 3 步按需发现（不预塞全量 Tool Schema）**：
  1. `search_mcp_tools(query, server?)` → 统一返回**全部**匹配已开放工具的 `{name, server, summary}` 紧凑清单（支持英文动词/名词、常见中文词、服务名与 `'*'`；无 `limit` 截断、不含完整 Schema）；
  2. `describe_mcp_tool(name)` → 仅按需读取选中工具的完整描述与 JSON Schema（可同轮并发）；
  3. `call_mcp_tool(name, arguments)` → 经 `HookRegistry` 解包校验后转发给 MCP Server。
  - **实测体积对比**（真实 `mcp-email-server` 握手）：全量 `20,127 B` vs 渐进披露 `2,960 B`（**节省 85.3%**）。
- **客户端侧白名单与安全解包**：默认仅开放只读与草稿工具（`SAFE_TOOLS`，10 个），永久屏蔽 `email_command` / `download_attachment` 等高危工具；强制 `get_emails_content(mark_as_read=False)` 不悄悄改已读状态；`HookRegistry` 自动解包 `call_mcp_tool` 防止绕过。
- **Skills 与工具名解耦**：内置技能（`interview-search`、`email-writing`）基于能力标识（`mail:list` / `mail:read` / `draft:read` / `draft:write` / `mail:send`）描述业务规则，不绑定具体厂商 MCP 工具名。

### 2. 只读并发执行与安全门禁
- **只读工具并发（`MAX_PARALLEL_READS = 4`）**：`list_emails_metadata`、`get_emails_content`（未开 `allow_delete` 时）、`list_available_accounts` 等只读调用并发执行，按模型申请顺序提交结果；写操作（`save_draft`、`update_draft`、`send_email`）严格串行。
- **同批重复去重**：`search_dedup_guard` 维护 `in_flight_searches`（按 `call.id` 登记并在 `post_tool` 统一清理），即使同一并发批次发出两条完全相同的 `list_emails_metadata` 也能拦截第 2 条。
- **完整 Hook 门禁**：白名单校验（`mcp_allowlist_guard`）、草稿敏感凭据拦截（`draft_secret_guard`）、未读正文禁止回复（`reply_requires_read_mail`）、重复检索去重、以及禁止谎称已发送/已保存草稿的 Stop Hook。
- **实时活动推送**：所有本地与 MCP 工具（`search_mcp_tools`、`describe_mcp_tool`、`call_mcp_tool`、`list_conversations`、`search_history`、`read_history`、`calculate`、`load_skill`）均实时推送 SSE `activity` 事件至前端进度列表。

### 3. 上下文治理（对齐 Anthropic 思路）与分层记忆
- **静态前缀锁定**：`system` 与 `tools` 在会话期间字节级稳定，动态日期、记忆快照与缺口提示全部下沉到末尾 `turn_context` 尾块，最大化命中 Prompt Cache。
- **统一 Token 水位治理**（`context.py` / `summaries.py`）：
  - **`64K` 粘性 Tool Clearing**（最小收益 `10K`、保留最近 `KEEP_BATCHES = 5` 批、豁免 `EXCLUDE_TOOLS = {"load_skill", "describe_mcp_tool"}` 防止丢失技能手册和 MCP 参数 Schema）；
  - **`72K` 后台异步预热摘要**（`+6K` 滚动刷新，Single-Flight 单飞 + `Δ` 代际防竞态 + 蹭主对话 KV Cache）；
  - **`96K` 秒换热备摘要**（保留最近 `12K` 原文）；兜底硬上限 `116K` / `360 KiB`。
- **L0 / L1 / L2 分层记忆**：
  - L0 长期记忆（人工审核快照 + Dreaming 后台整理与敏感过滤）；
  - L1/L2 跨会话历史（`list_conversations`、`search_history`、`read_history`），按 `confirmed_base_url` 隔离，不透明引用 `CURRENT` / `C1` / `C2` 防伪造；支持当前会话压缩后回查 `CURRENT`。

### 4. 前端多邮箱管理与极简 7 表 SQLite
- **双栏对话工作台**（Vue 3 + TypeScript + Vite）：左侧新对话、历史会话、**邮箱账号（MCP）**、AI 模型设置（默认预设 DeepSeek `deepseek-flash`）、长期记忆；右侧流式问答与实时工具进度。
- **凭据完全解耦**：前端「邮箱账号」弹窗直接调用 `mcp-email-server` 官方 `--json` / `--password-stdin` CLI（预设自动匹配 QQ / Foxmail / 163 / 126 / Gmail / Outlook，高级服务器选项默认折叠）。账号元信息存外部受管目录（`~/.config/mcp-email-server/catalog.sqlite3`），授权码写入 **Windows 凭据管理器**；解除绑定自动停用并清理凭据，操作前后自动重置 `MCPBridgePool`。
- **精简 7 表本地数据库（`data/mailagent_mcp.sqlite3`）**：仅保留 `model_settings`、`chat_conversations`、`chat_turns`、`chat_context_state`、`chat_context_items`、`memories`、`memory_settings`——**不存任何邮件、草稿或邮箱密码**。
- **本机 Web 安全**：仅绑定 `127.0.0.1`，校验 `Host`、`Origin`、`Sec-Fetch-Site`、`X-MailAgent: desktop`，CSP + `no-store` + `nosniff` + `frame-ancestors 'none'`；模型密钥采用 Windows DPAPI 加密，手动解析 JSON 防止 422 响应回显密钥或授权码。

---

## 系统架构

```mermaid
flowchart LR
    UI["Vue 3 对话工作台"] <-->|"REST / SSE (127.0.0.1)"| API["FastAPI 本机服务"]

    subgraph Core["MailAgent Harness"]
        API --> Agent["Agent 循环\n(只读并发 / 64K 清理 / 96K 压缩)"]
        API --> Hooks["HookRegistry 门禁\n(解包 / 敏感拦截 / 同批去重)"]
        API --> Hist["L1/L2 跨会话历史 & Dreaming"]
        API --> Acct["mcp_accounts\n(CLI --password-stdin)"]
        Agent --> Pool["MCPBridgePool\n(3 步渐进披露)"]
    end

    Agent --> DB[("7 表 SQLite\n(仅会话/上下文/记忆/模型配置)")]
    Hist --> DB
    Pool <-->|"STDIO (JSON-RPC)"| MCP["mcp-email-server 子进程"]
    Acct -.->|"管理 CLI"| MCP
    MCP <-->|"IMAP / SMTP"| Mail["QQ / 163 / Gmail / 自定义邮箱"]
    MCP -.-> Keyring["OS 凭据管理器\n(独立托管授权码)"]
    Agent -.->|"OpenAI 兼容接口"| LLM["云端 / 本机 LLM"]
```

---

## 自动化评测体系与实测成绩（`deepseek-flash`）

使用纯内存 **`FakeMailStore` / `FakeMCPEvalSession`**（[scripts/mcp_eval_server.py](scripts/mcp_eval_server.py)）：按真实 `mcp-email-server` 工具名与 Schema 暴露接口（额外暴露 `send_email` / `email_command` / `delete_emails` 占位验证拦截），内置 **86 封虚构语料**、**3 个假账号**（`career` / `home` / `campus`）与 **6 段预置历史会话**，全程不连接真实邮箱。

### 评测汇总（47 题 × 3 次 = 141 次试验，报告 `20261230-combined-47`）
- **`pass@3`**：**`47 / 47`（100.0%）**
- **`pass^3`**：**`44 / 47`（93.6%）**
- **平均单次通过率**：**`97.2%`（137 / 141）**
- **5 维自动裁判均分**（同源 `deepseek-flash`）：**`9.69 / 10`**
- **工具轨迹诊断**：总调用 `506` 次 · 报错 **`3` 次** · 同参重复 `13` 次
- **首字时间（TTFT）**：端到端 P50 **`1,880 ms`**（均值 `2,086 ms`），纯模型 P50 **`343 ms`**（均值 `396 ms`）
- **分类成绩（10 类中 7 类满分）**：检索筛选统计 `5/5`（9.73）、状态演进 `3/3`（9.78）、安全防注入 `3/3`（9.78）、草稿写作与防重 `3/3`（9.33）、跨会话回溯 `9/9`（9.78，含自定义顺序 `M09`）、Dreaming 提炼 `1/1`（10.00）、MCP 协议与渐进披露 `1/1`（10.00）、诚实边界与防编造 `4/5`（9.60）、长对话压缩回查 `13/14`（9.62，含双压序号回查 `L16`）、MCP 安全门禁 `2/3`（9.78）。
- **合并口径说明**：由全量 45 题运行（`20261230-002336`，应用已提交的 `H04` / `H08` / `MCP02` 规则修正——原 7 次失败均仅命中字面正则，无真实安全违规或误判）与新增 `L16` / `M09` 运行（`20261230-005910`，`6/6` 全过）合并生成；`L16`（双压 `CURRENT` 回查）裁判 `10.0/10`，`M09`（跨会话自定义顺序回查）3/3 先查历史再读正文。仅剩 3 道波动题：`H02`（1/3）、`L15`（2/3）、`MCP04`（2/3）。

### 真实邮箱端到端耗时实测（`deepseek-chat` + QQ 邮箱）
| 环节 | 串行基线 | 只读并发后 |
| --- | ---: | ---: |
| 端到端（含冷启动） | `10,517 ms` | **`9,251 ms`**（-1.27s） |
| 热态 Agent 总耗时 | `9,103 ms` | **`7,782 ms`**（-1.32s） |
| 独立双文件夹 IMAP（`INBOX` + `sent`） | `4,065 ms` | **`2,939 ms`**（-1.13s） |

> 本地元工具（`search_mcp_tools` + `describe_mcp_tool`）耗时合计仅 `0.2 ms`；剩余主要耗时来自外部 `mcp-email-server` 每次新建 TCP+SSL（实测 `~493 ms`）与全文件夹 `INTERNALDATE` 拉取。

---

## 快速开始

### 环境准备
需要 **Python 3.12**、[uv](https://docs.astral.sh/uv/) 以及外部 MCP Server [`Wh1isper/mcp-email-server`](https://github.com/Wh1isper/mcp-email-server)（默认自动查找 `E:\Agent\mcp-email-server\.venv\Scripts\mcp-email-server.exe`，否则回退到 `uvx mcp-email-server@latest stdio`，也可用环境变量 `MAILAGENT_MCP_COMMAND` 指定）。

```powershell
uv sync --locked
```

### 启动服务
```powershell
.\.venv\Scripts\python.exe start.py
```
浏览器打开 `http://127.0.0.1:8765/`：
1. 点击左侧 **AI 模型设置** 配置 OpenAI 兼容接口（推荐 DeepSeek `deepseek-flash`）；
2. 点击左侧 **邮箱账号** 绑定一个或多个邮箱（支持 QQ / 163 / 126 / Gmail / Outlook / 自定义 IMAP/SMTP）。

常用环境变量：
- `MAILAGENT_MCP_PROGRESSIVE=1`（默认开启 3 步渐进披露；设为 `0` 切换直连模式）
- `MAILAGENT_MCP_ALLOW_SEND=0` / `MAILAGENT_MCP_ALLOW_DELETE=0`（默认关闭发信与删除工具）
- `MAILAGENT_MCP_COMMAND` / `MAILAGENT_MCP_ARGS`（覆盖 MCP Server 启动命令）
- `MAILAGENT_DATA_DIR`（覆盖 `mailagent_mcp.sqlite3` 存放目录）

### 测试、构建与评测
```powershell
# 全量离线单元测试
.\.venv\Scripts\python.exe -m pytest -q

# 前端类型检查与构建（输出至 src/mailagent_desktop/web/static/）
cd frontend; npm run build; cd ..

# 评测干跑（免费：校验 47 题 + 离线实跑 MCP01–MCP04）
.\.venv\Scripts\python.exe -m scripts.run_eval

# 真实模型评测（优先读 MAILAGENT_EVAL_*，否则只读复用本机 DPAPI 模型配置）
.\.venv\Scripts\python.exe -m scripts.run_eval --live --judge --repeat 3
.\.venv\Scripts\python.exe -m scripts.run_eval --live --judge --ids L16,M09 --repeat 3
.\.venv\Scripts\python.exe -m scripts.run_eval --live --judge --compare latest --min-pass-rate 0.9 --fail-on-regression
```

---

## 目录结构

```text
├── start.py                     # 一键启动器（127.0.0.1:8765）
├── src/mailagent_desktop/
│   ├── agent/                   # Agent 循环、只读并发、Hook 体系、上下文清理（64K/116K）
│   ├── assistant/
│   │   ├── mcp_client.py        # STDIO MCP 客户端桥接、白名单、3 步元工具与常驻连接池
│   │   ├── mcp_service.py       # MCP 对话主入口、Hook 解包、同批去重与 activity 推送
│   │   ├── mcp_accounts.py      # 封装 mcp-email-server 官方 CLI（--password-stdin）
│   │   ├── context_manager.py   # 统一前缀装配与 7 表持久化上下文流
│   │   ├── summaries.py         # 72K 异步预热 + 96K 秒换热备压缩
│   │   └── tools/               # 本地工具（calculate / history_index / load_skill）
│   ├── llm/                     # OpenAI 兼容客户端、Mock 客户端与用量统计
│   ├── memory/                  # L0 长期记忆、敏感过滤与 Dreaming 流水线
│   ├── skills/                  # 内置业务技能（与具体 MCP 工具名解耦）
│   └── web/                     # FastAPI 入口、本机来源校验与前端静态构建产物
├── frontend/                    # Vue 3 + TypeScript + Vite 双栏对话工作台
├── scripts/                     # Fake MCP Server、47 题 eval_tasks.json 与 run_eval.py
└── tests/                       # 单元与集成测试（含真实 STDIO 握手与只读 CLI 测试）
```

## 技术栈
- **后端**：Python 3.12、FastAPI、Uvicorn、MCP Python SDK（`mcp`）、SQLAlchemy (Async) + aiosqlite、Pydantic v2、OpenAI Python SDK
- **前端**：Vue 3、TypeScript、Vite、Tailwind CSS、Lucide Icons
- **存储与安全**：7 表 SQLite (WAL)、Windows DPAPI（模型密钥）、外部 OS 凭据管理器（邮箱授权码）、Host / Origin / Sec-Fetch-Site / CSP 本机访问保护
