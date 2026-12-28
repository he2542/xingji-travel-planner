# 行迹（Xingji）评估驱动的模型选型、成本分析与评测体系报告

- **评测日期**：2026-12-28
- **固定 Harness**：V2 工作流（`enable_v2_verifier=True`，10 项结构化规则 + L1 本地确定性重算 + L2 按天 `PlanPatch` 局部补丁与回滚）
- **提示词版本指纹**：`prompt_sha256: 85f73b2c29a1`（AST 确定性提取 5 个 LLM 节点与公共系统后缀）；**Rubric 版本**：`evaluations/rubric.yaml` v1.0
- **实测模型**：阿里云百炼（中国内地北京地域，非思考模式）`qwen-flash`、`qwen-plus`、`qwen-max`
- **实验规模**：
  - **主对照矩阵**：**10 场景（6 Dev + 4 OOD Holdout）× 5 轮 × 3 模型 = 150 次真实任务**（每模型 50 次，Langfuse 标签 `exp:live-models-10x5`，总模型费 **¥4.38**）
  - **盲标核验队列**：**10 场景 × 1 轮 × 3 模型 = 30 次真实任务**（保存完整逐活动明细，用于匿名盲标与提示词基线回归验证，总模型费 **¥0.83**）
- **证据公平性**：全部 180 次任务 100% 离线回放**同一份冻结的真实博查搜索与 Open-Meteo 天气快照**，消除外网波动与首轮检索耗时偏差
- **复现命令**：
  - 离线 0 元回归（含参数化 OOD 造题）：`.venv/Scripts/python.exe scripts/run_model_benchmark.py --mode offline --parametric 12 --seed 42`
  - 冻结真实证据：`.venv/Scripts/python.exe scripts/run_model_benchmark.py --mode live --cases 10 --freeze-only --confirm-paid --evidence outputs/model-benchmark/live-evidence-10.json`
  - 150 次真实对照：`.venv/Scripts/python.exe scripts/run_model_benchmark.py --mode live --models qwen-flash,qwen-plus,qwen-max --cases 10 --repeats 5 --concurrency 4 --run-id live-models-10x5 --budget-cap 12.0 --langfuse --confirm-paid --evidence outputs/model-benchmark/live-evidence-10.json`
  - 匿名盲标导出与一致率计算：通过 `--save-plans --export-audit <audit.json>` 导出匿名样本，标注 `human_label` 后执行 `--evaluate-audit <annotated.json> --audit-key <audit.json.key.json>`

---

## 一、核心指标总览：能力上限（Pass@k）vs 上线稳定性（Pass^k）与成本（每模型 50 次）

| 模型 | Pass@1 | Pass@3（至少过 1 次） | Pass@5 | **Pass³（连续 3 次全过）** | **Pass⁵（5 次全过）** | 高效轨迹率 | Rubric 均分 | P50 耗时 | P95 耗时 | 平均调用 | 千次任务花费 | **千次成功交付花费** |
|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|
| `qwen-flash` | 80.0% | 95.0% | 100.0% | **62.0%** | **50.0%** | **2.0%** | 59.24 | **44.23s** | **63.47s** | 8.02 次 | ¥14.01 | ¥17.52 |
| **`qwen-plus`** | **96.0%** | **100.0%** | **100.0%** | **88.0%** | **80.0%** | **54.0%** | **89.18** | 100.47s | 156.80s | **4.66 次** | ¥18.64 | **¥19.42** |
| `qwen-max` | 70.0% | 88.0% | 90.0% | **46.0%** | **30.0%** | 40.0% | 63.60 | 61.41s | 100.56s | 5.62 次 | ¥55.00 | ¥78.57 |

**统计口径与计价说明：**
- 当前 LLM 调用为非流式结构化 JSON 输出（SSE 仅推送节点进度事件），不统计 TTFT，直接报告端到端耗时分位数（按 `(n−1)×p` 线性插值，不含前置证据采集耗时）。
- `Pass@k` 采用无偏估计 $1 - \binom{n_i - c_i}{k} / \binom{n_i}{k}$ 衡量探索能力上限；`Pass^k` 采用无偏估计 $\binom{c_i}{k} / \binom{n_i}{k}$ 衡量上线连续可靠性。
- 千次成功交付花费 = 实测模型总花费（含全部失败任务、多轮工具调用、Schema 纠错与修订）÷ 有效交付任务数 × 1000。
- 计价依据百炼北京地域公开非思考模式单价（元 / 百万 Token，仅计模型 Token，不含前置检索费）：`qwen-flash` 0.15 / 1.50，`qwen-plus` 0.80 / 2.00，`qwen-max` 2.40 / 9.60。本次实测中 `qwen-plus` 有 6 次、`qwen-max` 有 1 次发生单步瞬时网络重试，脚本保留已成功调用的观测 Token。

---

## 二、数据集划分：Dev 调优集 vs Holdout OOD 留出集（防数据泄漏）

