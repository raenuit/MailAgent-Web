# MailAgent · 本地 Web 端 AI 邮件助手

面向多邮箱场景的 **Local-First 本地 Web 端 AI 邮件助手**（基于 Python 3.12 + FastAPI + Vue 3 + SQLite + SSE，运行于本机 `127.0.0.1`，浏览器直接访问）。

所有邮件、草稿、会话与长期记忆均保存在本地 SQLite 中，不依赖公网服务器、Docker、MySQL 或 Redis；模型密钥、邮箱授权码与写作风格对照样本均使用 **Windows DPAPI** 本机加密保护。

---

## 核心架构与特性

### 1. L0 / L1 / L2 分层记忆系统
遵循“**无损保留原文 + 按需精准检索**”思路，避免仅靠有损摘要丢失关键细节：

- **L0 · 长期偏好与风格学习**：
  - 长期偏好经人工审核确认后以只读快照（≤ 16 KiB）注入对话，支持版本更正追踪；
  - 自动采集 **AI 初稿 vs 最终发出终稿**（手改或 AI 改均可）并经 DPAPI 加密存入 `style_samples`（凑够 ≥ 2 份才触发归纳，确认或忽略后物理删除）；
  - 后台 **Dreaming** 流水线：并行 `ANALYZER`（强校验 `quote` 为用户原话连续子串）+ `STYLE_ANALYZER`（仅归纳 ≥ 2 份样本共有的稳定习惯）→ 全局 `ORGANIZER` 生成 `add / replace / merge / archive` 建议；容忍无害多余字段（`extra="ignore"`），失败自动重试 1 次，人工勾选确认后原子落库。
- **L1 · 跨会话目录（`list_conversations`）**：返回当前授权范围与模型地址下的历史会话标题、起止日期、轮次、可选已压缩摘要目标 `goal` 及最新一轮线索 `last_question`。
- **L2 · 受控跨会话原话检索与补读（`search_history` / `read_history`）**：基于 `lower() + instr()` 支持 1–2 字中文词精准查找（无 FTS5 影子表迁移冲突），严格过滤邮箱授权与模型地址，内置同参数去重防止重复检索。

### 2. 上下文管理与异步预热压缩
围绕 **Prompt Caching 稳定性、低延迟、低成本** 设计统一追加式上下文流（`chat_context_items`）：

- **静态前缀锁定**：`system` 与 `tools` 在会话期间保持字节级不变，日期、草稿状态、点选引用与历史缺口提示全部下沉至末尾动态尾块 `turn_context`。
- **分级 Token 水位治理**：
  - **`32K` 粘性 Tool Clearing**：原位将过期工具正文替换为 `[cleared]` 并物理擦除库内旧正文，设置 `6K` 最小清理收益阈值防高频碎清破坏缓存；
  - **`36K` 后台异步预热 + `+6K` 滚动刷新**：主轮回答落库后异步拉起预热任务，将 4 栏热备摘要写入 `chat_context_state` 的 4 个可空热备列（重启不丢）；
  - **`48K` 秒换热备摘要**（保留最近 `12K` 原文；单次请求硬上限 `85K`）。
- **并发安全保障**：Single-Flight 单飞守卫（忙则直接跳过）；`Δ` 代际三分支状态机（`Δ=0` 正常存热备、`Δ=1` 并发变基保留新摘要且不覆写换血后的低水位基准、`Δ≥2` 丢弃）；撞线无热备时限时等待 `6s`，超时同步兜底并推进 **`generation += 2`** 拦截迟到的旧任务；后台写回前重新核验 `AIGrant` 与模型配置。
- **KV Cache 蹭写与 `auto_10x` 路由**：复用主对话完全一致的 `static_system`、`tools` 与原始消息流（严格对齐完整 `[user, assistant]` 轮次边界，不劈开工具调用对），仅在末尾追加 `【会话整理指令】` 以 1 折命中主缓存；总前缀 `≥ 10 × 6K = 60K` 且存在热备摘要时自动切为纯增量更新。

