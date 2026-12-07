# Issue #5365 待决策数值（pending-values）

落地来源：平台第 7 轮架构报告 C-1（待决策清单从「已登记」口头声明落仓内文档）。
登记规则同 docs/issue-5347/pending-values.md。

## 待决策数值

- `MAX_COMMENT_LOOP_DEPTH = 3`（`src/kernel/event_scope.py`，
  `MAX_COMMENT_LOOP_DEPTH` 定义处）：
  <undecided: 需要 #5365 评论回执链真实深度分布统计，或明确业务要求
  （典型形态「用户评论 → Agent 回执 → Agent 对回执的再回执」即 2 跳，
  取 3 为允许一次人工追问插入的余量）>。当前 3 为临时工作值（非 measured 值），
  env `COMMENT_LOOP_MAX_DEPTH` 可覆盖以现场调参。
