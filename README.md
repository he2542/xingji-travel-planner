# 行迹 · 多智能体旅行规划工作台 (Xingji Travel Planner)

<div align="center">
  <img src="./docs/images/architecture-overview.svg" alt="行迹多智能体旅行规划系统架构图" width="800">

  <p>面向动态行程约束与全链路可观测的 AI Agent 工程化实践（LangGraph DAG · 分级自修 · 冻结证据评测）</p>

  <p>
    <img src="https://img.shields.io/badge/Python-3.12-3776AB?logo=python&logoColor=white" alt="Python 3.12">
    <img src="https://img.shields.io/badge/FastAPI-Async-009688?logo=fastapi&logoColor=white" alt="FastAPI Async">
    <img src="https://img.shields.io/badge/LangGraph-StateGraph-1C3C3C" alt="LangGraph StateGraph">
    <img src="https://img.shields.io/badge/Vue_3-Vue_Flow-4FC08D?logo=vuedotjs&logoColor=white" alt="Vue 3 + Vue Flow">
    <img src="https://img.shields.io/badge/SQLite-WAL_v5-003B57?logo=sqlite&logoColor=white" alt="SQLite WAL v5">
    <img src="https://img.shields.io/badge/Langfuse-v4_OTel-6D28D9" alt="Langfuse v4 OTel">
    <img src="https://img.shields.io/badge/Pytest-375_Passed-059669?logo=pytest&logoColor=white" alt="375 Passed">
  </p>
</div>

## 📖 项目概述

**行迹（Xingji）** 是一个把复杂多步骤旅行规划组织为可交互协作图的 AI Agent 工程系统。项目面向真实业务里最容易翻车的四类问题——**长上下文膨胀、工具调用不可控、行程幻觉与算术漂移、中断或多轮更正被迫全量重跑**——构建了完整的状态图执行、分级自修复、全链路可观测与评估闭环：

> **`需求整理（brief）→ 顾问/天气并行检索（advisor / weather）→ 预算统筹（budget）→ 行程编排（itinerary）→ 10 规则 Verifier 校验 → L1 0ms 本地自修 / L2 按天 PlanPatch`**

系统同时提供**零费用离线演示模式**（固定样例，实时演示节点图与事件时间轴回放）与**真实模型生成模式**（支持任意 OpenAI 兼容接口 + 博查中文实时检索 / DuckDuckGo & Wikivoyage 免费兜底 + Open-Meteo 实时天气），所有优化均沉淀了同口径可复现的评测脚本、原始指标与对照报告。

> **口径与边界**：预算和活动费用默认采用 `CNY` 按全体人员口径估算（非可预订报价）；所有外部 API 密钥仅保留在 `.env` 运行环境，不进入仓库；本地单/多 Agent 确定性模拟对照实验（`/travel/lab`）仅在开发模式与 loopback 地址开放，不编入生产构建。

## 🚀 核心特性

- **可交互协作图与事件回放**：前端基于 Vue 3 + Vue Flow 实时呈现节点输入摘要、工具调用、来源绑定与事件时间轴；回放基于持久化递增事件客户端重建，不重复触发模型
- **模型驱动工具调用与标准 MCP 服务**：`advisor`/`budget` 通过受控 Function Calling 循环按需调用 `search_travel_info`、`get_weather_forecast`、`check_budget_allocation`，内置参数校验、超时与配额拦截及并发天气缓存；同一套契约通过标准 JSON-RPC 2.0 stdio MCP 服务（`python -m app.mcp_server`）暴露给独立客户端
- **按职责上下文投影与压缩**：各节点仅投影必要状态、相关证据与硬约束，控制同批 20 条真实外部来源时，节点上下文字符数减少 **`50.7%`**、真实 `qwen-plus` 输入 Token 净降 **`28.5%`**
- **SQLite WAL 持久化检查点与 DAG 局部重算**：节点完成与工具缓存原子落盘，进程中断后自动续跑且外部搜索/天气零重复（增量总 Token **`-33.7%`**）；终态任务支持连续自然语言/结构化更正（`POST /correct`），按 DAG 依赖仅重跑受影响节点，单次更正省 **`75.0%`** 模型调用
- **10 规则结构化 Verifier + L1/L2 分级自修复**：离线独立裁判通过率从 V1 **`33.3% (2/6)`** 提升至 V2 **`100.0% (6/6)`**；L1 本地确定性 0ms 自动重算消除算术偏差（真实苏州题降耗时 **`27.7%`**、省 Token **`24.0%`**），L2 按天定向 `PlanPatch` 局部替换并支持变差自动回滚
- **Langfuse v4 原生 OTel 全链路可观测**：按任务串联 Workflow / Node / Tool / LLM 调用树，自动写入行程有效性、修订触发、警告数与上下文节省比例 4 项质检评分，内置双层密钥脱敏与故障隔离
- **评估驱动的模型选型与人机盲标闭环**：冻结真实证据完成 `qwen-flash` / `qwen-plus` / `qwen-max` 三档 **150 次**对照（含 Dev vs OOD Holdout、`Pass@k` vs `Pass^k`、轨迹效率与千次有效交付成本），并配套 YAML Veto Rubric、**30 条**匿名盲标核验（一致率 **`96.7%`**、Cohen's $\kappa$ = **`0.870`**）与 AST 提示词快照回归
- **多用户账号隔离与安全防护**：支持邮箱密码及 6 位 SMTP 验证码登录注册、邀请码/管理员开通真实生成权限、按账号隔离旅程与导出、接口分层限流与 SSE 并发上限控制

