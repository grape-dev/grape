# Spec: Issue #6405 — 任务收尾结果有效性校验与长上下文降级

## Objective
防止任务被判 `completed`、`exit 0` 但 `result` 与本单（issue/pr 编号、分支）完全无关时被
静默当成功流转；把「exit 0 但零有效交付」纳入引擎健康分的独立可观测维度。

## Scope
### In Scope
- 收尾链路新增结果有效性校验：与本单编号/分支/结构化收尾字段做相关性与结构校验。
- 校验不通过按缺陷形态分层：结构损坏 `failed`、疑似退化输出 `blocked`、空交付
  `empty_delivery`。
- 对 >=64k input 的会话在条数阈值之外增加 token 预算触发截断/分片（`context_compaction`）。
- 终端结构化输出做 JSON schema 子集校验（字段类型）。
- 健康分统计新增「零有效交付」独立计数（runtime 维度可观测，不回溯、不改写健康分公式）。

### Out of Scope
- 模型退化根因（长上下文质量治理）。
- 下游 Agent 侧二次校验。
- 历史数据回溯改写。

## Acceptance Criteria
- [ ] result 与本单编号不匹配的 JSON 终态落 `blocked`，不再静默 `completed`。
- [ ] 结构化收尾字段损坏 / JSON 解析失败落 `failed`。
- [ ] 应交付角色空结果落 `empty_delivery`。
- [ ] 正常纯文本结论样本不被误判。
- [ ] 健康分数据可观测 `zero_delivery_tasks` 计数，且不改变 health_score 公式。
- [ ] 现有测试通过，新增覆盖校验/降级/计数路径。