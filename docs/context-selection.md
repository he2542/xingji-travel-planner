# 节点上下文选择与压缩

live 工作流的 advisor、budget、itinerary、repair 使用 `backend/app/context.py`
构建独立 JSON 输入。demo 行为保持一致。

| 节点 | 输入 |
| --- | --- |
| advisor | constraints |
| budget | constraints、advisor 要点、每日天气数值和必要告警 |
| itinerary | constraints、advisor 要点、每日天气、budget 分配要点、精简来源 |
| repair | constraints、完整 errors、完整 plan、来源 ID/标题/类型索引 |

constraints 包含目的地、日期、天数、人数、总预算、币种、活动强度、交通与住宿偏好，
以及非空兴趣、饮食和特殊要求。有用户更正时，包含 memory 的完整 version、
day_constraints、avoid_preferences。以上字段均不裁剪。历史更正记录仍由记忆接口保存；
模型接收当前生效的结构化约束。

上游 summary 最多 400 字；suggestions/warnings 每条最多 120 字，去重后最多 8 条。
天气保留每日 time、最低/最高温度、最高降水概率和必要告警。itinerary 的来源仅包含
id/title/kind/snippet，snippet 最多 160 字，优先选入被 advisor/budget/weather 引用的来源，
再补足至 8 条；若已引用来源超过 8 条，完整保留引用来源。repair 保留所有来源的 ID 索引，
用于修复非法引用。原始来源与节点输出仍完整保存在任务记录中。

每个实际执行的模型节点在调用前发出 `context_selected`，data 包含 raw_chars、
selected_chars、saved_ratio。构建函数另返回 saved_chars。度量采用与 provider 相同的
`json.dumps(ensure_ascii=False, default=str)`，raw 为改前该节点输入结构，selected 为新输入。
repair 的对照包含原先完整 plan、errors 与 sources；不人为加入原先未发送的 outputs。
advisor 新增了记忆约束与天数，输入有时会增大，saved_ratio 可以为负数。

这些指标衡量初始 user JSON 字符数。模型 system schema、后续工具返回和结构纠正回合
不计入；实际 token 用量、生成质量与耗时需通过真实模型配对评测衡量。

离线验收见 `backend/tests/test_context_selection.py`，包含长上游数据压缩、完整约束比对、
来源优先选择、MockTransport live 行程修复、失败与连续更正后重算。压缩数据和回归结果
见 `outputs/context-verification.json`。