## 🛠️ 技术栈

### 前端与可视化工作台

- **核心框架**：Vue 3 + TypeScript + Pinia + Vue Router（Node.js 24 LTS / Vite）
- **交互图谱与契约**：Vue Flow 协作图谱、OpenAPI 自动生成前端 TypeScript 类型（`scripts/export_schema.py` + `npm run api:types`）
- **端到端验证**：Playwright（桌面与移动端交互、纯读取回放、导出与刷新恢复）

### 后端与多智能体编排

- **Web 与并发运行层**：FastAPI + Uvicorn + Pydantic v2 + SQLite WAL（`user_version=5`），Python 3.12（`backend/requirements.lock`）
- **状态图与工具层**：LangGraph `StateGraph`、受控 Function Calling 循环、标准 JSON-RPC 2.0 stdio MCP Server（`app.mcp_server`）
- **外部信息源**：任意 OpenAI 兼容模型接口（默认实测阿里云百炼 `qwen-plus`）、博查实时搜索（失败/未配置自动降级 DuckDuckGo HTML → 中文 Wikivoyage）、Open-Meteo 实时天气

### 可观测、评测与工程质量

- **可观测**：Langfuse v4（OpenTelemetry 原生接入，默认关闭、按环境变量热启）
- **评测体系**：冻结证据批量基准脚本（JSONL 断点续跑 + 预算硬熔断）、YAML Veto Rubric、匿名盲标审计、AST 提示词快照与基线回归
- **自动化测试**：后端 `pytest` **375 项** + 离线模拟评测 `unittest` **5 项** + 前端构建与 Playwright E2E

## 🏗️ 系统架构与执行约束

核心后端沿单一主干分层装配，所有在线调用均受任务级硬边界约束：

```text
Vue 3 / Vue Flow (SSE) ──▶ FastAPI Routes (Auth / RateLimit / Idempotency)
                                  │
                                  ▼
                           TaskService (单任务执行 · 队列上限 10)
                                  │
                                  ▼
                    LangGraph StateGraph (并行节点上限 2)
            ┌─────────────────────┼─────────────────────┐
            ▼                     ▼                     ▼
      context.py            tools.py / mcp         verifier.py
     (按职责投影压缩)      (FC / 博查 / 天气)     (10 规则 + L1/L2)
            └─────────────────────┼─────────────────────┘
                                  ▼
              SQLite WAL v5 (检查点 / 事件 / 任务记忆) + Langfuse v4
```

- **执行硬上限**：任务总时限 `10 分钟`、单次模型调用 `180 秒`、单次工具调用 `15 秒`、单任务最多 `20 次` 模型调用 / `12 次` 搜索；临时网络错误自动重试一次并计入同一任务额度
- **真实计量原则**：Token 仅记录接口实际返回值，不以字符估算伪造；调用失败导致未知用量时保留“未提供”并触发评测安全熔断
- **状态与恢复语义**：浏览器断开不中断后台任务；重试创建关联新任务，断点续跑（`/resume`）与任务更正（`/correct`）保持原任务 ID 原位演进

## 📊 五项可复现硬证据（实测成绩单）

<div align="center">
  <img src="./docs/images/evaluation-summary.svg" alt="行迹真实模型实测与评估对照图" width="760">
