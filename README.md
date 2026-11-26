# 行迹 · 可观察的 Agent 旅行工作台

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

## 演示与真实生成

演示使用固定样例，不调用模型和在线工具，行程与费用为示意。所有节点状态来自实际执行事件，回放只读取历史事件。演示调用数为零，token 显示“未提供”。

真实生成在项目 `.env` 配置 `OPENAI_BASE_URL`（OpenAI 兼容接口，通常以 `/v1` 结尾）、`OPENAI_MODEL` 和 `OPENAI_API_KEY`，重启后选择“真实生成”。密钥保留在本地/服务器环境；模型需支持足够长的 JSON 输出。CNY 是当前支持的预算币种，预算和活动费用都按全体人员口径计算，费用属于估算而非可预订报价。搜索采用 DuckDuckGo 网页搜索，天气采用 Open-Meteo；搜索限流、地名匹配或预报范围不足时会保留缺项。

当前交付按用户选择先上线演示模式，真实外部模型生成尚未验收。后端自动测试中的模型调用使用 HTTP 测试替身；该结果单独记录。

## 架构

- 前端：Vue 3、TypeScript、Vue Flow、Pinia、Vue Router，类型由 OpenAPI 生成。
- 后端：FastAPI → TaskService → LangGraph Workflow → 模型/搜索/天气适配器。
- 数据：SQLite WAL，保存请求、任务状态、节点产出、来源和递增事件。任务状态与事件事务提交。一次一个任务，最多十个排队；专业节点并行上限二。
- 图：需求整理 → 顾问/天气 → 预算 → 行程 → 校验 → 必要时修订一次。
- 任务总时限十分钟，单次模型调用六十秒，最多二十次模型调用/十二次搜索，临时模型网络错误重试一次，重试计入同一任务额度。token 仅记录接口实际返回值，调用失败造成未知用量时保留未提供。
- 回放是事件的客户端重建，不重跑模型。浏览器断开不停止任务；服务重启将中断任务标为失败，排队任务继续执行。重试创建关联的新任务，可能产生新的模型费用。

API 位于 `/api/v1`。创建和重试需 `Idempotency-Key`；相同标识与请求复用任务，冲突返回 409；队列满返回 429。提供任务分页、事件分页、SSE 续接、节点详情、解析与导出。接口文档本地位于 http://127.0.0.1:8130/api/docs 。服务器路径统一加 `/travel`。

## 测试

```powershell
cd backend
..\.venv\Scripts\python.exe -m pytest -q
cd ..\frontend
npm run build
npm run test:e2e
```

浏览器测试使用系统 Chrome；其他系统在 `playwright.config.ts` 调整 executablePath。前后端需先运行。测试验证桌面/手机交互、纯读取回放、下载与刷新恢复；图与费用校验测试不评价实际旅行推荐的优劣。

## 服务器

Compose 默认将前端端口绑定 `127.0.0.1:18130`；后端只在容器网络提供服务。外部使用 `https://your-domain.example/travel/`，OpenResty 为全部页面/API/下载提供 Basic 密码保护。单用户共享工作区，所有登录者共享同一任务历史。不要直接将内部端口或 API 发布到公网。

服务器在 `/opt/travel-planner/.env` 单独配置模型，执行 `sudo docker compose up -d --force-recreate backend` 后生效。可从本地经 SSH 操作，不把密钥粘贴到聊天、提交记录或公开页面。持久化卷包含旅行请求及结果；备份数据库使用 SQLite backup API，勿直接复制正在写入的 WAL 数据库。

部署/恢复细节见 `docs/operations.md`。