10 个基准场景按是否参与过前期 Prompt / Verifier 迭代显式拆分（并配套 `generate_parametric_cases()` 支持按固定种子批量生成参数化离线 OOD 测试题）：
- **Dev 调优集（6 题 / 每模型 30 次）**：`chengdu-3d-indoor`、`hangzhou-2d-standard`、`beijing-3d-tight`、`xian-3d-history`、`suzhou-2d-avoid-climb`、`chongqing-3d-group`
- **OOD Holdout 留出集（4 题 / 每模型 20 次，开发阶段零调参）**：`nanjing-3d-indoor-rain`（双日雨天室内约束）、`shanghai-2d-tight-solo`（单人极紧预算）、`xiamen-4d-relaxed`（4 天长行程 + 天气降级 + 避开爬山）、`changsha-3d-family`（4 人亲子 + 避开酒吧与辣）

| 模型 | Dev 调优集（30 次） | OOD Holdout 留出集（20 次） | 泛化落差 |
|---|---:|---:|---:|
| `qwen-flash` | 83.3%（25/30） | 75.0%（15/20） | -8.3% |
| **`qwen-plus`** | **96.7%（29/30）** | **95.0%（19/20）** | **-1.7%（几乎零过拟合）** |
| `qwen-max` | 56.7%（17/30） | 90.0%（18/20） | 失败集中在特定题的来源 ID 幻觉 |

### 10 场景分项通过数（/ 5 次）

| 场景 | 分组 | 约束特点 | `qwen-flash` | `qwen-plus` | `qwen-max` |
|---|---|---|---:|---:|---:|
| `chengdu-3d-indoor` | dev | 3 天，第 2 天禁户外/室内硬约束 | 5/5 | 5/5 | **0/5** |
| `hangzhou-2d-standard` | dev | 2 天标准美食文化行程 | 5/5 | 4/5 | 5/5 |
| `beijing-3d-tight` | dev | 3 天紧预算（¥2200） | **1/5** | 5/5 | 4/5 |
| `xian-3d-history` | dev | 3 天历史博物馆（含门票核验） | 5/5 | 5/5 | **2/5** |
| `suzhou-2d-avoid-climb` | dev | 2 天，避开爬山约束 | 4/5 | 5/5 | **2/5** |
| `chongqing-3d-group` | dev | 3 天 3 人同行 | 5/5 | 5/5 | 4/5 |
| `nanjing-3d-indoor-rain` | holdout | 3 天，第 1 与第 3 天双日雨天室内约束 | **2/5** | 5/5 | 5/5 |
| `shanghai-2d-tight-solo` | holdout | 2 天 1 人极紧预算（¥1200） | 5/5 | 5/5 | 4/5 |
| `xiamen-4d-relaxed` | holdout | 4 天长行程 + 天气预报缺失降级 + 避开爬山 | 4/5 | 4/5 | 5/5 |
| `changsha-3d-family` | holdout | 3 天 4 人亲子 + 避开酒吧与辣 | 4/5 | 5/5 | 4/5 |

---

## 三、过程轨迹（Trajectory）vs 最终结果（Outcome）与节点拆解

### 1. 轨迹质量 vs 结果交付（50 次汇总）

| 模型 | 最终结果有效（Outcome） | 零修订直通 | 零修复直通（无修无 L1） | 高效轨迹（≤5 次调用无修订） | 有效但高冗余调用 ≥7 次（占有效） | Rubric 否决率 |
|---|---:|---:|---:|---:|---:|---:|
| `qwen-flash` | 80.0%（40/50） | 56.0% | 18.0% | **2.0%（1/50）** | **38/40（95.0%）** | 20.0% |
| **`qwen-plus`** | **96.0%（48/50）** | **54.0%** | **46.0%** | **54.0%（27/50）** | **2/48（4.2%）** | **4.0%** |
| `qwen-max` | 70.0%（35/50） | 42.0% | 30.0% | 40.0%（20/50） | 0/35（0.0%） | 30.0% |

### 2. 用量、自修触发与各节点平均耗时（秒）

| 指标 / 节点 | `qwen-flash` | `qwen-plus` | `qwen-max` | 观察 |
|---|---:|---:|---:|---|
| 总输入 / 输出 Token | **2.40M** / 227K | 632K / 213K | 644K / 125K | `flash` 输入膨胀至 `plus` 的 **3.80 倍** |
| L1 本地重算 / L2 补丁触发率 | **66.0%** / 40.0% | 22.0% / 38.0% | 30.0% / 32.0% | L1 兜底了 `flash` 三分之二的任务 |
| `advisor` 均耗时 | 11.59s | 17.49s | 14.34s | 三模型均 0 失败 |
| `budget` 均耗时 | 5.96s | 15.30s | 10.30s | 三模型均 0 失败 |
| `itinerary` 均耗时 | 20.82s | **54.52s** | 30.20s | **全链路最大延迟瓶颈** |
| `validate` 均耗时 | 0.03s | 0.02s | 0.02s | 本地确定性校验 |
| `repair` 均耗时（条件触发） | 15.60s | 41.01s | 18.71s | `flash` 出现 2 次结构崩溃 |

