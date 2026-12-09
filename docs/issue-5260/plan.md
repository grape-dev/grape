# Plan：Issue #5260 实现方案

## 关键设计
| 决策 | 选项 | 选择 | 理由 |
|------|------|------|------|
| 放行判定 | 关键词 / 机器标记 / force | `A2A_FOLLOWUP_CONTEXT_MARKERS` + force | 可判定、可审计、无需改调用方契约 |
| 放行落库 | 不入库 / payload 标记 | `_closed_followup` 标记入 payload | 排队 drain 复用同一豁免判定 |
| 拒绝响应 | 裸字符串 / 结构化 | 复用 `_a2a_skip_response` 补 hint/example/detail.alternatives | 与既有失败信封一致，不破坏客户端 |
| 回流 | 不改 / 恢复活动态 | `resume_issue_for_closed_followup` | 使下游流水线不被交付终态二次短路 |

## 数据流
1. `check_issue_closed` → closed。
2. `should_allow_closed_dispatch(closed, context, force)`：
   - allow：记录 `_closed_followup`，写回 payload，豁免终态守卫，恢复 Issue 活动态，继续派发；
   - reject：`record_issue_closed_skip` + 结构化替代返回，不建任务。
3. `guard_terminal_dispatch` / `run_a2a_dispatch` 读到 `_closed_followup` 直接放行。
4. `_a2a_payload` 落 `_closed_followup`，排队事件 drain 时仍豁免。

## 风险
| 风险 | 缓解 |
|------|------|
| 放行被自然语言误触发 | 标记集合收敛为「后续/复审」语义词 + force；普通上下文不放行 |
| force 滥用重复派发 | 保留既有幂等/去重与 force 审计 |
| 关闭单状态被拉回 processing 造成展示混乱 | 仅显式后续语义放行时恢复，且清空 completed_reason |