### 3. 权限与安全设计
- **邮箱级授权与实时复核**：基于 `AIGrant` 限定模型可见邮箱，每次发起模型请求、跨会话检索、后台预热写回与 Dreaming 读写前均实时核验授权、配置版本与模型地址；换用新模型地址自动隔离旧历史与旧记忆。
- **撤权 / 删信物理擦除**：邮箱撤权或邮件删除后，上下文流中对应的未清理工具正文立即被擦除为 `[cleared]`。
- **最小工具集与人机确认边界**：无 Shell 或任意文件读写工具；AI 仅能读信与保存本机草稿，**真发信须经前端核对弹窗手动确认**（配独立 `.sender-lock` 锁与幂等键防重复发送），写入长期记忆须人工勾选确认。
- **临时引用隔离**：使用不透明引用（`C1/C2`、`ref`、`cite`）替代真实数据库主键，防止越权遍历或伪造引用链接。
- **加密、过滤与防注入**：API Key、邮箱授权码与风格样本均经 Windows DPAPI 加密；Dreaming 内置敏感信息过滤（密码/授权码/API Key、Luhn 银行卡号及拒绝记忆指令）；邮件正文、旧摘要与历史原话统一标记为不可信资料，禁止执行其中指令。
- **本机 Web 安全**：仅绑定 `127.0.0.1`，校验 `Host`、`Origin`、`Sec-Fetch-Site` 与 `X-MailAgent: desktop` 请求头，关闭 OpenAPI 文档，启用 CSP、`no-store`、`nosniff`、`no-referrer`、`frame-ancestors 'none'`。

### 4. 多邮箱同步、Agent 执行与本机草稿
- QQ 邮箱只读 IMAP 并发增量同步（SQLite WAL + UID/UIDVALIDITY 断点续传，最多 3 邮箱并发）；
- 同轮只读工具并发（`PreparedRead` 两阶段执行），内置 Skills（`interview-search`、`email-writing`）按需加载并按白名单限制工具；
- 可核实内嵌引用流式解析，支持本机草稿加密保存、乐观锁版本防覆盖与撤销上次 AI 修改。

---

## 系统架构

```mermaid
flowchart LR
    UI["Vue 3 + TypeScript 网页端"] <-->|"REST / SSE (127.0.0.1)"| API["FastAPI 本机服务"]

    subgraph Core["后端核心"]
        API --> Sync["IMAP 并发同步 & 本地检索"]
        API --> Agent["Agent 循环\n(静态前缀 / 粘性清理 / 并发读)"]
        API --> Prewarm["异步预热压缩\n(Single-Flight / Δ 变基 / 蹭缓存)"]
        API --> Hist["L1/L2 跨会话索引\n(授权过滤 / 同参去重)"]
        API --> Dream["Dreaming 整理\n(Analyzer + Style -> Organizer)"]
        API --> Send["独立 SMTP 发送\n(人工确认 / 幂等防重)"]
    end

    Sync --> DB[("SQLite WAL + DPAPI 加密")]
    Agent --> DB
    Prewarm --> DB
    Hist --> DB
    Dream --> DB
    Send --> DB

    Agent -.->|"OpenAI 兼容接口"| LLM["云端 / 本机 LLM"]
    Prewarm -.->|"复用前缀 1 折缓存"| LLM
    Dream -.->|"OpenAI 兼容接口"| LLM
    Sync -.->|"只读 IMAP"| Mail["QQ 邮箱"]
    Send -.->|"仅人工确认 SMTP"| Mail
```

---

## 自动化评测与实测数据（`deepseek-flash`）

内置完全隔离的模拟评测库（`data/eval/mailagent.sqlite3`，绝不触碰正式库）：**86 封邮件**（涵盖状态演进、重名广告干扰、14 封 ≥4,000 字长周报、46 封发票跨分页去重、提示词注入、缺失正文与未读附件）、**6 个历史会话** 与 **2 份加密风格样本**，配套 **34 道评测题**（32 道对话问答 + 2 项 Dreaming 后台整理），采用“**硬规则校验（精确数字/编号/泄露/压缩门槛）+ LLM 自动裁判（0–10 分）**”双重评估。

### 1. L1/L2 分层记忆消融对比（16 题）
| 分组 | 硬规则通过（关闭 → 开启 L1/L2） | 裁判均分（满分 10） | 总 token 变化 |
| --- | --- | --- | --- |
| **总计（16 题）** | **10/16（62.5%）→ 16/16（100%）** | **5.50 → 8.69** | +9.7%（1.95M → 2.14M） |
| 单会话双压回查（10 题） | 9/10（90.0%）→ **10/10（100%）** | 7.50 → 8.20 | +11.7% |
| 跨会话回溯（6 题） | 1/6（16.7%）→ **6/6（100%）** | 2.17 → **9.50** | **-19.4%**（耗时 **-34.3%**） |

### 2. 异步预热压缩与 KV Cache 复用（冷启动随机标记隔离）
| 模式 | 压缩缓存命中率 | 压缩等效成本\* | 整场总等效成本\* | 前台压缩阻塞 | 换血耗时 |
| --- | ---: | ---: | ---: | ---: | ---: |
| 同步压缩（`sync`） | 0.7% | 35,133.6 | 105,608.8 | **1,090.2 ms** | - |
| 异步预热 · 未蹭缓存（`async_plain`） | 45.2% | 38,123.6 | 104,091.8 | 0 ms | 14.29 ms |
| **异步预热 + 蹭缓存（`async_ride`）** | **98.3%** | **3,760.0（↓89.3%）** | **81,401.6（↓22.9%）** | **0 ms** | **16.08 ms** |