</div>

所有对照脚本、Rubric 定义与原始评测结论均沉淀在 [docs/](./docs/) 与 [evaluations/](./evaluations/)：

| 硬证据 | 核心实测结果 | 完整报告 / 规范 |
| :--- | :--- | :--- |
| **1. 三档模型 150 次冻结证据选型与成本** | 10 场景（6 Dev + 4 OOD）× 5 轮 × 3 模型：`qwen-plus` Pass@1 **`96.0%`** / Pass³ **`88.0%`** / OOD **`95.0%`**（落差 `-1.7%`）/ 千次有效交付 **`¥19.42`**；`qwen-flash` 因多轮调用（8.02 次）与输入膨胀 3.8 倍，千次有效仍需 **`¥17.52`** 且高效轨迹率仅 **`2.0%`**；`qwen-max` 千次有效 **`¥78.57`**（4.05x）却因来源幻觉仅 `70.0%` | [model-selection-report.md](./docs/model-selection-report.md) |
| **2. 结构化 Verifier、L1/L2 自修与盲标** | 10 项硬规则 + L1 0ms 本地算术重算 + L2 按天 `PlanPatch`：离线独立裁判通过率 **`33.3% → 100.0%`**；真实苏州题 L1 自修降耗时 **`27.7%`**、省 Token **`24.0%`**；30 条完整行程匿名盲标原始一致率 **`96.7% (29/30)`**、Cohen's $\kappa$ = **`0.870`** | [verifier-evaluation-report.md](./docs/verifier-evaluation-report.md) · [rubric.yaml](./evaluations/rubric.yaml) |
| **3. 上下文投影与压缩消融** | 控制同一批 20 条真实外部搜索资料与天气缓存，开启 `context.py` 后节点上下文字符数 **`-50.7%`**，真实 `qwen-plus` 输入 Token **`-28.5%`**（省 6,126 tokens）、总 Token **`-22.3%`**，硬约束 100% 保真 | [live-evaluation-report.md](./docs/live-evaluation-report.md) · [context-selection.md](./docs/context-selection.md) |
| **4. 检查点断点续跑与 DAG 局部更正** | 预算节点后模拟进程重启，自动跳过 4 个上游节点且外部调用 **`0 重复`**，续跑省 **`60.0%`** 模型调用 / **`33.7%`** 总 Token；连续自然语言更正仅重算受影响节点，单次省 **`75.0%`** 模型调用 / **`51.1%`** 耗时 | [live-evaluation-report.md](./docs/live-evaluation-report.md) · [task-memory.md](./docs/task-memory.md) |
| **5. 工具调用 / MCP 与本地模拟对照实验** | 真实主线任务有效率从 `2/3` 升至 **`3/3`**、实源从 `0` 增至 **`30 条`**；配套 `/travel/lab` 本地确定性模拟实验（9 场景 × 3 种子 × 2 策略，覆盖闭馆、预算冲突与工具超时） | [mcp-tools.md](./docs/mcp-tools.md) · [evaluation_design.md](./specs/evaluation_design.md) |

## 📁 项目结构

