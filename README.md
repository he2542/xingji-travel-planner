# 行迹 · 可观察的 Agent 旅行工作台

## 本地单 / 多 Agent 对照实验

执行 `scripts/Start-Evaluation.ps1`，打开 http://127.0.0.1:5173/travel/lab 。仅启动本地前端，不启动后端、不读取模型配置；停止执行 `scripts/Stop-Evaluation.ps1`。前端依赖与 Python 环境需先按下文安装。

9 个合成旅行任务 × 3 个配对种子 × 2 种确定性策略；包含闭馆、预算冲突与暂时/持续工具超时。共享工具、规划函数、额度与评分器。耗时使用模拟时钟，另列引擎墙钟；页面可查看每步输入、输出、修订和状态。回放不重新运行工具，开发模式且 loopback 地址才提供入口，生产构建不注册该页面。

重新生成：`.venv/Scripts/python.exe evaluations/engine.py`。评分器与离线回归：`.venv/Scripts/python.exe -m unittest discover -s evaluations -v`。方法与范围见 `specs/evaluation_design.md`。报告数据为 `frontend/src/evaluation/report.json`，包含 fixture 指纹与完整事件；本文中的模拟评测与原有真实规划工作流分别实现。

行迹把旅行规划组织为一张可交互的协作图。查看节点的输入摘要、工具调用和公开产出，沿事件时间轴回看执行过程，再从每日行程追溯到编排节点与资料来源。

## 本地运行

需要 Python 3.12、Node.js 24 LTS。项目根目录创建 `.venv`，安装 `backend/requirements.lock`，在 `frontend` 执行 `npm ci`。复制 `.env.example` 为 `.env`。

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

访问 http://127.0.0.1:5173/travel/ 。停止服务执行 `scripts/Stop-Local.ps1`。独立启动后端：`.venv/Scripts/python.exe -m uvicorn app.main:app --app-dir backend --host 127.0.0.1 --port 8130`；前端在 `frontend` 执行 `npm run dev`。

## 账号与旅程档案

匿名访客可以浏览工作台、填写表单。首次创建旅程或整理自然语言需求时，用邮箱登录或注册（密码至少 8 位）。成功后自动继续，取消登录保留表单。旅程档案、回放、导出和更正按账号隔离。退出后侧栏清空，已保存的旅程可在下次登录时查看。

