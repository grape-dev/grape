# Spec: Issue #6586 — a2a handoff 直投事件秒级终态失败且缺可诊断信息

## Objective
- `grape a2a handoff` 未声明 `queue` 的直投与 `queue=true` 派发结果一致：目标引擎不可达时同口径持久排队，而不是秒级终态 failed。
- 确属不可恢复的失败必须返回结构化、可读的诊断（错误码、阶段、目标节点、可重试性、建议动作），不再只落 `finish_reason=failed` + `result_ref=unavailable` + 空 logs。

## Scope
- In Scope：`src/api/a2a_dispatch.py` 直投失败分类/预检与收口；`src/domains/runtime/pipeline/event_pipeline.py` `_fail_event` 诊断字段；pipeline 视图的失败诊断与 result_ref 兜底；A2A 契约说明。
- Out of Scope：重写排队/引擎选择算法；修改调用方技能的 A2A 约定；其它渠道事件失败语义。

## Acceptance Criteria
- [ ] 同一 payload 未声明 queue 直投遇引擎不可达时与 `queue=true` 一致，进入持久排队。
- [ ] 显式 `queue=false` 保留即时失败语义；失败事件带结构化诊断：错误码/阶段/目标节点/可重试性/建议动作。
- [ ] 失败事件在 pipeline 视图无任务行时仍透出 `failure_info`、非空 `logs`（派发侧摘要）与可读 `result_ref`。
- [ ] 直投与 `queue=true` 的语义差异在 `docs/openapi/12-a2a.md` 明确。
- [ ] 现有相关测试通过，新增直投失败收口与诊断字段测试。
