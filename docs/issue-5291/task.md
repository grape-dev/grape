# Issue #5291 任务拆解

| # | 任务 | 落点 | 状态 |
|---|------|------|------|
| 1 | 拒绝日志按 `(task_id, credential_id, reason)` 窗口聚合、有界淘汰、收尾计数行 | `src/domains/runtime/task_access.py` | 已完成 |
| 2 | ops 错误日志按消息指纹分组 + 深读因子 | `src/domains/insight/routes/dashboard.py` | 已完成 |
| 3 | 聚合行为测试（折叠、窗口翻转、异键不折叠、稀疏不翻倍、有界淘汰、指标逐次计数） | `tests/runtime/test_issue_5291_deny_log_aggregation.py` | 已完成 |
| 4 | 端到端测试（洪泛折叠为一行、窗口外告警可见、出参字段） | `tests/insight/test_issue_5291_ops_error_log_grouping.py` | 已完成 |

## 验收映射

- 验收「同键 100 次 → 1 条原文 + 指标 100」→ 任务 1 + 3
- 验收「窗口翻转补聚合行含 count/window/first/last」→ 任务 1 + 3
- 验收「异键不折叠 / 稀疏不翻倍」→ 任务 1 + 3
- 验收「聚合状态有界（≤1024 键）且淘汰补收尾行」→ 任务 1 + 3
- 验收「300 条窗口内洪泛折叠为 1 行、窗口外告警可见」→ 任务 2 + 4
- 验收「#4422 / #2936 现有断言全绿」→ 任务 1（原文行格式不变）+ 回归