未配置 SMTP 时，默认使用邮箱和密码注册、登录，无需验证码。[配置邮件服务](docs/operations.md#邮箱验证码)后，注册还需填写邮件中的 6 位验证码。已有账号可在「密码登录」和「验证码登录」之间切换，选择验证码登录时无需输入密码。

新账号默认使用演示体验。真实生成还需配置模型，并在注册时填写邀请码、登录后选择「邀请码激活」，或由管理员在「用户管理」中开通。管理员可查看任务计数、启用或禁用账号。服务限制登录、读写、导出频率及事件流并发，普通账号默认每天最多新建 20 个真实任务（UTC）。收到 429 时按提示稍后重试或等待每日额度重置。初始化与网关配置见[运维说明](docs/operations.md#账号初始化权限与限流配置)。

## 演示与真实生成

演示使用固定样例，不调用模型和在线工具，行程与费用为示意。所有节点状态来自实际执行事件，回放只读取历史事件。演示调用数为零，token 显示“未提供”。

真实生成在项目 `.env` 配置 `OPENAI_BASE_URL`（OpenAI 兼容接口，通常以 `/v1` 结尾）、`OPENAI_MODEL` 和 `OPENAI_API_KEY`，重启后选择“真实生成”。密钥保留在本地/服务器环境；模型需支持足够长的 JSON 输出。CNY 是当前支持的预算币种，预算和活动费用都按全体人员口径计算，费用属于估算而非可预订报价。

可选配置 `BOCHA_API_KEY`。配置后优先使用博查搜索获取中文实时旅行资料。留空、博查请求失败或无结果时，自动依次使用 DuckDuckGo HTML 和中文 Wikivoyage 免费检索。天气采用 Open-Meteo。工具超时或资料不足时会保留缺项。

已完成 `qwen-plus` 四组真实模型前后效果对比验收（3/3 有效行程、30 条真实外部检索来源、上下文压缩消融输入 Token -28.5%、断点续跑外部调用零重复、连续更正局部重算），完整数据见 `docs/live-evaluation-report.md`；结构化 Verifier、本地确定性重算、按天局部补丁与 Langfuse 配对对照实测见 `docs/verifier-evaluation-report.md`；冻结证据下 `qwen-flash` / `qwen-plus` / `qwen-max` 三档 150 次真实模型选型与成本分析见 `docs/model-selection-report.md`。

## 架构

- 前端：Vue 3、TypeScript、Vue Flow、Pinia、Vue Router，类型由 OpenAPI 生成。
- 后端：FastAPI → TaskService → LangGraph Workflow → 模型/搜索/天气与统一工具执行层（`tools.py`、`context.py`、`memory.py`、`mcp_server.py`）。
- 数据：SQLite WAL（`user_version=4`），保存请求、任务状态、节点产出、来源、递增事件、持久化检查点（`checkpoints`）与结构化任务记忆（`task_memories`）。一次一个任务，最多十个排队；专业节点并行上限二。
- 图：需求整理 → 顾问/天气 → 预算 → 行程 → 校验 → 必要时按精确差额修订一次。
- 模型驱动工具与 MCP：`advisor`/`budget` 通过 Function Calling 受控循环按需调用 `search_travel_info`、`get_weather_forecast`、`check_budget_allocation`，带参数校验、超时与配额拦截及并发天气缓存；同一套工具契约同时通过标准 JSON-RPC 2.0 stdio MCP 服务（`python -m app.mcp_server`）暴露给独立客户端，详见 `docs/mcp-tools.md`。
- 检查点恢复与结构化任务记忆：节点完成与工具缓存原子落盘，服务重启后自动从断点续跑且外部动作零重复，并支持 `POST /api/v1/tasks/{task_id}/resume`；终态任务支持连续自然语言/结构化更正（`POST /correct`、`GET /memory`），按 DAG 依赖仅失效受影响节点原位重算，详见 `docs/task-memory.md`。
- 上下文选择与压缩：各节点按职责投影必要状态、相关证据与硬约束，减少输入并完整保留日期、人数、预算与用户更正，详见 `docs/context-selection.md`。
- 全链路可观测（Langfuse）：按任务追踪工作流节点、模型和工具调用，自动记录行程有效性、修订触发情况、警告数与上下文节省比例，配置详见 `docs/operations.md`。
- 任务总时限十分钟，单次模型调用一百八十秒，单次工具调用十五秒，最多二十次模型调用/十二次搜索，临时模型网络错误重试一次，重试计入同一任务额度。token 仅记录接口实际返回值，调用失败造成未知用量时保留未提供。
- 回放是事件的客户端重建，不重跑模型。浏览器断开不停止任务；重试创建关联的新任务，断点续跑与任务更正保持原任务 ID。

API 位于 `/api/v1`。创建和重试需 `Idempotency-Key`；相同标识与请求复用任务，冲突返回 409；队列满返回 429。提供任务分页、事件分页、SSE 续接、节点详情、断点续跑、任务记忆与更正、需求解析与导出。接口文档本地位于 http://127.0.0.1:8130/api/docs 。服务器路径统一加 `/travel`。

## 测试

```powershell
cd backend
..\.venv\Scripts\python.exe -m pytest -q
cd ..\frontend
npm run build
npm run test:e2e
```

浏览器测试使用系统 Chrome；其他系统在 `playwright.config.ts` 调整 executablePath。先启动本地前后端。浏览器测试会注册临时账号并创建演示任务，建议用独立测试数据库。测试验证桌面/手机交互、纯读取回放、下载与刷新恢复；图与费用校验测试不评价实际旅行推荐的优劣。

## 服务器

Compose 默认将前端端口绑定 `127.0.0.1:18130`，后端只在容器网络提供服务。生产环境通过 HTTPS 网关代理 `/travel/`，使用应用内登录。配置 `ALLOWED_ORIGINS=https://your-domain.example` 和 `COOKIE_SECURE=true`，按[切换步骤](docs/operations.md)核对历史任务归属后再撤下外层 Basic 认证。

服务器在部署目录的 `.env` 单独配置模型密钥与允许来源，执行 `docker compose up -d --force-recreate backend` 后生效。切勿把密钥写入仓库、提交记录或公开页面。持久化卷包含旅行请求及结果；备份数据库使用 SQLite backup API，勿直接复制正在写入的 WAL 数据库。

部署/恢复细节见 `docs/operations.md`。
