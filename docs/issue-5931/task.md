# Task: Issue #5931

| # | 任务 | 状态 |
|---|------|------|
| 1 | `apply_a2a_sha_authority` 权威 delivery_sha 覆盖旧 env head，并记录来源 | 完成 |
| 2 | `_inject_issue_pr_env` 不再用 payload 覆盖权威值；inspector 以 pulls.get 为准 | 完成 |
| 3 | 解析失败降级保留旧值 + `GRAPE_REVIEW_HEAD_SHA_SOURCE=payload:degraded:*` | 完成 |
| 4 | 审计 `GRAPE_DELIVERY_SHA` 与 `GRAPE_REVIEW_HEAD_SHA` 同源（direct/worker） | 完成 |
| 5 | 新增单测并回归现有测试 | 完成 |