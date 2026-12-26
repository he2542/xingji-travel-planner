# 行迹（Xingji）结构化 Verifier、分级自修复与 Langfuse 对照评测报告

- **评测日期**：2026-12-26
- **实测模型**：DashScope `qwen-plus`（`mode="live"`）
- **外部工具与观测**：博查 Web Search（含回退链路）、Open-Meteo 天气、Langfuse v4 全链路观测与自动打分
- **复现命令**：
  - 离线 0 元配对验证：`.venv/Scripts/python.exe scripts/run_langfuse_comparison.py --mode offline --run-id offline-ab-v1-v2 --langfuse`
  - 真实模型配对验证：`.venv/Scripts/python.exe scripts/run_langfuse_comparison.py --mode live --cases 6 --run-id live-ab-v1-v2 --langfuse --confirm-paid`

---

## 一、评测设计

为避免“弱校验器自评虚高”，所有对照均采用**统一独立裁判**（对 V1 与 V2 最终交付行程统一运行完整 10 项结构化规则校验），并在在线配对模式中复用同一批外部检索与天气证据快照：

- **V1 基线**（`enable_v2_verifier=False`）：仅运行 6 项基础规则，校验失败统一触发整份多日行程的 LLM 全量修订。
- **V2 分级自修**（`enable_v2_verifier=True`）：
  - **结构化 Verifier（10 项规则）**：在 6 项基础规则上补齐空引用拦截（`EMPTY_SOURCES`）、任务记忆硬约束（`MEMORY_CONSTRAINT_VIOLATION`）、景点去重（`DUPLICATE_POI`）与来源票价冲突（`SOURCE_PRICE_CONFLICT`）；
  - **L1 确定性 0ms 自动修复**：每日小计、总价加总错误与重复 `source_ids` 由确定性代码 0ms 重算修正，无需调用模型（且若重算后真实超预算，立即暴露 `BUDGET_EXCEEDED`）；
  - **L2 按天受限补丁（`PlanPatch`）与变差回滚**：仅发送冲突日期完整行程与保留日期轻量摘要，模型只修订目标日期；若修复后结构化错误数上升，自动回滚。

---

## 二、离线确定性陷阱配对对照（6 题 × V1/V2，Langfuse Tag：`exp:offline-ab-v1-v2`）

构造同一套包含 6 类典型缺陷（+90 元总额算错、+60 元每日小计错与重复引用、第二天禁户外排宽窄巷子、重复景点、来源门票 110 元标免费 0 元、规避爬山排爬山）的初稿进行配对回放：

| 指标 | V1 基线 | V2 分级自修 | 说明 |
|---|---:|---:|---|
| 用例数 | 6 | 6 | 覆盖 6 类代表性旅行规划场景 |
| 自检通过率 | 100.0% | 100.0% | V1 自身校验规则偏弱 |
| **独立裁判通过率** | **33.3%（2/6）** | **100.0%（6/6）** | V1 漏放 4 类现实约束违规，V2 全部拦截并修复 |
| L1 确定性 0ms 自修 | 0 次 | **2 次** | 杭州 +90 元、重庆 +60 元直接 0ms 修好，各省 1 次 LLM 调用 |
| L2 按天局部补丁 | 0 次 | **4 次** | 4 处单日语义违规全部按天定向替换，未出错日期零改动 |

---

## 三、真实 `qwen-plus` 配对对照与排障闭环（Langfuse Tag：`exp:live-ab-v1-v2`）

### 1. 首轮 6 题真实配对结果（12 次完整会话，共用外部检索/天气快照）