```text
xingji-travel-planner/
├── backend/
│   ├── app/
│   │   ├── main.py                         # FastAPI 路由装配、生命周期与中间件
│   │   ├── service.py                      # TaskService 队列调度、幂等控制、续跑与更正
│   │   ├── workflow.py                     # LangGraph StateGraph 编排与分级自修闭环
│   │   ├── verifier.py                     # 10 项结构化硬规则 Verifier、L1 重算与 L2 PlanPatch
│   │   ├── context.py                      # 按节点职责的上下文投影、证据筛选与压缩
│   │   ├── memory.py                       # 结构化任务记忆提取与 DAG 依赖失效计算
│   │   ├── tools.py                        # 受控 Function Calling 工具层、超时/配额与天气缓存
│   │   ├── mcp_server.py / mcp_client.py   # 标准 JSON-RPC 2.0 stdio MCP 服务端与客户端
│   │   ├── providers.py                    # OpenAI 兼容模型、博查/双源检索与 Open-Meteo 适配
│   │   ├── storage.py                      # SQLite WAL v5 持久化（任务、事件、检查点、记忆、账号）
│   │   ├── observability.py                # Langfuse v4 原生 OTel 追踪、脱敏与自动质检评分
│   │   └── auth.py / mailer.py / ratelimit.py  # 邮箱验证码鉴权、SMTP 发信与分层限流
│   ├── tests/                              # 375 项自动化测试（工作流、Verifier、MCP、记忆、评测）
│   └── requirements.lock                   # 锁定依赖清单
├── frontend/
│   ├── src/                                # Vue 3 + Vue Flow 协作图工作台、回放与账号管理
│   └── tests/                              # Playwright 桌面/移动端端到端回归测试
├── evaluations/
│   ├── rubric.yaml                         # 人机共用 10 项 Veto Rubric + 100 分轨迹评分细则
│   ├── engine.py / fixtures.json           # 本地 9×3×2 单/多 Agent 确定性模拟对照引擎
│   └── live_cases.json                     # 真实模型基线测试场景集
├── scripts/
│   ├── run_model_benchmark.py              # 冻结证据多模型选型、OOD 造题、盲标审计与基线回归
│   ├── eval_metrics.py                     # Pass@k / Pass^k、轨迹指标、Rubric、κ 与 AST 提示词快照
│   ├── run_langfuse_comparison.py          # V1 vs V2 分级自修与 Langfuse 配对对照脚本
│   ├── run_full_comparison.py              # 上下文压缩、断点续跑与连续更正四组实测脚本
│   ├── export_schema.py                    # 导出后端 OpenAPI 契约供前端生成类型
│   └── Start-Local.ps1 / Start-Evaluation.ps1  # Windows 本地一键启停与模拟实验脚本
├── docs/
│   ├── images/                             # README 架构封面图与实测对比矢量图
│   ├── model-selection-report.md           # 150 次三档模型选型、成本分析与 30 条盲标审计报告
│   ├── verifier-evaluation-report.md       # 结构化 Verifier 与 L1/L2 分级自修评测报告
│   ├── live-evaluation-report.md           # 上下文压缩、断点续跑与连续更正实测报告
│   ├── context-selection.md / task-memory.md / mcp-tools.md  # 核心模块设计文档
│   └── operations.md                       # 生产部署、SMTP 验证码、限流、Langfuse 与备份运维指南
├── docker-compose.yml                      # 前后端容器编排（默认绑定 127.0.0.1:18130）
└── .env.example                            # 环境变量模板（模型、检索、账号、SMTP、Langfuse）
```

## 🔌 核心接口一览

本地启动后端后可访问内置 OpenAPI 文档：`http://127.0.0.1:8130/api/docs`（生产网关部署时统一挂载 `/travel` 前缀）。创建和重试接口要求携带 `Idempotency-Key`（同标识同请求复用任务，冲突返回 `409`，队列满返回 `429`）：

| 接口 | 方法 | 说明 |
| :--- | :---: | :--- |
| `/api/health` · `/api/v1/readiness` | `GET` | 服务健康检查与就绪探活 |
| `/api/v1/auth/register` · `/login` · `/login-code` | `POST` | 邮箱密码注册/登录、6 位邮箱验证码无密登录（配套 `/send-code`） |
| `/api/v1/auth/activate-live` · `/api/v1/admin/users` | `POST / GET / PATCH` | 邀请码激活真实生成权限、管理员查看任务计数与启停账号 |
| `/api/v1/requirements/parse` | `POST` | 将自然语言旅行诉求解析为结构化请求 |
| `/api/v1/tasks` | `POST / GET` | 创建规划任务（`202 Accepted`）/ 分页查询当前账号历史任务 |
| `/api/v1/tasks/{task_id}` · `/nodes/{node_id}` | `GET` | 查询任务详情、最终行程与单节点输入摘要/工具调用/公开产出 |
| `/api/v1/tasks/{task_id}/events` · `/stream` | `GET` | 分页拉取持久化递增事件 / SSE 实时事件流续接 |
| `/api/v1/tasks/{task_id}/resume` · `/retry` | `POST` | 从最后检查点断点续跑（原 ID）/ 基于原请求创建关联重试任务 |
| `/api/v1/tasks/{task_id}/memory` · `/correct` | `GET / POST` | 查看结构化任务记忆 / 提交连续更正触发 DAG 精准局部重算 |
| `/api/v1/tasks/{task_id}/export` | `GET` | 导出当前账号的行程结果（受频控保护） |

## 🔧 快速开始与复现指南

### 环境要求

- Python `3.12`、Node.js `24 LTS`
- 演示模式与离线测试 **无需任何 API Key**；真实生成需配置 OpenAI 兼容接口（可选 `BOCHA_API_KEY`、SMTP 与 Langfuse）