**主要失败与违规分布：**
- `qwen-flash`（10 次失败）：`TIME_OVERLAP`（7，北京紧预算占 4）、`SOURCE_PRICE_CONFLICT`（4）、`MEMORY_CONSTRAINT_VIOLATION`（2）、`repair` 结构崩溃（2）。
- `qwen-plus`（2 次失败）：`itinerary` 偶发网络超时（1，`xiamen-4d-relaxed`）、`SOURCE_PRICE_CONFLICT`（1，`hangzhou-2d-standard`）。
- `qwen-max`（15 次失败）：`UNKNOWN_SOURCE`（**11**，成都题 0/5）、`BUDGET_EXCEEDED`（2）、`itinerary` 结构崩溃（2）、`DUPLICATE_POI`（1）。

---

## 四、Rubric 否决细则与 30 条匿名盲标一致率审计（6.5）

1. **显式人机共用 Rubric（`evaluations/rubric.yaml` v1.0）**：
   - 将 `verifier.py` 全部 10 条硬规则显式声明为 **`veto: true` 一票否决项**（触发任意一条或任务失败，总分直接归零）；
   - 未触发否决时，按结果交付（40）+ 一次直通（20）+ 调用效率（20）+ 无 L1 自足（10）+ 行程丰度（10）给出 100 分制轨迹分。
2. **30 条完整行程匿名盲标核验**：
   - 另行采集 10 场景 × 3 模型 = 30 条带完整逐活动明细的真实行程（`--save-plans`），通过 `--export-audit` 剥离 `model`、`valid`、`violation_codes` 与 `error` 后逐条盲标审核，再与隐藏判定键比对：
   - **原始一致率（Raw Agreement）**：**96.7%（29/30）**
   - **Cohen's Kappa（$\kappa$）**：**0.870**（混淆矩阵：`TP=25, TN=4, FP=1, FN=0`，Precision `96.2%`, Recall `100.0%`）
   - **唯一分歧项（`FP=1`）暴露真实语义盲区**：在 `xiamen-4d-relaxed`（用户约束 `避开爬山`）中，一条规则放行的行程安排了“**登顶日光岩**”。由于文案未出现字面词“爬山”，正则规则漏检，但独立盲标准确检出语义违规。
   - **额外质量核查**：三模型有效交付样本日均活动数 `4.38–4.57` 项，无空洞占位作弊；同时识别出两处规则边界过严（聚合攻略含联票价误伤免费西湖、`早餐-酒店提供` 连字符未命中常规餐饮豁免）。

---

## 五、提示词快照、回归对比与单轮方差警示（6.10）

- 通过 `capture_prompt_snapshot()` 对 5 个节点指令与公共系统提示计算确定性指纹（当前 `prompt_sha256: 85f73b2c29a1`），配合 `--compare-baseline` 可在每次调整 Prompt 后自动检测各 `(model, case_id)` 的提升与退化，防止“修好 A 题弄坏 B 题”。
- 将 30 条单轮队列（`repeats=1`）与 150 条 5 轮基线做 `--compare-baseline` 对比发现：在仅跑 1 轮时，`qwen-flash` 偶发拿到 10/10（100%）、`qwen-plus` 偶发掉到 8/10（80%），与 5 轮 150 次的大样本稳态（`plus` 96% vs `flash` 80%）完全相反——**但即使在单轮 10/10 时，`qwen-flash` 的高效轨迹率依然是 0.0%（10/10 全部调用 ≥7 次）**。这直接验证了多轮采样（`Pass³ / Pass⁵`）与轨迹评分的必要性。

---

## 六、工程选型结论

1. **默认生产选型：`qwen-plus`** — Pass@1 **96.0%**、Pass³ **88.0%**、OOD 留出集 **95.0%**、Rubric **89.18**、千次有效交付仅 **¥19.42**。
2. **低延迟轻量档：`qwen-flash`** — P50 **44.2s** / P95 **63.5s**（快 2.3–2.5 倍），但因多轮调用（8.02 次）与输入膨胀 3.8 倍，千次有效交付仍需 **¥17.52**（仅省 9.8%），且 Pass³ 仅 62.0%、高效轨迹率仅 2.0%，仅适合强卡 P95 ≤ 70s 且容忍较低稳定性的场景。
3. **淘汰 `qwen-max` 作为默认选型** — 千次有效交付高达 **¥78.57（4.05 倍于 `qwen-plus`）**，却因 `UNKNOWN_SOURCE` 幻觉导致通过率仅 70.0%（Pass³ 46.0%），被 `qwen-plus` 全面帕累托支配。
4. **后续优化方向**：上游 `advisor` + `budget` 在 `qwen-flash` 上 0 失败且提速 15.2s，可按需演进为分节点混合路由；全链路延迟主瓶颈仍在 `itinerary`（54.5s），若需同时达成“P95 < 60s + 95% 通过率 + 成本减半”，需结合流式渲染或针对 `itinerary` 节点做小模型定向微调。