| 场景 | 变体 | 状态 | 独立裁判 | 模型调用 | 确定性自修 / 局部补丁 | Input / Output Tokens | 耗时 | 关键观察 |
|---|---|---|---:|---:|---|---:|---:|---|
| `chengdu-3d-indoor` | V1 | completed | **未通过** | 4 | 否 / 否 | 9,792 / 2,771 | 69.5s | V1 漏放 `MEMORY_CONSTRAINT_VIOLATION` |
| `chengdu-3d-indoor` | V2 | failed | 未通过 | 5 | 否 / 是 | 12,378 / 4,928 | 113.6s | 触发 `PlanPatch` 暴露非目标日期拒收缺陷 |
| `hangzhou-2d-standard` | V1 | completed | 通过 | 4 | 否 / 否 | 13,006 / 3,140 | 80.9s | 一次通过 |
| `hangzhou-2d-standard` | V2 | completed | 通过 | 4 | 否 / 否 | 12,982 / 3,133 | 74.4s | 一次通过 |
| `beijing-3d-tight` | V1 | completed | 通过 | 5 | 否 / 否 | 13,815 / 6,481 | 151.3s | 触发全量修订 53.0s 后通过 |
| `beijing-3d-tight` | V2 | failed | 未通过 | 5 | 否 / 否 | 15,830 / 5,998 | 138.8s | 模型返回非约定 JSON 结构失败 |
| `xian-3d-history` | V1 | completed | 通过 | 4 | 否 / 否 | 10,762 / 3,523 | 84.3s | 一次通过 |
| `xian-3d-history` | V2 | completed | 通过 | 4 | 否 / 否 | 10,674 / 3,525 | 82.6s | 一次通过 |
| `suzhou-2d-avoid-climb` | V1 | **failed** | **未通过** | 5 | 否 / 否 | 10,808 / 4,103 | 98.7s | 算术差 10 元花 32.6s 重写仍失败 |
| `suzhou-2d-avoid-climb` | V2 | **completed** | **通过** | **4** | **是（0ms）** / 否 | **8,299 / 3,051** | **71.3s** | L1 0ms 自修跳过修订，耗时 -27.7%，Token -24.0% |
| `chongqing-3d-group` | V1 | completed | 通过 | 4 | 否 / 否 | 10,239 / 3,715 | 89.5s | 一次通过 |
| `chongqing-3d-group` | V2 | failed | 未通过 | 6 | 否 / 是 | 15,866 / 6,496 | 148.5s | 同成都题，暴露非目标日期拒收缺陷 |

### 2. 基于真实观测定位的工程缺陷与修复复验（Langfuse Tag：`exp:live-ab-v1-v2-fix`）

- **问题根因**：在首轮真实实验中，成都与重庆两题的 V2 均进入 L2 `PlanPatch` 局部修复，但 `qwen-plus` 习惯性在补丁中把未出错的第 1 天 `2026-12-28` 一并回吐，原 `apply_plan_patch()` 遇到非目标日期直接抛错，导致两题失败（拉低首轮 V2 通过率至 3/6，低于 V1 独立裁判 4/6）。
- **修复方案**：更新 `backend/app/verifier.py` 中 `apply_plan_patch()` 的合并策略——继续严格拒绝原行程不存在的日期、重复目标日期和空目标补丁，但对模型多吐的非目标原日期在程序层静默忽略，仅应用 `allowed_dates` 中的目标补丁，既保证未出错日期逐字段零改动，又兼容模型的概率性冗余输出。
- **验证结果**：
  - 新增确定性回归单测覆盖“模型多吐被篡改的非目标原日期时原日期逐字段零改动”，后端全量 **328/328** 测试通过；
  - 对受影响的成都、重庆两题进行真实模型复验，两题全部通过独立裁判（`chengdu-3d-indoor` 73.5s / 9,951 input tokens，`chongqing-3d-group` 91.3s / 10,490 input tokens，均 4 次模型调用无错误）。

---

## 四、核心结论

1. **L1 确定性自修在真实模型中直接消除“算术错拖垮任务”**：苏州题上 V1 耗时 32.6s 调模型修订仍因 10 元算术差失败，V2 0ms 修正一次交付，端到端耗时降低 **27.7%**、总 Token 降低 **24.0%**。
2. **独立裁判暴露弱校验盲区**：成都题 V1 表面交付成功，实则违反“第二天室内体验”硬约束；离线配对中 V1 独立裁判通过率仅 33.3%，V2 达 100.0%。
3. **在线观测驱动工程闭环**：通过 Langfuse 全链路追踪与真实对照直接暴露了 `PlanPatch` 对模型多吐日期过度拒收的真实问题并完成最小修复与复验。