### 1. 安装依赖并启动本地工作台

复制 `.env.example` 为 `.env` 后执行：

```powershell
py -3.12 -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r backend\requirements.lock
.\.venv\Scripts\python.exe scripts\export_schema.py
cd frontend
npm ci
npm run api:types
cd ..
.\scripts\Start-Local.ps1 -SkipInstall
```

启动后访问 `http://127.0.0.1:5173/travel/`（停止执行 `scripts/Stop-Local.ps1`）。独立启动后端：`.\.venv\Scripts\python.exe -m uvicorn app.main:app --app-dir backend --host 127.0.0.1 --port 8130`；前端在 `frontend` 执行 `npm run dev`。

- **匿名浏览与登录**：访客可直接浏览工作台与填写表单，首次创建旅程或解析自然语言时弹出邮箱登录/注册（密码至少 8 位；配置 SMTP 后注册需校验 6 位邮件验证码，详见 [operations.md](./docs/operations.md#邮箱验证码)）。
- **演示与真实生成**：新账号默认使用零费用演示体验；如需真实生成，在 `.env` 配置 `OPENAI_BASE_URL`、`OPENAI_MODEL`、`OPENAI_API_KEY`（可选 `BOCHA_API_KEY`）并通过邀请码或管理员开通权限。普通账号默认每日最多新建 20 个真实任务（UTC）。

### 2. 运行全量自动化测试（375 + 5 项）

```powershell
# 后端 375 项测试（工作流、Verifier、MCP、检查点、记忆、鉴权与评测引擎）
cd backend
..\.venv\Scripts\python.exe -m pytest -q

# 本地单/多 Agent 模拟评测回归（5 项）
cd ..
.\.venv\Scripts\python.exe -m unittest discover -s evaluations -v

# 前端生产构建与 Playwright E2E（需先启动本地前后端，建议使用独立测试数据库）
cd frontend
npm run build
npm run test:e2e
```

### 3. 复现零费用离线评估、MCP 服务与对照实验

```powershell
# 1. 启动本地单/多 Agent 确定性模拟对照实验（仅前端，访问 http://127.0.0.1:5173/travel/lab）
.\scripts\Start-Evaluation.ps1
# 重新生成报告数据：.\.venv\Scripts\python.exe evaluations\engine.py

# 2. 运行 0 元离线多模型评测与参数化 OOD 造题回归（含 Rubric 与提示词快照）
$env:PYTHONPATH = "backend"
.\.venv\Scripts\python.exe scripts\run_model_benchmark.py --mode offline --parametric 12 --seed 42

# 3. 验证标准 JSON-RPC 2.0 stdio MCP 服务
.\.venv\Scripts\python.exe scripts\mcp_client_demo.py
```

真实模型对照（需显式加 `--confirm-paid` 与 `--budget-cap` 硬预算上限）详见 [model-selection-report.md](./docs/model-selection-report.md)。

### 4. 容器部署与生产运维

`docker-compose.yml` 默认仅将前端绑定在 `127.0.0.1:18130`，后端运行在容器内网，由外层 HTTPS 网关代理 `/travel/`。生产环境需在部署目录 `.env` 配置模型密钥、`ALLOWED_ORIGINS=https://your-domain.example` 与 `COOKIE_SECURE=true`，改完后执行 `docker compose up -d --force-recreate backend`。备份 WAL 数据库请使用 SQLite backup API，切勿直接复制正在写入的 `.sqlite3` 文件。完整上线、账号迁移、限流与 Langfuse 配置见 [docs/operations.md](./docs/operations.md)。

## 🙏 致谢

感谢以下优秀开源项目为本工作台提供基础能力支撑：

- [FastAPI](https://fastapi.tiangolo.com/) · [LangGraph](https://github.com/langchain-ai/langgraph) · [Pydantic](https://docs.pydantic.dev/) · [Langfuse](https://langfuse.com/)
- [Vue 3](https://vuejs.org/) · [Vue Flow](https://vueflow.dev/) · [Open-Meteo](https://open-meteo.com/) · [Playwright](https://playwright.dev/)

---

<div align="center">
  <p>让每一步 Agent 决策可追溯、可验证、可量化</p>
  <p>© 2026 <a href="https://github.com/he2542">he2542</a> · Xingji Travel Planner</p>
</div>