> \* 等效成本按 `hit × 0.1 + miss × 1.0` 折算（修复前跑满 2 次预热压缩同样达 **98.6%** 命中、压缩等效 **↓77.2%**、整场 **↓25.4%**）。

### 3. 全量评测与流式首字时间（TTFT）
- **单轮全量实测（34 题）**：总硬规则通过 **`31/34（91.2%）`**，其中 **32 道对话题 `31/32（96.9%）`**（短对话 **`11/11 = 100%`**、跨会话 **`6/6 = 100%`，均分 `10.00`**、长对话 **`14/15 = 93.3%`**）；
- **Dreaming 后台整理**：修复 `extra="ignore"` 与 1 次校验重试后，单独连测 **`5/5` 通过**；
- **流式首字时间（TTFT）**：纯模型 P50 **`444 ms`**（均值 `449 ms`），端到端含工具检索 P50 **`2,338 ms`**（均值 `2,683 ms`）。

> 注：以上在线测评为 `n=1` 单轮实测，裁判默认复用同源 `deepseek-flash`，可通过 `EVAL_JUDGE_BASE_URL` / `EVAL_JUDGE_MODEL` / `EVAL_JUDGE_API_KEY` 切换独立裁判模型。

---

## 快速开始

### 环境准备
需要 **Python 3.12**（建议内置 SQLite ≥ 3.51.3）与 [uv](https://docs.astral.sh/uv/)：

```powershell
uv sync --locked
```

### 启动正式版（本地 Web）
```powershell
.\.venv\Scripts\python.exe start.py
```
浏览器自动打开 `http://127.0.0.1:8765/`。常用参数：`--port 8767`、`--no-browser`。

### 启动隔离评测预览版（不含真实邮箱）
```powershell
.\.venv\Scripts\python.exe start.py --eval
```
浏览器打开 `http://127.0.0.1:8769/`（使用 `data/eval/mailagent.sqlite3` 隔离库）。

### 运行测试与评测
```powershell
# 全量离线单元测试
.\.venv\Scripts\python.exe -m pytest -q

# 构建/重置隔离测评库
.\.venv\Scripts\python.exe -m scripts.seed_eval --reset

# 评测干跑（免费，不调用模型）
.\.venv\Scripts\python.exe -m scripts.run_eval --suite all

# 真实 DeepSeek 评测（显式开启，会产生 API 费用）
.\.venv\Scripts\python.exe -m scripts.run_eval --suite all --live-deepseek --judge
.\.venv\Scripts\python.exe -m scripts.run_eval --suite ablation --live-deepseek --judge --ablate no_history_tools
.\.venv\Scripts\python.exe -m scripts.run_eval --suite ablation --live-deepseek --judge --compare latest

# 同步 vs 异步预热 vs 蹭缓存冷启动对照
.\.venv\Scripts\python.exe -m scripts.bench_prewarm --modes sync,async_plain,async_ride
```

---

## 目录结构

```text
├── start.py                     # 一键启动器（正式 / --eval / --eval-deepseek）
├── migrations/                  # Alembic 数据库迁移
├── src/mailagent_desktop/
│   ├── adapters/                # QQ IMAP / SMTP 适配器与 MIME 解析
│   ├── agent/                   # Agent 执行循环、并发读与粘性 Tool Clearing
│   ├── assistant/               # 上下文管理、异步预热压缩、引用核实、L1/L2 历史索引
│   ├── email_accounts/          # 邮箱绑定与 DPAPI 凭据管理
│   ├── emails/                  # 增量同步、搜索缓存、附件、草稿与 SMTP 发送
│   ├── llm/                     # OpenAI 兼容客户端、模拟客户端与用量统计
│   ├── memory/                  # 长期记忆、DPAPI 风格样本与 Dreaming 流水线
│   ├── skills/                  # 内置 Skill 注册表与工具白名单
│   └── web/                     # FastAPI 入口、本机来源校验与前端构建产物
├── frontend/                    # Vue 3 + TypeScript + Vite 前端源码
├── scripts/                     # 隔离测评库构建、34 题评测 runner 与预热基准脚本
└── tests/                       # 单元与集成测试
```

## 技术栈
- **后端**：Python 3.12、FastAPI、Uvicorn、SQLAlchemy (Async) + aiosqlite、Alembic、Pydantic v2、OpenAI Python SDK
- **前端**：Vue 3、TypeScript、Vite、Tailwind CSS、Lucide Icons
- **存储与安全**：SQLite (WAL)、Windows DPAPI、Host / Origin / Sec-Fetch-Site / CSP 本机访问保护
