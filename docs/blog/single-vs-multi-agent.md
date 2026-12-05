# 单 Agent 什么时候更快？一次可回放的模拟对照

这次在行迹的本地实验室运行了一个配对实验：9 个合成旅行任务，每个任务用 3 个固定种子扰动工具延迟，两种策略共 54 次执行。没有调用模型、搜索或付费接口。这里的 Agent 是确定性规划策略；测到的是调度、校验与恢复机制，不是语言模型的旅行知识。

单 Agent 依次查询景点、住宿费用、天气；多 Agent 由三个专业角色查询，最多两路并行，分派与汇合各花 2 模拟秒。它们共用选点函数、合成费用真值表、闭馆时间、调用额度和重试规则。多 Agent 没有额外工具预算，单 Agent 也没有被移除修订能力。结果由独立评分器核对日期、时间冲突、营业状态、费用、预算与必选偏好。共享规划器使本实验聚焦调度，不引入专业角色推理能力的差别。

## 实际运行结果（模拟数据）

| 策略 | 有效计划 | 正确报告无解 | 观测故障后恢复 | 双方有效时更快的配对数 |
|---|---:|---:|---:|---:|
| 单 Agent | 21/27 | 3/27 | 12/15 | 18 |
| 多 Agent | 21/27 | 3/27 | 12/15 | 3 |

“正确报告无解”与“交付有效计划”分别统计。持续住宿超时会阻止计划交付，安全停止不计作恢复成功。没有故障的任务不进入恢复分母。速度只在双方都提供有效计划时比较；页面同时保留失败执行的时间供排查。

## 可以点开的反例

- [`simple-11`](http://127.0.0.1:5173/travel/lab?pair=simple-11)（杭州轻量一日游）：单 Agent 5.0 模拟秒，多 Agent 8.0 模拟秒；状态 completed/completed。回放定位 request → tool_result/timeout → validation/repair → final。
- [`slow-tools-11`](http://127.0.0.1:5173/travel/lab?pair=slow-tools-11)（独立资料查询较慢）：单 Agent 20.5 模拟秒，多 Agent 18.0 模拟秒；状态 completed/completed。回放定位 request → tool_result/timeout → validation/repair → final。
- [`closure-11`](http://127.0.0.1:5173/travel/lab?pair=closure-11)（博物馆临时闭馆）：单 Agent 7.5 模拟秒，多 Agent 9.5 模拟秒；状态 completed/completed。回放定位 request → tool_result/timeout → validation/repair → final。
- [`impossible-11`](http://127.0.0.1:5173/travel/lab?pair=impossible-11)（必去博物馆与预算不可兼得）：单 Agent 4.5 模拟秒，多 Agent 7.0 模拟秒；状态 infeasible/infeasible。回放定位 request → tool_result/timeout → validation/repair → final。
- [`timeout-always-11`](http://127.0.0.1:5173/travel/lab?pair=timeout-always-11)（住宿持续超时）：单 Agent 20.5 模拟秒，多 Agent 22.5 模拟秒；状态 failed/failed。回放定位 request → tool_result/timeout → validation/repair → final。

## 协作开销会改变胜负

分派与汇合开销是模拟输入，不是测出的模型延迟。保持任务和种子不变，另做 0、2、4 秒敏感性复算：

| 每次分派/汇合开销 | 单 Agent 更快 | 多 Agent 更快 | 平局 | 双方有效配对 |
|---|---:|---:|---:|---:|
| 0 | 0 | 21 | 0 | 21 |
| 2 | 18 | 3 | 0 | 21 |
| 4 | 21 | 0 | 0 | 21 |

默认统计只对应 2 秒配置，不能用这组模拟胜率推断真实部署中的速度排名。敏感性结果不混入上方 54 次主实验的分母。

轻量任务中，节约的并行时间不足以抵消分派、汇合开销，单 Agent 更快。这是对“多 Agent 必然更快”的反例。慢查询任务体现并行的收益。闭馆案例必须查看校验与修订事件，不能仅凭流程显示完成就认为约束得到满足；不可解预算案例应解释冲突而不是编造便宜门票。持续超时则展示两种策略共有的失败边界。

## 怎样复算

项目根目录运行 `.venv/Scripts/python.exe evaluations/engine.py`，然后运行本地前端，在 `/travel/lab` 查看配对数据、逐事件输入输出与历史状态。固定 fixture SHA256 保存在 `frontend/src/evaluation/report.json`。回放读取该静态文件，不重新执行工具；生产构建不注册实验路由。生成器重新运行会更新墙钟耗时字段，模拟结果和事件保持可复现。

本组样本是专门设计的故障集，三个种子只是延迟敏感性检查，不是独立真实用户样本。模拟秒来自声明的工具时延与协作开销；引擎墙钟毫秒另列，二者都不代表真实模型响应速度。真实模型选工具、提取参数及跨 Agent 信息传递的能力，需在后续独立实验中检验。

方法参考：[OpenAI Evaluation best practices](https://developers.openai.com/api/docs/guides/evaluation-best-practices)。采用明确任务与指标、边界案例、可执行评分和步骤级检查；架构选择由评测结果决定。
